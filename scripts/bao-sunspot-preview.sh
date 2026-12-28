#!/usr/bin/env bash
# Seed OpenBao for the Sunspot test servers and write the bench-side files.
#
#   nix shell nixpkgs#openssl nixpkgs#jq -c ./scripts/bao-sunspot-preview.sh
#
# Needs `bao` logged in at $BAO_ADDR with an admin token (paste `bao print
# token` after `bao login -method=oidc`). Creates two entries in mount
# `consumers`, leaving an entry that already exists alone (-cas=0):
#   shared/sunspot-preview/server      data_key (64 hex) and session_token
#                                      (32 random octets, base64url)
#   shared/sunspot-preview/device-keys 16 keys of 32 hex digits, identities
#                                      2143000000000f00 to 2143000000000f0f
# Prints names only. Then writes the session token to
# ~/.local/state/sunspot-hil/fake/preview/session and each key to
# ~/.local/state/sunspot-hil/fake/pool/<identity> (directories 0700, files
# 0600), so no later step needs an OpenBao login. Safe to run twice: a second
# run keeps the entries and rewrites the local files from them.
set -euo pipefail

: "${BAO_ADDR:=https://openbao.ts.2143.me}"
export BAO_ADDR
MOUNT=consumers
SERVER_PATH=shared/sunspot-preview/server
KEYS_PATH=shared/sunspot-preview/device-keys
STATE="${SUNSPOT_HIL_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/sunspot-hil}/fake"

for t in bao jq openssl; do
  command -v "$t" >/dev/null || { echo "error: $t not found" >&2; exit 1; }
done
bao token lookup >/dev/null || { echo "error: bao is not logged in at $BAO_ADDR" >&2; exit 1; }

read_kv() { # path: print the KV v2 JSON, non-zero if absent or malformed
  local out
  out=$(bao kv get -mount="$MOUNT" -format=json "$1" 2>/dev/null) || return 1
  jq -e '.data.data | type == "object"' >/dev/null <<<"$out" || return 1
  printf '%s\n' "$out"
}

ensure_entry() { # path json: create only if absent (-cas=0), print created/exists
  local path=$1 json=$2
  if read_kv "$path" >/dev/null; then
    echo "$path: exists"
    return 0
  fi
  if ! printf '%s' "$json" | bao kv put -mount="$MOUNT" -cas=0 "$path" - >/dev/null 2>&1; then
    # A concurrent run may have created it between the read and the write.
    if read_kv "$path" >/dev/null; then
      echo "$path: exists"
      return 0
    fi
    echo "error: could not create $path (token needs create on $MOUNT/data/$path)" >&2
    return 1
  fi
  echo "$path: created"
}

# Generated secrets reach jq through its environment, never its argv: an argv
# is visible in the process list to every user of the machine.
data_key=$(openssl rand -hex 32)
session_token=$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n')
server_secret=$(DATA_KEY="$data_key" SESSION_TOKEN="$session_token" \
  jq -n '{data_key: env.DATA_KEY, session_token: env.SESSION_TOKEN}')
unset data_key session_token
ensure_entry "$SERVER_PATH" "$server_secret"
unset server_secret

server_json=$(read_kv "$SERVER_PATH") || {
  echo "error: cannot read $SERVER_PATH" >&2
  exit 1
}
data_key=$(jq -r '.data.data.data_key // ""' <<<"$server_json")
session=$(jq -r '.data.data.session_token // ""' <<<"$server_json")
if [[ ! $data_key =~ ^[0-9a-fA-F]{64}$ ]]; then
  echo "error: $SERVER_PATH has no 64-hex data_key; leaving it alone" >&2
  exit 1
fi
if [[ -z "$session" ]]; then
  echo "error: $SERVER_PATH has no session_token; leaving it alone" >&2
  exit 1
fi

device_keys='{}'
for i in {0..15}; do
  id=$(printf '2143000000000f%02x' "$i")
  device_key=$(openssl rand -hex 16)
  device_keys=$(DEVICE_KEY="$device_key" jq -c --arg id "$id" \
    '. + {($id): env.DEVICE_KEY}' <<<"$device_keys")
  unset device_key
done
ensure_entry "$KEYS_PATH" "$device_keys"
unset device_keys

keys_json=$(read_kv "$KEYS_PATH") || {
  echo "error: cannot read $KEYS_PATH" >&2
  exit 1
}

declare -a IDS=()
declare -a VALUES=()
for i in {0..15}; do
  id=$(printf '2143000000000f%02x' "$i")
  key=$(jq -r --arg id "$id" '.data.data[$id] // ""' <<<"$keys_json")
  if [[ ! $key =~ ^[0-9a-fA-F]{32}$ ]]; then
    echo "error: $KEYS_PATH has no 32-hex key for $id; leaving it alone" >&2
    exit 1
  fi
  IDS+=("$id")
  VALUES+=("$key")
done

umask 077
mkdir -p "$STATE/preview" "$STATE/pool"
chmod 700 "$STATE" "$STATE/preview" "$STATE/pool"
printf '%s' "$session" >"$STATE/preview/session"
chmod 600 "$STATE/preview/session"
for i in "${!IDS[@]}"; do
  printf '%s' "${VALUES[$i]}" >"$STATE/pool/${IDS[$i]}"
  chmod 600 "$STATE/pool/${IDS[$i]}"
done
echo "session: written"
echo "pool: written (${#IDS[@]} keys)"
