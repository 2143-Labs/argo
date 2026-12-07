#!/usr/bin/env bash
# Copy the secrets several namespaces legitimately share into the
# `shared/<domain>/` prefixes, so ESO can read them with a domain-scoped policy
# (eso-shared-<d>, written by scripts/bao-bootstrap.sh) instead of the
# cluster-wide grant it had before. Values never leave this process: every read
# is piped into the write, only SHA-256 prefixes are printed.
#
#   export BAO_ADDR=https://openbao.ts.2143.me
#   bao login -method=oidc
#   nix develop -c ./scripts/bao-move-shared.sh
#   nix develop -c ./scripts/bao-move-shared.sh --delete-old [<old path>...]
#
# Default mode copies each row: it refuses unless the token can create/update
# the new path and read the old one, refuses to overwrite a different value, and
# verifies the read-back hash. Idempotent: a row whose copy already matches
# prints `same`.
#
# --delete-old removes the old copy (or, for the ntfy row, just the moved field)
# and only after proving the new path still holds the identical value. Pass old
# paths to limit the deletion to those rows; with no arguments it deletes every
# row. Run it only after the consumers have been switched over.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

for t in bao jq; do
  command -v "$t" >/dev/null || { echo "error: $t not found; run via nix develop" >&2; exit 1; }
done

MOUNT=consumers

# old|new|field — field empty means the whole secret. Keep in step with
# bootstrap/external-secrets/values-prod.yaml sharedDomains and the move table
# in docs/2026-09-13-secrets-inventory.md.
ROWS=(
  'john2143-com/default/db-backup-s3|shared/db-backup-home/s3|'
  'john2143-com/default/db-backup-s3-biz|shared/db-backup-biz/s3|'
  'john2143-com/stalwart/scaleway-tem-smtp|shared/mail/scaleway-tem-smtp|'
  'john2143-com/ddns/desec-ddns|shared/ntfy/alerts|ntfy_url'
  'john2143-com/ddns/desec-aross-studio|john2143-com/cert-manager/desec-aross-studio|'
  'john2143-com/default/zot-cluster-pull|shared/registry/zot-cluster-pull|'
  'john2143-com/rots-preview/rots-authserver-secret|shared/rots-preview/rots-authserver-secret|'
  'john2143-com/timestone-roadmap/vikunja-link-share|shared/timestone/vikunja-link-share|'
)

MODE=${1:-}
case "$MODE" in
  ""|--delete-old) ;;
  *) echo "error: unknown argument '$MODE' (only --delete-old [<old path>...])" >&2; exit 1 ;;
esac

hash_of() { printf '%s' "$1" | sha256sum | cut -d' ' -f1; }
# `bao token capabilities` answers with comma-separated words (or `root`), so
# split on commas and whitespace before comparing; a substring test would miss
# `create` in "create, delete, ...".
has_cap() { printf '%s\n' "$1" | tr ',' '\n' | tr -d ' ' | grep -qx -- "$2"; }
die() { echo "error: $*" >&2; exit 1; }

# value_of <kv json> <field> — canonical JSON of what the row moves.
value_of() {
  if [[ -n "$2" ]]; then
    printf '%s' "$1" | jq -cS --arg f "$2" '{($f): .data.data[$f]}'
  else
    printf '%s' "$1" | jq -cS '.data.data'
  fi
}

if [[ "$MODE" == "" ]]; then
  for row in "${ROWS[@]}"; do
    IFS='|' read -r old new field <<<"$row"
    ncap=$(bao token capabilities "$MOUNT/data/$new")
    for want in create update; do
      has_cap "$ncap" "$want" || die "token lacks $want on $MOUNT/data/$new"
    done
    ocap=$(bao token capabilities "$MOUNT/data/$old")
    has_cap "$ocap" read || die "token lacks read on $MOUNT/data/$old"

    oldjson=$(bao kv get -mount="$MOUNT" -format=json "$old" 2>/dev/null) \
      || die "cannot read $old"
    src=$(value_of "$oldjson" "$field")
    [[ "$src" != 'null' ]] || die "$old has no field '$field'"

    if existing=$(bao kv get -mount="$MOUNT" -format=json "$new" 2>/dev/null); then
      cur=$(printf '%s' "$existing" | jq -cS '.data.data')
      if [[ "$(hash_of "$cur")" == "$(hash_of "$src")" ]]; then
        echo "same $new"
        continue
      fi
      die "conflict $new (holds a different value)"
    fi

    printf '%s' "$src" | bao kv put -mount="$MOUNT" "$new" @/dev/stdin >/dev/null
    reread=$(bao kv get -mount="$MOUNT" -format=json "$new" | jq -cS '.data.data')
    [[ "$(hash_of "$reread")" == "$(hash_of "$src")" ]] \
      || die "read-back of $new does not match what was written"
    echo "copied $old -> $new sha256:$(hash_of "$reread" | cut -c1-12)"
  done
  exit 0
fi

# --delete-old [<old path>...]
declare -A only=()
for a in "$@"; do only[$a]=1; done
n=0
for row in "${ROWS[@]}"; do
  IFS='|' read -r old new field <<<"$row"
  if [[ "${#only[@]}" -gt 0 && -z "${only[$old]:-}" ]]; then
    continue
  fi
  if ! oldjson=$(bao kv get -mount="$MOUNT" -format=json "$old" 2>/dev/null); then
    echo "already absent: $old"
    continue
  fi
  expected=$(value_of "$oldjson" "$field")
  newjson=$(bao kv get -mount="$MOUNT" -format=json "$new" 2>/dev/null) \
    || die "$new is missing; refusing to delete $old"
  cur=$(printf '%s' "$newjson" | jq -cS '.data.data')
  [[ "$(hash_of "$expected")" == "$(hash_of "$cur")" ]] \
    || die "$new differs from $old; refusing to delete"

  if [[ -n "$field" ]]; then
    printf '%s' "$oldjson" \
      | jq -cS --arg f "$field" '.data.data | del(.[$f])' \
      | bao kv put -mount="$MOUNT" "$old" @/dev/stdin >/dev/null
    echo "removed field $field from $old (value retained at $new)"
  else
    bao kv metadata delete -mount="$MOUNT" "$old" >/dev/null
    echo "deleted $old"
  fi
  n=$((n + 1))
done
[[ "$n" -gt 0 ]] || echo "nothing to delete"
