#!/usr/bin/env bash
# Prove the ExternalSecrets pipeline works and that ESO's OpenBao identity is
# narrowed to what this cluster consumes (policy eso-read, written by
# scripts/bao-bootstrap.sh).
#
#   nix develop -c ./scripts/verify-secrets.sh
#
# Needs a live cluster: kubectl (context $KUBE_CONTEXT, default closet-as-admin)
# with read on ExternalSecrets/Secrets, serviceaccounts/token in
# external-secrets, and pods/exec in $OPENBAO_NAMESPACE (default openbao); jq.
# Prints Ready states, object names and capability words — never secret values.
# The ESO token minted for the capability check stays inside the OpenBao pod and
# is revoked before the pod shell exits.
# Exit 0 only if no check FAILs; 2 if a tool is missing.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2

KUBE_CONTEXT="${KUBE_CONTEXT:-closet-as-admin}"
NS="${OPENBAO_NAMESPACE:-openbao}"
PODS="openbao-0 openbao-1 openbao-2"
# The only key prefixes eso-read grants; keep in step with bao-bootstrap.sh.
PREFIXES='john2143-com/ edge/'

for t in kubectl jq; do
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

# 1. Store ready
if kc get clustersecretstore openbao -o json >"$WORK/store.json"; then
  r=$(jq -r '[.status.conditions[]? | select(.type=="Ready")][0].status // "missing"' "$WORK/store.json")
  if [[ "$r" == True ]]; then ok "ClusterSecretStore/openbao Ready=True"; else bad "ClusterSecretStore/openbao Ready=$r"; fi
else
  bad "ClusterSecretStore/openbao: get failed"
fi

# 2. Every ExternalSecret ready
if kc get externalsecret -A -o json >"$WORK/es.json"; then
  total=$(jq '.items | length' "$WORK/es.json")
  notready=$(jq -r '.items[] | select(([.status.conditions[]? | select(.type=="Ready")][0].status // "missing") != "True")
    | "\(.metadata.namespace)/\(.metadata.name)"' "$WORK/es.json")
  if [[ -z "$notready" ]]; then ok "ExternalSecrets Ready=True: $total/$total"; else bad "ExternalSecrets not Ready: $(flat "$notready")"; fi

  # 3. Store reference is uniform, and remote keys stay inside the granted prefixes.
  # Entries sourced from a generator (Password, ...) never touch OpenBao and carry
  # no store reference; everything else must resolve to ClusterSecretStore/openbao.
  badref=$(jq -r '.items[] | . as $e
    | ([.spec.data[]?, .spec.dataFrom[]?] | map(select(.sourceRef.generatorRef == null))) as $ext
    | ([.spec.secretStoreRef | select(. != null and .name != null)]
       + [$ext[] | .sourceRef.storeRef | select(. != null)]) as $refs
    | ([$ext[] | select(.sourceRef.storeRef == null)] | length > 0) as $needsDefault
    | select(($refs | map(select(.kind != "ClusterSecretStore" or .name != "openbao")) | length > 0)
             or ($needsDefault and ($e.spec.secretStoreRef.name // null) == null))
    | "\(.metadata.namespace)/\(.metadata.name)(\($refs | map("\(.kind // "SecretStore")/\(.name)") | join(",")))"' "$WORK/es.json")
  gen=$(jq '[.items[] | select(.spec.secretStoreRef.name == null)] | length' "$WORK/es.json")
  if [[ -z "$badref" ]]; then ok "store refs: all ClusterSecretStore/openbao ($gen generator-only, no store)"; else bad "store refs other than ClusterSecretStore/openbao: $(flat "$badref")"; fi

  badkey=$(jq -r --arg p "$PREFIXES" '($p | split(" ")) as $pre | .items[] | . as $e
    | (.spec.data[]?.remoteRef.key, .spec.dataFrom[]?.extract.key, .spec.dataFrom[]?.find.path)
    | select(. != null) | select(. as $k | $pre | any(. as $x | $k | startswith($x)) | not)
    | "\($e.metadata.namespace)/\($e.metadata.name):\(.)"' "$WORK/es.json" | sort -u)
  findname=$(jq -r '.items[] | select([.spec.dataFrom[]?.find | select(. != null and .path == null)] | length > 0)
    | "\(.metadata.namespace)/\(.metadata.name)"' "$WORK/es.json")
  if [[ -z "$badkey$findname" ]]; then ok "remote keys all under: $PREFIXES"
  else bad "remote keys outside $PREFIXES: $(flat "$badkey $findname")"; fi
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

# 5. Capability matrix for the identity ESO actually uses. Format: path, then the
# words required; "!w" means the word must be absent.
MATRIX='consumers/data/john2143-com/default/zot-cluster-pull read !update !create !delete !patch !sudo
consumers/data/edge/turn/steam-lobby read
sys/mounts/consumers read list
consumers/data/doks/default/mongo-creds deny
consumers/data/doks-archive/default/s3cmd deny
consumers/data/hero-rehab/steam deny'

if ! JWT=$(kc -n external-secrets create token external-secrets --duration=10m 2>&1); then
  skip "capability matrix: create token refused: $JWT"
else
  # Inside the pod: log in as role external-secrets (JWT on stdin, never argv),
  # print `path capabilities` per argument, then revoke the token.
  # shellcheck disable=SC2016 # expands in the pod
  REMOTE='IFS= read -r j; unset BAO_TOKEN
    t=$(printf "%s" "$j" | bao write -field=token auth/kubernetes/login role=external-secrets jwt=-) || exit 3
    export BAO_TOKEN="$t"; rc=0
    for p in "$@"; do c=$(bao token capabilities "$p") || rc=4; printf "%s %s\n" "$p" "$c"; done
    bao token revoke -self >/dev/null 2>&1 || true
    exit $rc'
  paths=$(cut -d' ' -f1 <<<"$MATRIX")
  caps=""
  for pod in $PODS; do
    # shellcheck disable=SC2086 # paths are space-free by construction
    if caps=$(printf '%s\n' "$JWT" | kc -n "$NS" exec -i "$pod" -- \
        env BAO_ADDR=http://127.0.0.1:8210 sh -c "$REMOTE" sh $paths 2>&1); then
      break
    fi
  done
  unset JWT
  if ! grep -q '^consumers/data/hero-rehab/steam ' <<<"$caps"; then
    bad "capability matrix: login/capabilities failed on every pod: $caps"
  else
    while read -r path want; do
      got=$(awk -v p="$path" '$1 == p {$1 = ""; sub(/^ /, ""); print}' <<<"$caps")
      res=ok
      for w in $want; do
        case "$w" in
          !*) [[ "$got" == *"${w#!}"* ]] && res=bad ;;
          *)  [[ "$got" == *"$w"* ]] || res=bad ;;
        esac
      done
      if [[ "$res" == ok ]]; then ok "eso-read $path: $got"; else bad "eso-read $path: got '$got', want $want"; fi
    done <<<"$MATRIX"
  fi
fi

printf '\n%d passed, %d failed, %d skipped\n' "$PASS" "$FAIL" "$SKIP"
[[ "$FAIL" -eq 0 ]]
