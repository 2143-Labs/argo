#!/usr/bin/env bash
# Prove the ExternalSecrets pipeline works and that ESO's OpenBao identity is
# scoped to what each namespace actually consumes: policy eso-ns (written by
# scripts/bao-bootstrap.sh, templated on the login's namespace) plus the
# eso-shared-<domain> policies for the explicitly shared domains.
#
#   nix develop -c ./scripts/verify-secrets.sh
#
# Needs a live cluster: kubectl (context $KUBE_CONTEXT, default closet-as-admin)
# with read on ExternalSecrets/Secrets/ClusterSecretStores and
# serviceaccounts/token in the namespaces probed below, and pods/exec in
# $OPENBAO_NAMESPACE (default openbao); jq, yq. Prints Ready states, object names
# and capability words — never secret values. Every ESO token minted for the
# capability checks stays inside the OpenBao pod and is revoked before the pod
# shell exits.
# Exit 0 only if no check FAILs; 2 if a tool is missing.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2

KUBE_CONTEXT="${KUBE_CONTEXT:-closet-as-admin}"
NS="${OPENBAO_NAMESPACE:-openbao}"
PODS="openbao-0 openbao-1 openbao-2"

for t in kubectl jq yq; do
  command -v "$t" >/dev/null || { echo "error: $t not found; run via nix develop" >&2; exit 2; }
done

PASS=0
FAIL=0
SKIP=0
ok()   { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$*"; }
skip() { SKIP=$((SKIP + 1)); printf 'SKIP  %s\n' "$*"; }
kc() { kubectl --context "$KUBE_CONTEXT" "$@"; }
flat() { tr '\n' ' ' <<<"$1" | sed 's/ *$//'; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# 1. Every store the cluster is supposed to have is Ready. A missing shared
# store is a FAIL, so this fails between the script PR and the store PR by
# design.
mapfile -t DOMAINS < <(yq -r '.sharedDomains[]' bootstrap/external-secrets/values-prod.yaml)
if [[ "${#DOMAINS[@]}" -eq 0 ]]; then
  bad "sharedDomains is empty in bootstrap/external-secrets/values-prod.yaml"
fi
STORES=(openbao)
for d in "${DOMAINS[@]}"; do STORES+=("openbao-shared-$d"); done

if kc get clustersecretstore -o json >"$WORK/stores.json"; then
  for s in "${STORES[@]}"; do
    r=$(jq -r --arg s "$s" '
      ([.items[] | select(.metadata.name == $s)] | .[0]) as $st
      | if $st == null then "missing"
        else ([$st.status.conditions[]? | select(.type == "Ready")][0].status // "missing") end' "$WORK/stores.json")
    if [[ "$r" == True ]]; then ok "ClusterSecretStore/$s Ready=True"; else bad "ClusterSecretStore/$s Ready=$r"; fi
  done
else
  bad "ClusterSecretStores: list failed"
fi

# 2. Every ExternalSecret ready
if kc get externalsecret -A -o json >"$WORK/es.json"; then
  total=$(jq '.items | length' "$WORK/es.json")
  notready=$(jq -r '.items[] | select(([.status.conditions[]? | select(.type=="Ready")][0].status // "missing") != "True")
    | "\(.metadata.namespace)/\(.metadata.name)"' "$WORK/es.json")
  if [[ -z "$notready" ]]; then ok "ExternalSecrets Ready=True: $total/$total"; else bad "ExternalSecrets not Ready: $(flat "$notready")"; fi

  # 3. Every entry is scoped to its namespace or to a shared domain. Entries
  # sourced from a generator (Password, ...) never touch OpenBao and are
  # skipped. Effective store is the entry's sourceRef.storeRef, else the
  # ExternalSecret's secretStoreRef.
  entries=$(jq -r '.items[] | . as $e
    | ([.spec.data[]?, .spec.dataFrom[]?] | map(select(.sourceRef.generatorRef == null)))[] as $x
    | ($x.sourceRef.storeRef // $e.spec.secretStoreRef // {}) as $st
    | ($x.remoteRef.key // $x.extract.key // $x.find.path // "") as $key
    | "\($e.metadata.namespace)\t\($st.name // "")\t\($key)"' "$WORK/es.json" | sort -u)
  while IFS=$'\t' read -r ns store key; do
    [[ -z "$ns" ]] && continue
    id="$ns (store ${store:-none})"
    if [[ -z "$key" ]]; then bad "key: $ns/$id has an entry with no key path"; continue; fi
    case "$store" in
      openbao)
        if [[ "$key" == "john2143-com/$ns/"* || "$key" == "edge/turn/$ns" ]]; then :; else
          bad "key outside john2143-com/$ns/ and edge/turn/$ns: $id key=$key"
        fi ;;
      openbao-shared-*)
        d=${store#openbao-shared-}
        if [[ "$key" == "shared/$d/"* ]]; then :; else
          bad "key outside shared/$d/: $id key=$key"
        fi ;;
      "")
        bad "no store: $id";;
      *)
        bad "unexpected store $store: $id";;
    esac
  done <<<"$entries"

  # 3b. Each (namespace, store) pair has the ServiceAccount the store logs in as.
  pairs=$(jq -r '.items[] | . as $e
    | ([.spec.data[]?, .spec.dataFrom[]?] | map(select(.sourceRef.generatorRef == null)))[] as $x
    | ($x.sourceRef.storeRef // $e.spec.secretStoreRef // {}) as $st
    | select($st.name != null)
    | "\($e.metadata.namespace)\t\($st.name)"' "$WORK/es.json" | sort -u)
  while IFS=$'\t' read -r ns store; do
    [[ -z "$ns" ]] && continue
    if [[ "$store" == openbao ]]; then sa=eso-reader; else sa="eso-${store#openbao-}"; fi
    if kc -n "$ns" get serviceaccount "$sa" >/dev/null 2>&1; then :; else
      bad "ServiceAccount $ns/$sa missing (store $store)"
    fi
  done <<<"$pairs"
else
  bad "ExternalSecrets: list failed"
fi

# 4. No orphaned rendered Secret: each managed Secret is owned by an existing
# ExternalSecret, or is the target of one with creationPolicy Merge (which by
# design adds no ownerReference, e.g. argocd/argocd-secret).
if [[ -s "$WORK/es.json" ]] && kc get secret -A -l reconcile.external-secrets.io/managed=true -o json >"$WORK/sec.json"; then
  nsec=$(jq '.items | length' "$WORK/sec.json")
  orphans=$(jq -rn --slurpfile s "$WORK/sec.json" --slurpfile e "$WORK/es.json" '
    ($e[0].items | map("\(.metadata.namespace)/\(.metadata.name)") | INDEX(.)) as $es
    | ($e[0].items | map(select(.spec.target.creationPolicy == "Merge")
        | "\(.metadata.namespace)/\(.spec.target.name // .metadata.name)") | INDEX(.)) as $merge
    | $s[0].items[] | "\(.metadata.namespace)/\(.metadata.name)" as $id | . as $x
    | select(([(.metadata.ownerReferences // [])[] | select(.kind == "ExternalSecret")
               | "\($x.metadata.namespace)/\(.name)" | select($es[.])] | length) == 0
             and ($merge[$id] == null))
    | $id')
  if [[ -z "$orphans" ]]; then ok "managed Secrets: $nsec, none orphaned"; else bad "orphaned managed Secrets: $(flat "$orphans")"; fi
else
  bad "managed Secrets: list failed"
fi

# 5. Capability matrix per identity. ns|sa|role|path|want; "!w" means the word
# must be absent. Each row logs in as the named ServiceAccount with the named
# role, so the templated policy is exercised exactly as ESO will.
MATRIX='default|eso-reader|eso-namespaced|consumers/data/john2143-com/default/verify-probe|read !update !create !delete !patch !sudo
default|eso-reader|eso-namespaced|consumers/data/john2143-com/matrix/verify-probe|deny
default|eso-reader|eso-namespaced|consumers/data/shared/mail/scaleway-tem-smtp|deny
default|eso-reader|eso-namespaced|consumers/data/edge/turn/steam-lobby|deny
default|eso-reader|eso-namespaced|consumers/data/doks/default/mongo-creds|deny
default|eso-reader|eso-namespaced|sys/mounts/consumers|read list
steam-lobby|eso-reader|eso-namespaced|consumers/data/edge/turn/steam-lobby|read
steam-lobby|eso-reader|eso-namespaced|consumers/data/edge/turn/odoo-aross|deny
mattermost|eso-shared-db-backup-home|eso-shared-db-backup-home|consumers/data/shared/db-backup-home/s3|read
mattermost|eso-shared-db-backup-home|eso-shared-db-backup-home|consumers/data/shared/db-backup-biz/s3|deny
mattermost|eso-shared-db-backup-home|eso-shared-db-backup-home|consumers/data/john2143-com/mattermost/verify-probe|deny'

# Inside the pod: log in with the role given as $1 (JWT on stdin, never argv),
# print `path capabilities` per remaining argument, then revoke the token.
# shellcheck disable=SC2016 # expands in the pod
REMOTE='IFS= read -r j; unset BAO_TOKEN
  role=$1; shift
  t=$(printf "%s" "$j" | bao write -field=token auth/kubernetes/login role="$role" jwt=-) || exit 3
  export BAO_TOKEN="$t"; rc=0
  for p in "$@"; do c=$(bao token capabilities "$p") || rc=4; printf "%s %s\n" "$p" "$c"; done
  bao token revoke -self >/dev/null 2>&1 || true
  exit $rc'

# probe <ns> <sa> <role> <path>: prints the capability output, 3 = token
# refused (already counted as SKIP), 4 = login/capabilities failed everywhere.
probe() {
  local ns=$1 sa=$2 role=$3 path=$4 jwt out pod
  if ! jwt=$(kc -n "$ns" create token "$sa" --duration=10m 2>&1); then
    skip "capability: create token $ns/$sa refused: $jwt"
    return 3
  fi
  for pod in $PODS; do
    if out=$(printf '%s\n' "$jwt" | kc -n "$NS" exec -i "$pod" -- \
        env BAO_ADDR=http://127.0.0.1:8210 sh -c "$REMOTE" sh "$role" "$path" 2>&1); then
      printf '%s\n' "$out"
      return 0
    fi
  done
  printf '%s\n' "$out"
  return 4
}

while IFS='|' read -r ns sa role path want; do
  [[ -z "$ns" ]] && continue
  out=$(probe "$ns" "$sa" "$role" "$path"); rc=$?
  case "$rc" in
    0)
      got=$(awk -v p="$path" '$1 == p {$1 = ""; sub(/^ /, ""); print}' <<<"$out")
      res=ok
      for w in $want; do
        case "$w" in
          !*) [[ "$got" == *"${w#!}"* ]] && res=bad ;;
          *)  [[ "$got" == *"$w"* ]] || res=bad ;;
        esac
      done
      if [[ "$res" == ok ]]; then ok "$ns/$sa ($role) $path: $got"
      else bad "$ns/$sa ($role) $path: got '$got', want $want"; fi ;;
    3) : ;;
    *) bad "$ns/$sa ($role) $path: probe failed: $out" ;;
  esac
done <<<"$MATRIX"

printf '\n%d passed, %d failed, %d skipped\n' "$PASS" "$FAIL" "$SKIP"
[[ "$FAIL" -eq 0 ]]
