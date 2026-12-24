#!/usr/bin/env bash
# Creates zot push users for app repos: <name>-ci, with a random password.
#
#   nix shell nixpkgs#apacheHttpd nixpkgs#openssl nixpkgs#jq -c ./scripts/zot-ci-users.sh <name>...
#
# Per name: stores {username, token} in OpenBao john2143-com/default/zot-<name>-ci (read by CI
# through the role <name>-ci-registry, scripts/bao-forgejo-ci.sh) and adds a bcrypt line to
# john2143-com/default/zot-htpasswd, which ESO renders into Secret zot-htpasswd. The user can do
# nothing until workloads/zot/configmap.yaml grants it a repository. A name that already has a
# KV entry is left alone, so a rerun is safe. Prints names only.
# Needs `bao` logged in with an admin token.
set -euo pipefail
: "${BAO_ADDR:=https://openbao.ts.2143.me}"
export BAO_ADDR
KV=john2143-com/default
[ $# -gt 0 ] || { sed -n '2,12p' "$0" >&2; exit 2; }
for c in htpasswd openssl jq bao; do command -v "$c" >/dev/null || { echo "missing: $c" >&2; exit 1; }; done
bao token lookup >/dev/null || { echo "error: bao is not logged in at $BAO_ADDR" >&2; exit 1; }

for name in "$@"; do
  [[ $name =~ ^[a-z0-9-]+$ ]] || { echo "bad name: $name" >&2; exit 2; }
  user=$name-ci
  users=$(bao kv get -mount=consumers -field=htpasswd "$KV/zot-htpasswd")
  [ -n "$users" ] || { echo "zot-htpasswd is empty, refusing to write" >&2; exit 1; }
  if token=$(bao kv get -mount=consumers -field=token "$KV/zot-$user" 2>/dev/null); then
    if grep -q "^$user:" <<<"$users"; then echo "$user: exists"; continue; fi
  else
    token=$(openssl rand -base64 33)
    # cas=0: create only, so a failed read above can never overwrite a password.
    jq -n --arg u "$user" --rawfile t <(printf %s "$token") '{username:$u,token:$t}' |
      bao kv put -mount=consumers -cas=0 "$KV/zot-$user" - >/dev/null
  fi
  line=$(printf %s "$token" | htpasswd -niBC 10 "$user" | head -1)
  { grep -v "^$user:" <<<"$users" || true; printf '%s\n' "$line"; } |
    bao kv patch -mount=consumers "$KV/zot-htpasswd" htpasswd=- >/dev/null
  echo "$user: created"
done
