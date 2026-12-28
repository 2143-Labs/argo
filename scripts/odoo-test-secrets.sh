#!/usr/bin/env bash
# Stores the secrets of test Odoo (apps/odoo-labs-test.yaml) and the test shops in OpenBao.
#
#   nix shell nixpkgs#openssl nixpkgs#jq -c ./scripts/odoo-test-secrets.sh [--replace oidc|stripe]...
#
# Asks for the Pocket ID client "odoo-labs-test" and the keys of the Stripe sandbox, without showing
# them, and makes the admin password and the shop API key itself. An entry that exists is kept,
# so a rerun is safe; --replace asks for that entry again. Prints names only.
# Needs `bao` logged in with an admin token.
# shellcheck disable=SC2034  # put() reads the variables by name
set -euo pipefail
: "${BAO_ADDR:=https://openbao.ts.2143.me}"
export BAO_ADDR
ODOO=john2143-com/odoo-labs-test
SHOP=john2143-com/sunspot-shop-test
replace=()
while [ $# -gt 0 ]; do
  case "$1 ${2:-}" in
    "--replace oidc" | "--replace stripe") replace+=("$2"); shift 2 ;;
    *) sed -n '2,10p' "$0" >&2; exit 2 ;;
  esac
done
for c in openssl jq bao; do command -v "$c" >/dev/null || { echo "missing: $c" >&2; exit 1; }; done
bao token lookup >/dev/null || { echo "error: bao is not logged in at $BAO_ADDR" >&2; exit 1; }

# present <path>: is there an entry? Any error other than "not found" stops the script.
present() {
  local err
  if err=$(bao kv get -mount=consumers -format=json "$1" 2>&1 >/dev/null); then return 0; fi
  grep -q 'No value found' <<<"$err" || { echo "cannot read $1" >&2; exit 1; }
  return 1
}
# put <path> <variable>...: stores those shell variables as one entry
put() {
  local path=$1 cas=() json='{}' n
  shift
  # cas=0: create only, so an entry made meanwhile is never overwritten.
  present "$path" || cas=(-cas=0)
  for n in "$@"; do json=$(jq --arg n "$n" --rawfile v <(printf %s "${!n}") '.[$n] = $v' <<<"$json"); done
  bao kv put -mount=consumers "${cas[@]}" "$path" - <<<"$json" >/dev/null
  echo "$path: stored"
}
# ask <variable> <prompt> [prefix]
ask() {
  local v
  while :; do
    read -rsp "$2: " v
    echo
    v=${v//[[:space:]]/}
    if [[ -n $v && $v == "${3:-}"* ]]; then break; fi
    if [[ -n ${3:-} ]]; then echo "  must start with $3, try again"; else echo "  empty, try again"; fi
  done
  printf -v "$1" %s "$v"
}
# wanted <entry>: ask for it?
wanted() {
  if [[ " ${replace[*]} " == *" $1 "* ]]; then return 0; fi
  if present "$ODOO/$1"; then echo "$ODOO/$1: exists"; return 1; fi
}

if wanted oidc; then
  ask OIDC_CLIENT_ID 'Pocket ID client "odoo-labs-test", client ID'
  ask OIDC_CLIENT_SECRET 'Pocket ID client "odoo-labs-test", client secret'
  put "$ODOO/oidc" OIDC_CLIENT_ID OIDC_CLIENT_SECRET
fi
if wanted stripe; then
  ask STRIPE_PUBLISHABLE_KEY "Stripe sandbox, publishable key (pk_test_...)" pk_test_
  ask STRIPE_SECRET_KEY "Stripe sandbox, secret key (sk_test_...)" sk_test_
  ask STRIPE_WEBHOOK_SECRET "Stripe sandbox, webhook signing secret (whsec_...)" whsec_
  put "$ODOO/stripe" STRIPE_PUBLISHABLE_KEY STRIPE_SECRET_KEY STRIPE_WEBHOOK_SECRET
fi
if wanted odoo-admin; then
  ODOO_ADMIN_PASSWORD=$(openssl rand -hex 24)
  put "$ODOO/odoo-admin" ODOO_ADMIN_PASSWORD
fi
# One key for both sides: test Odoo checks it, the test shops send it.
if wanted shop-api; then
  SUNSPOT_SHOP_API_KEY=$(openssl rand -hex 32)
  put "$ODOO/shop-api" SUNSPOT_SHOP_API_KEY
else
  SUNSPOT_SHOP_API_KEY=$(bao kv get -mount=consumers -field=SUNSPOT_SHOP_API_KEY "$ODOO/shop-api")
fi
if present "$SHOP/shop-api"; then echo "$SHOP/shop-api: exists"; else put "$SHOP/shop-api" SUNSPOT_SHOP_API_KEY; fi
echo "done"
