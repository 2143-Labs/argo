#!/usr/bin/env bash
# Runs an iPhone build with everything it needs to sign for the App Store and upload, then waits
# until Apple has accepted the build. For Forgejo Actions jobs on the MacBook runner; the guide is
# docs/new-iphone-app.md.
#
#   scripts/ios-signing.sh <bundle-id> <command...>
#
# Reads OpenBao consumers/john2143-com/default/appstore with the job's OIDC token (role
# ios-release, scripts/bao-forgejo-ci.sh), or the JSON file $APPSTORE_JSON when that is set.
# Makes the store profile "CI <bundle-id>" through the App Store Connect API when it is missing,
# invalid (a capability was changed) or lacks the certificate. The command then sees:
#   IOS_CERTIFICATE, IOS_CERTIFICATE_PASSWORD, IOS_MOBILE_PROVISION, APPLE_DEVELOPMENT_TEAM
#       Tauri signs by hand with these, in a throwaway keychain; no Apple account in Xcode needed
#   ASC_API_KEY_ID, ASC_API_ISSUER, API_PRIVATE_KEYS_DIR    for xcrun altool --upload-app
# The command must use the minutes since 1970 as the build number, $(( $(date -u +%s) / 60 )).
# Set UPLOAD=0 for a command that uploads nothing: the wait at the end is skipped.
set -euo pipefail
bundle=${1:?usage: ios-signing.sh <bundle-id> <command...>}; shift
[ "$#" -gt 0 ] || { echo "usage: ios-signing.sh <bundle-id> <command...>" >&2; exit 2; }
here=$(cd "$(dirname "$0")" && pwd)
umask 077
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT; trap 'exit 130' INT TERM HUP

json=${APPSTORE_JSON:-}
if [ -z "$json" ]; then
  json=$work/appstore.json
  "$here/ci-openbao-read.sh" ios-release john2143-com/default/appstore "$json"
fi
field() { jq -er --arg f "$1" '.[$f]' "$json"; }
key_id=$(field key_id) issuer=$(field issuer) serial=$(field certificate_serial)
mkdir "$work/keys"; key=$work/keys/AuthKey_$key_id.p8
field key >"$key"

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }
asc() { # METHOD path [json] -> body; fails with Apple's message
  local now head claims sig out code
  now=$(date +%s)
  head=$(printf '{"alg":"ES256","kid":"%s","typ":"JWT"}' "$key_id" | b64url)
  claims=$(printf '{"iss":"%s","iat":%d,"exp":%d,"aud":"appstoreconnect-v1"}' "$issuer" "$now" "$((now + 600))" | b64url)
  # openssl signs in DER; a JWT wants the two 32-byte numbers side by side.
  sig=$(printf '%s.%s' "$head" "$claims" | openssl dgst -sha256 -sign "$key" -binary | openssl asn1parse -inform DER |
    awk -F: '/INTEGER/ {v = $NF; while (length(v) < 64) v = "0" v; printf "%s", substr(v, length(v) - 63)}' |
    perl -ne 'print pack("H*", $_)' | b64url)
  out=$work/response.json
  local args=(-g -sS -o "$out" -w '%{http_code}' -X "$1" "https://api.appstoreconnect.apple.com/v1/$2")
  [ -z "${3:-}" ] || args+=(-H 'Content-Type: application/json' -d "$3")
  code=$(curl -K <(printf 'header = "Authorization: Bearer %s.%s.%s"\n' "$head" "$claims" "$sig") "${args[@]}")
  case "$code" in
    2??) cat "$out" ;;
    *) echo "App Store Connect: $1 ${2%%\?*} answered $code: $(jq -r '[.errors[]?.detail] | join("; ")' "$out" 2>/dev/null)" >&2; return 1 ;;
  esac
}

app=$(asc GET "apps?filter[bundleId]=$bundle&fields[apps]=bundleId" | jq -r --arg b "$bundle" 'first(.data[] | select(.attributes.bundleId == $b) | .id) // empty')
if [ -z "$app" ]; then
  echo "App Store Connect has no app for $bundle. Make it by hand (Apps > + > New App); the API cannot." >&2
  [ "${UPLOAD:-1}" = 0 ] || exit 1
fi
bundle_id=$(asc GET "bundleIds?filter[identifier]=$bundle&limit=200" | jq -r --arg b "$bundle" 'first(.data[] | select(.attributes.identifier == $b) | .id) // empty')
[ -n "$bundle_id" ] || { echo "The Apple developer portal has no App ID $bundle. Register it first." >&2; exit 1; }
cert=$(asc GET "certificates?limit=200" | jq -r --arg s "$serial" 'first(.data[] | select(.attributes.serialNumber == $s) | .id) // empty')
[ -n "$cert" ] || { echo "The distribution certificate $serial is revoked or expired. Renew it: docs/new-iphone-app.md." >&2; exit 1; }

name="CI $bundle"
profile=$(asc GET "profiles?filter[name]=$(jq -rn --arg n "$name" '$n | @uri')&include=certificates&limit=200" |
  jq -c --arg n "$name" 'first(.data[] | select(.attributes.name == $n)) // empty')
if [ -n "$profile" ] && ! jq -e --arg c "$cert" '.attributes.profileState == "ACTIVE" and any(.relationships.certificates.data[]; .id == $c)' <<<"$profile" >/dev/null; then
  echo "The profile \"$name\" is no longer valid; making a new one."
  asc DELETE "profiles/$(jq -r .id <<<"$profile")" >/dev/null
  profile=
fi
if [ -z "$profile" ]; then
  profile=$(asc POST profiles "$(jq -n --arg n "$name" --arg b "$bundle_id" --arg c "$cert" '{data: {type: "profiles",
    attributes: {name: $n, profileType: "IOS_APP_STORE"},
    relationships: {bundleId: {data: {type: "bundleIds", id: $b}}, certificates: {data: [{type: "certificates", id: $c}]}}}}')" | jq -c .data)
  echo "Made the profile \"$name\"."
fi

IOS_CERTIFICATE=$(field p12) IOS_CERTIFICATE_PASSWORD=$(field p12_password)
IOS_MOBILE_PROVISION=$(jq -er .attributes.profileContent <<<"$profile")
APPLE_DEVELOPMENT_TEAM=$(field team_id)
export IOS_CERTIFICATE IOS_CERTIFICATE_PASSWORD IOS_MOBILE_PROVISION APPLE_DEVELOPMENT_TEAM
export ASC_API_KEY_ID=$key_id ASC_API_ISSUER=$issuer API_PRIVATE_KEYS_DIR=$work/keys
started=$(($(date -u +%s) / 60))
"$@"
[ "${UPLOAD:-1}" != 0 ] || exit 0

# altool's "no errors" only means the file arrived. Testers get nothing until Apple has processed it.
echo "Waiting for Apple to process the build."
for _ in $(seq 1 60); do
  # Build numbers are minutes since 1970, so an older build cannot be mistaken for this one.
  build=$(asc GET "builds?filter[app]=$app&sort=-uploadedDate&limit=1" |
    jq -c --argjson t "$started" 'first(.data[]? | select((.attributes.version | tonumber? // 0) >= $t)) // empty')
  case "$(jq -r '.attributes.processingState' <<<"${build:-null}" 2>/dev/null)" in
    VALID)
      jq -r '"Apple accepted build \(.attributes.version). It works until \(.attributes.expirationDate[0:10])."' <<<"$build"
      state=$(asc GET "builds/$(jq -r .id <<<"$build")/buildBetaDetail" | jq -r .data.attributes.internalBuildState)
      [ "$state" != MISSING_EXPORT_COMPLIANCE ] ||
        echo "::warning::Nobody can install it yet: answer the encryption question in App Store Connect > TestFlight."
      exit 0
      ;;
    FAILED | INVALID) echo "Apple refused the build: $(jq -r .attributes.processingState <<<"$build"). See App Store Connect > TestFlight." >&2; exit 1 ;;
  esac
  sleep 30
done
echo "Apple had not finished after 30 minutes. Check App Store Connect > TestFlight." >&2
exit 1
