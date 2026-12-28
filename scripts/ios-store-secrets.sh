#!/usr/bin/env bash
# Stores what CI needs to sign and upload our iPhone apps in OpenBao, at
# consumers/john2143-com/default/appstore. Run it on the MacBook after making a new distribution
# certificate or App Store Connect key (docs/new-iphone-app.md). It prints nothing secret.
#
#   bao login -method=oidc     # with BAO_ADDR=https://openbao.ts.2143.me
#   scripts/ios-store-secrets.sh <key-id> <issuer-id>
#
# The key file is ~/.appstoreconnect/private_keys/AuthKey_<key-id>.p8. macOS asks once whether
# `security` may export the certificate: type the login password and choose Allow.
set -euo pipefail
export BAO_ADDR=${BAO_ADDR:-https://openbao.ts.2143.me}
key_id=${1:?usage: ios-store-secrets.sh <key-id> <issuer-id>} issuer=${2:?usage: ios-store-secrets.sh <key-id> <issuer-id>}
team=M26459CF79 path=john2143-com/default/appstore
key=$HOME/.appstoreconnect/private_keys/AuthKey_$key_id.p8
[ -f "$key" ] || { echo "no $key" >&2; exit 1; }
bao token lookup >/dev/null 2>&1 || { echo "not signed in at $BAO_ADDR: bao login -method=oidc" >&2; exit 1; }
umask 077
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT; trap 'exit 130' INT TERM HUP
ssl=/usr/bin/openssl # its PKCS#12 files are the kind `security import` reads

# The keychain exports every identity at once; keep only the distribution certificate.
PW=$($ssl rand -hex 24); export PW
security export -k "$HOME/Library/Keychains/login.keychain-db" -t identities -f pkcs12 -P "$PW" -o "$work/all.p12" >/dev/null
security find-certificate -a -c "Apple Distribution" -p "$HOME/Library/Keychains/login.keychain-db" >"$work/certs.pem"
awk -v d="$work" '/BEGIN CERT/ {n++} {print > (d "/cert" n ".pem")}' "$work/certs.pem"
$ssl pkcs12 -in "$work/all.p12" -nocerts -nodes -passin env:PW 2>/dev/null |
  awk -v d="$work" '/BEGIN .*PRIVATE KEY/ {n++; on = 1} on {print > (d "/key" n ".pem")} /END .*PRIVATE KEY/ {on = 0}'
found=
for cert in "$work"/cert[0-9]*.pem; do
  $ssl x509 -in "$cert" -noout -subject | grep -q "$team" || continue
  $ssl x509 -in "$cert" -noout -checkend 86400 >/dev/null || continue
  for k in "$work"/key[0-9]*.pem; do
    [ "$($ssl x509 -in "$cert" -noout -pubkey)" = "$($ssl pkey -in "$k" -pubout)" ] || continue
    [ -z "$found" ] || { echo "two valid distribution certificates: delete the old one in Keychain Access" >&2; exit 1; }
    found=1
    $ssl pkcs12 -export -inkey "$k" -in "$cert" -name "Apple Distribution" -passout env:PW -out "$work/dist.p12"
    serial=$($ssl x509 -in "$cert" -noout -serial | cut -d= -f2)
    ends=$($ssl x509 -in "$cert" -noout -enddate | cut -d= -f2)
  done
done
[ -n "$found" ] || { echo "no valid Apple Distribution certificate with its key for team $team in the login keychain" >&2; exit 1; }
$ssl base64 -A -in "$work/dist.p12" -out "$work/dist.b64"

jq -n --rawfile key "$key" --rawfile p12 "$work/dist.b64" --arg key_id "$key_id" --arg issuer "$issuer" \
  --arg team "$team" --arg serial "$serial" \
  '{key: $key, key_id: $key_id, issuer: $issuer, team_id: $team, p12: $p12, p12_password: env.PW, certificate_serial: $serial}' |
  bao kv put -mount=consumers "$path" - >/dev/null
echo "Stored key $key_id and certificate $serial, which ends $ends."
