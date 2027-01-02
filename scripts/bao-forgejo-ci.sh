#!/usr/bin/env bash
# Manage the OpenBao jwt-forgejo auth mount that Forgejo Actions jobs on
# git.2143.me log in through. This file is its source of truth.
#
#   BAO_ADDR=https://openbao.ts.2143.me ./scripts/bao-forgejo-ci.sh
#   ssh arch 'BAO_ADDR=https://openbao.ts.2143.me bash -s' < scripts/bao-forgejo-ci.sh
#
# A job that sets `enable-openid-connect: true` gets ACTIONS_ID_TOKEN_REQUEST_URL
# and _TOKEN, mints a JWT with audience https://openbao.ts.2143.me (issuer
# https://git.2143.me/api/actions) and exchanges it at
# auth/jwt-forgejo/login for a 10-minute batch token. Each role binds the
# Forgejo repository and owner by name, plus ref and event where it grants a
# production write. No CI credential is stored in Forgejo.
#
# Managed here:
#   mount  jwt-forgejo           OIDC discovery against Forgejo Actions
#   policy dotfiles-ci-registry  read zot-dotfiles-ci (zot push user dotfiles-ci)
#   policy argo-ci-registry      read zot-argo-ci (zot push user argo-ci)
#   policy github-nix-read       read github-nix-token (nix access-tokens for github.com)
#   policy fleet-deploy-read     read fleet-deploy (deploy key, rots4 read key, ntfy file)
#   policy <name>-ci-registry    read zot-<name>-ci, one per app repo (APPS below); the
#                                users come from scripts/zot-ci-users.sh
#   policy appstore-read         read appstore (App Store Connect key, distribution certificate)
#   policy rots4-ci-steam-login  read rots4-ci-steam-login (cached SteamPipe login, rots4 steam/README.md)
#   policy rots4-ci-steam-publisher  read rots4-ci-steam-publisher (Steamworks publisher key, Promote only)
#   roles  see the table below
#
# Not managed here: the policies rots4-ci-registry, rots4-ci-releases,
# ci-status-production and ci-edge-drift (shared with the jwt-github mount,
# written when that mount was set up), the
# jwt-github mount and the KV values the policies read.
#
# Needs `bao` logged in with an admin token (BAO_ADDR set). Idempotent: rerun
# after any change below.
set -euo pipefail

: "${BAO_ADDR:?set BAO_ADDR=https://openbao.ts.2143.me}"
export BAO_ADDR
FORGEJO_ISSUER=https://git.2143.me/api/actions
KV=consumers/data/john2143-com/default

bao token lookup >/dev/null || { echo "error: bao is not logged in at $BAO_ADDR" >&2; exit 1; }

if ! bao auth list -format=json | grep -q '"jwt-forgejo/"'; then
  bao auth enable -path=jwt-forgejo jwt >/dev/null
  echo "enabled auth/jwt-forgejo"
fi
bao write auth/jwt-forgejo/config \
  oidc_discovery_url="$FORGEJO_ISSUER" \
  bound_issuer="$FORGEJO_ISSUER" >/dev/null

read_policy() { # name kv-subpath
  bao policy write "$1" - >/dev/null <<POLICY
path "$KV/$2" { capabilities = ["read"] }
POLICY
  echo "policy $1"
}
read_policy dotfiles-ci-registry zot-dotfiles-ci
read_policy argo-ci-registry zot-argo-ci
read_policy github-nix-read github-nix-token
read_policy fleet-deploy-read fleet-deploy
read_policy appstore-read appstore
read_policy rots4-ci-steam-login rots4-ci-steam-login
read_policy rots4-ci-steam-publisher rots4-ci-steam-publisher

# <name> <owner/repo>: app repos that push their image to zot as user <name>-ci.
# Dino-Dash and Moss-And-Wool live on GitHub and are built by 2143-Labs/game-builds.
APPS='
how-poe-sale  2143-Labs/how.poe.sale
steam-lobby   2143-Labs/steam-lobby
dino-dash     2143-Labs/game-builds
moss-and-wool 2143-Labs/game-builds
balabusta     2143-Labs/balabusta
big-oil       2143-Labs/big_oil
listen-brick  John2143/listen-brick
photo-streams 2143-Labs/photo-streams
sunspot       2143-Labs/sunspot
'
while read -r name _; do
  [ -z "$name" ] || read_policy "$name-ci-registry" "zot-$name-ci"
done <<<"$APPS"

role() { # name bound_claims-json token_policies-json [bound_claims_type: string (default) or glob]
  bao write "auth/jwt-forgejo/role/$1" - >/dev/null <<ROLE
{
  "role_type": "jwt",
  "bound_audiences": ["https://openbao.ts.2143.me"],
  "user_claim": "repository",
  "bound_claims_type": "${4:-string}",
  "bound_claims": $2,
  "token_policies": $3,
  "token_type": "batch",
  "token_ttl": "10m",
  "token_max_ttl": "10m"
}
ROLE
  echo "role $1"
}

ROTS4='"repository": "2143-Labs/rots4", "repository_owner": "2143-Labs"'
ROTS4_MAIN="$ROTS4"', "ref": "refs/heads/main", "event_name": "push"'
ROTS4_TAG="$ROTS4"', "ref": "refs/tags/v*", "event_name": "push"'
DOTFILES='"repository": "John2143/dotfiles", "repository_owner": "John2143", "ref": "refs/heads/master"'
ARGO='"repository": "2143-Labs/argo", "repository_owner": "2143-Labs", "ref": "refs/heads/main"'

role rots4-ci-registry "{ $ROTS4 }" '["rots4-ci-registry"]'
role rots4-ci-releases "{ $ROTS4_MAIN }" '["rots4-ci-releases"]'
# Pushing a v* tag releases to Steam (rots4 .github/workflows/steam-release.yml).
role rots4-ci-steam "{ $ROTS4_TAG }" '["rots4-ci-releases", "rots4-ci-steam-login"]' glob
# The Promote button (rots4 .github/workflows/promote.yml): only John, only from main.
role rots4-ci-steam-promote "{ $ROTS4, \"ref\": \"refs/heads/main\", \"event_name\": \"workflow_dispatch\", \"actor\": \"John2143\" }" \
  '["rots4-ci-releases", "rots4-ci-steam-publisher"]'
role ci-fleet-deploy "{ $DOTFILES, \"event_name\": [\"push\", \"schedule\", \"workflow_dispatch\"] }" \
  '["fleet-deploy-read", "github-nix-read"]'
role dotfiles-ci-registry "{ $DOTFILES, \"event_name\": [\"push\", \"workflow_dispatch\"] }" \
  '["dotfiles-ci-registry", "github-nix-read"]'
role argo-ci-registry "{ $ARGO, \"event_name\": [\"push\", \"workflow_dispatch\"] }" \
  '["argo-ci-registry"]'

# Any ref: PR builds push preview images. A fork PR gets no OIDC token at all.
while read -r name repo; do
  [ -z "$name" ] || role "$name-ci-registry" \
    "{ \"repository\": \"$repo\", \"repository_owner\": \"${repo%%/*}\" }" "[\"$name-ci-registry\"]"
done <<<"$APPS"

on() { # owner/repo ref events-json -> bound_claims
  echo "{ \"repository\": \"$1\", \"repository_owner\": \"${1%%/*}\", \"ref\": \"refs/heads/$2\", \"event_name\": $3 }"
}
role status-production "$(on 2143-Labs/status main '["push", "workflow_dispatch"]')" '["ci-status-production"]'
role ci-edge-drift "$(on 2143-Labs/edge-tofu main '["schedule", "workflow_dispatch"]')" \
  '["ci-edge-drift", "github-nix-read"]'

# iPhone apps that upload to TestFlight from the MacBook runner (scripts/ios-signing.sh,
# docs/new-iphone-app.md). By hand and from the default branch only: the key and the certificate
# can publish any of our apps.
role ios-release '{
  "repository": ["2143-Labs/Slapp", "2143-Labs/sunspot", "2143-Labs/photo-streams"],
  "ref": ["refs/heads/main", "refs/heads/master"],
  "event_name": "workflow_dispatch"
}' '["appstore-read"]'
