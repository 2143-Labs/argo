#!/usr/bin/env bash
# Write OpenBao policy eso-read: the read-only grant behind the external-secrets
# Kubernetes-auth role that ClusterSecretStore/openbao logs in with. This file is
# the policy's source of truth; docs/2026-09-13-secrets-inventory.md points here.
#
#   nix develop -c ./scripts/bao-bootstrap.sh
#
# Needs kubectl (context $KUBE_CONTEXT, default closet-as-admin) with pods/exec
# in namespace $OPENBAO_NAMESPACE (default openbao), and an admin token
# (root, or the openbao-admin token from `bao login -method=oidc` with
# BAO_ADDR=https://openbao.ts.2143.me; paste `bao print token`). It is read from
# the terminal with echo off, passed to the pod on stdin, and never appears in
# argv or on disk.
#
# It writes policy eso-read only, and asserts (does not write) that role
# auth/kubernetes/role/external-secrets references it. It does NOT manage the
# kubernetes-doks or jwt-timestone mounts, the nonprod AppRole, the
# openbao-snapshot role, or OIDC: those are recorded in
# docs/2026-11-11-doks-openbao-auth.md, docs/2026-09-13-secrets-inventory.md and
# the chart values, and rewriting them from a guess would drop parameters this
# script cannot see. Idempotent: rerun after any change to the policy below.
# Check the result with scripts/verify-secrets.sh.
set -euo pipefail

KUBE_CONTEXT="${KUBE_CONTEXT:-closet-as-admin}"
NS="${OPENBAO_NAMESPACE:-openbao}"
PODS="openbao-0 openbao-1 openbao-2"

{ exec 3</dev/tty; } 2>/dev/null || { echo "error: no terminal to read the token from" >&2; exit 1; }
read -rsp 'OpenBao admin token (root or OIDC openbao-admin): ' token <&3; printf '\n' >&2
exec 3<&-
[[ -n "$token" ]] || { echo "error: empty token" >&2; exit 1; }

# shellcheck disable=SC2016 # the sh -c body expands in the pod
run_remote() { # $1 = pod; remote script on stdin, after the token line
  { printf '%s\n' "$token"; cat; } | kubectl --context "$KUBE_CONTEXT" -n "$NS" \
      exec -i "$1" -- env BAO_ADDR=http://127.0.0.1:8210 \
      sh -c 'IFS= read -r t; export BAO_TOKEN="$t"; exec sh -s'
}

# Runs inside the pod (busybox sh, no jq). 127.0.0.1:8210 is the pod's own
# plaintext listener (apps/openbao.yaml), so no CA is needed.
REMOTE=$(cat <<'SH'
set -eu
if ! bao status >/dev/null 2>&1; then
  echo "error: OpenBao is sealed or unreachable" >&2; exit 1
fi
if ! bao secrets list | awk '{print $1}' | grep -qx 'consumers/'; then
  echo "error: kv mount consumers/ not found" >&2; exit 1
fi
echo "current eso-read, recorded before overwrite:"
bao policy read eso-read || echo "(absent)"
echo "kubernetes-auth roles referencing eso-read:"
for r in $(bao list auth/kubernetes/role 2>/dev/null); do
  p=$(bao read -field=token_policies "auth/kubernetes/role/$r" 2>/dev/null || true)
  case "$p" in *eso-read*) echo "  ${r} (${p})" ;; esac
done
bao policy write eso-read - >/dev/null <<'POLICY'
path "consumers/data/john2143-com/*"     { capabilities = ["read"] }
path "consumers/data/edge/*"             { capabilities = ["read"] }
path "consumers/metadata/john2143-com/*" { capabilities = ["read", "list"] }
path "consumers/metadata/edge/*"         { capabilities = ["read", "list"] }
path "sys/mounts"                        { capabilities = ["read", "list"] }
path "sys/mounts/*"                      { capabilities = ["read", "list"] }
POLICY
policies=$(bao read -field=token_policies auth/kubernetes/role/external-secrets 2>/dev/null || true)
case "$policies" in
  *eso-read*) ;;
  *) echo "error: role external-secrets does not reference eso-read ($policies)" >&2; exit 1 ;;
esac
echo "policy eso-read (effective):"
bao policy read eso-read
SH
)

# Writes must reach the raft leader; the body is idempotent, so try each pod.
out=""
for pod in $PODS; do
  if out=$(run_remote "$pod" <<<"$REMOTE" 2>&1); then
    printf 'applied via %s\n%s\n' "$pod" "$out"
    exit 0
  fi
done
printf 'error: every pod failed; last (%s) said:\n%s\n' "$pod" "$out" >&2
exit 1
