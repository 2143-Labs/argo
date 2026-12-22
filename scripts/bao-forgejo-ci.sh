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
#   policy dotfiles-ci-argo      read dotfiles-ci-argo (2143-Labs/argo deploy key)
#   policy argo-ci-registry      read zot-argo-ci (zot push user argo-ci)
#   policy john2143-com-ci-argo  read john2143-com-ci-argo (2143-Labs/argo deploy key)
#   policy github-nix-read       read github-nix-token (nix access-tokens for github.com)
#   roles  see the table below; all on jwt-forgejo except john2143-com-ci-argo,
#          which is on jwt-github because that repo still builds on GitHub Actions
#
# Not managed here: the policies rots4-ci-registry, rots4-ci-releases,
# rots4-ci-argo, fleet-patch-read and fleet-deploy-read (shared with the
# jwt-github mount, written when that mount was set up), the jwt-github mount,
# its other roles and the KV values the policies read. FLEET_ROLES (default ci-fleet-patch)
# picks which fleet roles to write: ci-fleet-patch, ci-fleet-deploy or both.
#
# Needs `bao` logged in with an admin token (BAO_ADDR set). Idempotent: rerun
# after any change below.
set -euo pipefail

: "${BAO_ADDR:?set BAO_ADDR=https://openbao.ts.2143.me}"
export BAO_ADDR
FLEET_ROLES="${FLEET_ROLES:-ci-fleet-patch}"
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
read_policy dotfiles-ci-argo dotfiles-ci-argo
read_policy argo-ci-registry zot-argo-ci
read_policy john2143-com-ci-argo john2143-com-ci-argo
read_policy github-nix-read github-nix-token
if ! bao policy read fleet-deploy-read >/dev/null 2>&1; then
  read_policy fleet-deploy-read fleet-deploy
fi

role() { # name bound_claims-json token_policies-json [mount]
  bao write "auth/${4:-jwt-forgejo}/role/$1" - >/dev/null <<ROLE
{
  "role_type": "jwt",
  "bound_audiences": ["https://openbao.ts.2143.me"],
  "user_claim": "repository",
  "bound_claims_type": "string",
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
DOTFILES='"repository": "John2143/dotfiles", "repository_owner": "John2143", "ref": "refs/heads/master"'
ARGO='"repository": "2143-Labs/argo", "repository_owner": "2143-Labs", "ref": "refs/heads/main"'

role rots4-ci-registry "{ $ROTS4 }" '["rots4-ci-registry"]'
role rots4-ci-releases "{ $ROTS4_MAIN }" '["rots4-ci-releases"]'
role rots4-ci-argo "{ $ROTS4_MAIN }" '["rots4-ci-argo"]'
for r in $FLEET_ROLES; do
  case "$r" in
    ci-fleet-patch)
      role ci-fleet-patch "{ $DOTFILES, \"event_name\": [\"schedule\", \"workflow_dispatch\"] }" \
        '["fleet-patch-read", "github-nix-read"]' ;;
    ci-fleet-deploy)
      role ci-fleet-deploy "{ $DOTFILES, \"event_name\": [\"push\", \"schedule\", \"workflow_dispatch\"] }" \
        '["fleet-deploy-read", "github-nix-read"]' ;;
    *) echo "error: unknown fleet role '$r'" >&2; exit 1 ;;
  esac
done
role dotfiles-ci-registry "{ $DOTFILES, \"event_name\": [\"push\", \"workflow_dispatch\"] }" \
  '["dotfiles-ci-registry", "github-nix-read"]'
role dotfiles-ci-argo "{ $DOTFILES, \"event_name\": [\"push\", \"workflow_dispatch\"] }" \
  '["dotfiles-ci-argo"]'
role argo-ci-registry "{ $ARGO, \"event_name\": [\"push\", \"workflow_dispatch\"] }" \
  '["argo-ci-registry"]'

# GitHub Actions. runner_environment keeps this key off the self-hosted runners. The
# `production` environment is not bound: a [direct-prod] commit deploys without it.
role john2143-com-ci-argo '{ "repository": "John2143/john2143.com", "repository_owner": "John2143", "ref": "refs/heads/master", "event_name": "push", "runner_environment": "github-hosted" }' \
  '["john2143-com-ci-argo"]' jwt-github
