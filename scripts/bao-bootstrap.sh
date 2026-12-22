#!/usr/bin/env bash
# Manage the OpenBao policies and Kubernetes-auth roles behind ESO's
# ClusterSecretStores. This file is their source of truth.
#
#   nix develop -c ./scripts/bao-bootstrap.sh
#   nix develop -c ./scripts/bao-bootstrap.sh --retire-legacy
#
# Managed here:
#   policy eso-ns         read only `john2143-com/<login namespace>/*` and
#                         `edge/turn/<login namespace>`, templated on the
#                         namespace in the login's alias metadata
#   policy eso-shared-<d> read only `shared/<d>/*`, one per domain in
#                         sharedDomains (bootstrap/external-secrets/values-prod.yaml)
#   role   eso-namespaced binds ServiceAccount eso-reader in any namespace
#   role   eso-shared-<d> binds ServiceAccount eso-shared-<d> in any namespace
#
# A namespace can therefore read a shared domain only by containing the
# ServiceAccount named for it, which is a reviewed Git manifest.
#
# --retire-legacy deletes the pre-scoping identity (role external-secrets and
# policy eso-read). It refuses to run while any ClusterSecretStore still logs
# in as that role.
#
# Not managed here: the kubernetes-doks and jwt-timestone mounts, the
# openbao-snapshot role and OIDC — see
# docs/2026-11-11-doks-openbao-auth.md, docs/2026-09-13-secrets-inventory.md and
# the chart values. Rewriting them from a guess would drop parameters this
# script cannot see.
# (The nonprod AppRole nonprod-eso, its policy nonprod-eso-read and the KV mount
# nonprod/ were deleted 2026-12-22 after nonprod was retired.)
#
# Needs kubectl (context $KUBE_CONTEXT, default closet-as-admin) with pods/exec
# in namespace $OPENBAO_NAMESPACE (default openbao), and an admin token (the
# openbao-admin token from `bao login -method=oidc` with
# BAO_ADDR=https://openbao.ts.2143.me; paste `bao print token`). It is read from
# the terminal with echo off, passed to the pod on stdin, and never appears in
# argv or on disk. Idempotent: rerun after any change below. Check the result
# with scripts/verify-secrets.sh.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

KUBE_CONTEXT="${KUBE_CONTEXT:-closet-as-admin}"
NS="${OPENBAO_NAMESPACE:-openbao}"
PODS="openbao-0 openbao-1 openbao-2"
MODE="${1:-}"

case "$MODE" in
  ""|--retire-legacy) ;;
  *) echo "error: unknown argument '$MODE' (only --retire-legacy)" >&2; exit 1 ;;
esac

for t in kubectl yq jq; do
  command -v "$t" >/dev/null || { echo "error: $t not found; run via nix develop" >&2; exit 1; }
done

domains=()
if [[ "$MODE" == "" ]]; then
  mapfile -t domains < <(yq -r '.sharedDomains[]' bootstrap/external-secrets/values-prod.yaml)
  [[ "${#domains[@]}" -gt 0 ]] || { echo "error: sharedDomains is empty in bootstrap/external-secrets/values-prod.yaml" >&2; exit 1; }
fi

{ exec 3</dev/tty; } 2>/dev/null || { echo "error: no terminal to read the token from" >&2; exit 1; }
read -rsp 'OpenBao admin token (OIDC openbao-admin): ' token <&3; printf '\n' >&2
exec 3<&-
[[ -n "$token" ]] || { echo "error: empty token" >&2; exit 1; }

# shellcheck disable=SC2016 # the sh -c body expands in the pod
run_remote() { # $1 = pod; remaining args are positional args for the remote script
  local pod=$1; shift
  { printf '%s\n' "$token"; cat; } | kubectl --context "$KUBE_CONTEXT" -n "$NS" \
      exec -i "$pod" -- env BAO_ADDR=http://127.0.0.1:8210 \
      sh -c 'IFS= read -r t; export BAO_TOKEN="$t"; exec sh -s -- "$@"' sh "$@"
}

# Runs inside the pod (busybox sh, no jq). 127.0.0.1:8210 is the pod's own
# plaintext listener (apps/openbao.yaml), so no CA is needed.
REMOTE_APPLY=$(cat <<'SH'
set -eu
if ! bao status >/dev/null 2>&1; then
  echo "error: OpenBao is sealed or unreachable" >&2; exit 1
fi
if ! bao secrets list | awk '{print $1}' | grep -qx 'consumers/'; then
  echo "error: kv mount consumers/ not found" >&2; exit 1
fi
acc=$(bao read -field=accessor sys/auth/kubernetes 2>/dev/null || true)
case "$acc" in
  auth_kubernetes_*) ;;
  *) echo "error: sys/auth/kubernetes has no accessor (got '$acc')" >&2; exit 1 ;;
esac
echo "previous version of policy eso-ns, recorded before overwrite:"
bao policy read eso-ns || echo "(absent)"
bao policy write eso-ns - >/dev/null <<POLICY
path "consumers/data/john2143-com/{{identity.entity.aliases.${acc}.metadata.service_account_namespace}}/*"     { capabilities = ["read"] }
path "consumers/metadata/john2143-com/{{identity.entity.aliases.${acc}.metadata.service_account_namespace}}/*" { capabilities = ["read", "list"] }
path "consumers/data/edge/turn/{{identity.entity.aliases.${acc}.metadata.service_account_namespace}}"          { capabilities = ["read"] }
path "sys/mounts"   { capabilities = ["read", "list"] }
path "sys/mounts/*" { capabilities = ["read", "list"] }
POLICY
bao write auth/kubernetes/role/eso-namespaced \
  bound_service_account_names=eso-reader \
  bound_service_account_namespaces='*' \
  token_policies=eso-ns token_ttl=1h token_max_ttl=1h >/dev/null
for d in "$@"; do
  bao policy write "eso-shared-$d" - >/dev/null <<POLICY
path "consumers/data/shared/$d/*"     { capabilities = ["read"] }
path "consumers/metadata/shared/$d/*" { capabilities = ["read", "list"] }
path "sys/mounts"                     { capabilities = ["read", "list"] }
path "sys/mounts/*"                   { capabilities = ["read", "list"] }
POLICY
  bao write "auth/kubernetes/role/eso-shared-$d" \
    bound_service_account_names="eso-shared-$d" \
    bound_service_account_namespaces='*' \
    token_policies="eso-shared-$d" token_ttl=1h token_max_ttl=1h >/dev/null
done
echo "policy eso-ns (effective):"
bao policy read eso-ns
echo "role eso-namespaced:"
bao read auth/kubernetes/role/eso-namespaced
for d in "$@"; do
  echo "policy eso-shared-$d (effective):"
  bao policy read "eso-shared-$d"
  echo "role eso-shared-$d:"
  bao read "auth/kubernetes/role/eso-shared-$d"
done
SH
)

REMOTE_RETIRE=$(cat <<'SH'
set -eu
if ! bao status >/dev/null 2>&1; then
  echo "error: OpenBao is sealed or unreachable" >&2; exit 1
fi
if bao read auth/kubernetes/role/external-secrets >/dev/null 2>&1; then
  bao delete auth/kubernetes/role/external-secrets >/dev/null
  echo "deleted auth/kubernetes/role/external-secrets"
else
  echo "already absent: auth/kubernetes/role/external-secrets"
fi
if bao policy read eso-read >/dev/null 2>&1; then
  bao policy delete eso-read >/dev/null
  echo "deleted policy eso-read"
else
  echo "already absent: policy eso-read"
fi
SH
)

if [[ "$MODE" == "--retire-legacy" ]]; then
  # No store may still authenticate as the legacy identity; otherwise deleting
  # the role would take every ExternalSecret down with it.
  if ! kubectl --context "$KUBE_CONTEXT" get clustersecretstore -o json \
      | jq -e '[.items[].spec.provider.openBao.auth.kubernetes.role] | index("external-secrets") | not' >/dev/null; then
    echo "error: a ClusterSecretStore still logs in as role external-secrets; finish the store switch first" >&2
    exit 1
  fi
  REMOTE=$REMOTE_RETIRE
else
  REMOTE=$REMOTE_APPLY
fi

# Writes must reach the raft leader; the body is idempotent, so try each pod.
out=""
for pod in $PODS; do
  if [[ "$MODE" == "--retire-legacy" ]]; then
    if out=$(run_remote "$pod" <<<"$REMOTE" 2>&1); then
      printf 'applied via %s\n%s\n' "$pod" "$out"
      exit 0
    fi
  else
    if out=$(run_remote "$pod" "${domains[@]}" <<<"$REMOTE" 2>&1); then
      printf 'applied via %s\n%s\n' "$pod" "$out"
      exit 0
    fi
  fi
done
printf 'error: every pod failed; last (%s) said:\n%s\n' "$pod" "$out" >&2
exit 1
