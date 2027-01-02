#!/usr/bin/env bash
# Authorized Integrations that let CI push to 2143-Labs/argo without a deploy key. This table is
# their source of truth.
#
#   ssh closet.local bash -s < scripts/forgejo-ci-integrations.sh
#
# Each row belongs to the Forgejo user argo-ci (not an admin) and gets scope write:repository on
# 2143-Labs/argo, or on the repo set before the row: `REPO=2143-Labs/2143-k8s fj <name> ...`
# (argo-ci needs write access there, through the org team argoci). A `pkg` row instead gets scope
# write:package, for pushing images to git.2143.me/2143-labs/<image>: its token is the password for
# `docker login git.2143.me -u argo-ci`. Forgejo cannot narrow that scope to one image, and argo-ci
# can only write packages of 2143-Labs, not of a user. The run creates missing rows, prints every audience (not
# secret: it goes in the workflow) and exits 1 when a live row differs from this table.
# Forgejo's CLI can only create. To change or delete one, sign in to git.2143.me as argo-ci with a
# Pocket ID one-time code: Settings → Authorized Integrations. An edit keeps the audience;
# deleting and rerunning gives a new one, which the workflow then needs.
set -euo pipefail
BOT=argo-ci REPO=2143-Labs/argo SCOPE=write:repository
GITHUB=https://token.actions.githubusercontent.com
FORGEJO=urn:forgejo:authorized-integrations:actions
pg=$(kubectl -n default get pods -l cnpg.io/cluster=forgejo-db,cnpg.io/instanceRole=primary \
  -o jsonpath='{.items[0].metadata.name}')
sql() { kubectl -n default exec -i "$pg" -c postgres -- psql -U postgres -d forgejo -At -F '|' -v ON_ERROR_STOP=1 <<<"$1"; }
[ "$(sql "select is_admin from \"user\" where lower_name='$BOT'")" = f ] || { echo "$BOT is missing or is an admin" >&2; exit 1; }
rc=0 names=

lookup() { # name -> audience|issuer scope all_repos repos rules
  sql "select ai.audience, ai.issuer||' '||ai.scope||' '||ai.resource_all_repos||' '||coalesce((select string_agg(r.owner_name||'/'||r.name, ',' order by r.id) from authorized_integ_resource_repo rr join repository r on r.id=rr.repo_id where rr.integ_id=ai.id),'-')||' '||(select string_agg((c->>'claim')||':'||(c->>'compare')||'='||coalesce((select string_agg(v, ',' order by v collate \"C\") from json_array_elements_text(c->'values') v), c->>'value'), ' ' order by c->>'claim' collate \"C\") from json_array_elements(ai.claim_rules->'rules') c) from authorized_integration ai join \"user\" u on u.id=ai.user_id where u.lower_name='$BOT' and ai.name='$1'"
}
canon() { # claim=value... in lookup's order; a * makes it a "glob" rule, a comma an "in" rule
  local a c v
  for a in "$@"; do
    c=${a%%=*} v=${a#*=}
    if [[ $v == *\** ]]; then echo "$c:glob=$v"
    elif [[ $v == *,* ]]; then echo "$c:in=$(tr , '\n' <<<"$v" | LC_ALL=C sort | paste -sd,)"
    else echo "$c:eq=$v"; fi
  done | LC_ALL=C sort | paste -sd' '
}
integration() { # name issuer claim=value...
  local name=$1 issuer=$2 a flags=() row want
  shift 2
  names+="${names:+,}'$name'"
  if [ "$REPO" = all ]; then want="$issuer $SCOPE true - $(canon "$@")"; else want="$issuer $SCOPE false $REPO $(canon "$@")"; fi
  row=$(lookup "$name")
  if [ -z "$row" ]; then
    for a in "$@"; do
      if [[ ${a#*=} == *\** ]]; then flags+=(--claim-glob "$a")
      elif [[ ${a#*=} == *,* ]]; then flags+=(--claim-in "$a")
      else flags+=(--claim-eq "$a"); fi
    done
    kubectl -n default exec deploy/forgejo -c forgejo -- forgejo --config /run/forgejo/app.ini \
      admin user create-authorized-integration --username "$BOT" --name "$name" --issuer "$issuer" \
      --description "argo scripts/forgejo-ci-integrations.sh" --scope "$SCOPE" --repo "$REPO" "${flags[@]}" </dev/null >/dev/null
    row=$(lookup "$name")
  fi
  echo "$name ${row%%|*}"
  [ "${row#*|}" = "$want" ] || { printf 'DRIFT %s\n  want %s\n  live %s\n' "$name" "$want" "${row#*|}" >&2; rc=1; }
}
gh() { local n=$1 repo=$2 id=$3; shift 3; integration "$n" "$GITHUB" "repository=$repo" "repository_id=$id" runner_environment=github-hosted "$@"; }
pkg() { SCOPE=write:package REPO=all fj "$@"; }
fj() { local n=$1 repo=$2 id=$3; shift 3; integration "$n" "$FORGEJO" "repository=$repo" "repository_id=$id" "$@"; }

gh john2143.com  John2143/john2143.com     30784085   ref=refs/heads/master event_name=push
gh balabusta     2143-Labs/balabusta       1396288106 ref=refs/heads/main event_name=push,schedule
gh how.poe.sale  2143-Labs/how.poe.sale    1442461994 ref=refs/heads/main event_name=push
gh listen-brick  John2143/listen-brick     1367345919 ref=refs/heads/main event_name=push
gh steam-lobby   2143-Labs/steam-lobby     1310845264 ref=refs/heads/main event_name=workflow_dispatch environment=reference
gh Dino-Dash     2143-Labs/Dino-Dash       1435107099 ref=refs/heads/master,refs/heads/dev event_name=push
gh Moss-And-Wool 2143-Labs/Moss-And-Wool   1433622061 ref=refs/heads/master,refs/heads/dev event_name=push
gh aross.studio  Amandistry/aross.studio   1306023633 ref=refs/heads/main event_name=push,schedule
gh 1stanniversary Sooperu/1stanniversary   1331472506 ref=refs/heads/main event_name=push,schedule
fj rots4-promote 2143-Labs/rots4           38         ref=refs/heads/main event_name=workflow_dispatch actor=John2143
fj rots4-release 2143-Labs/rots4           38         'ref=refs/tags/v*' event_name=push
fj dotfiles      John2143/dotfiles         3          ref=refs/heads/master event_name=push
fj how.poe.sale-fj 2143-Labs/how.poe.sale  138        ref=refs/heads/main event_name=push
fj balabusta-fj  2143-Labs/balabusta       139        ref=refs/heads/main event_name=push,schedule
fj listen-brick-fj John2143/listen-brick     140        ref=refs/heads/main event_name=push
fj steam-lobby-fj 2143-Labs/steam-lobby      142        ref=refs/heads/production event_name=push
fj john2143.com-fj John2143/john2143.com      145        ref=refs/heads/production event_name=push
fj sunspot       2143-Labs/sunspot           42         ref=refs/heads/main event_name=push
pkg john2143.com-pkg John2143/john2143.com    145        ref=refs/heads/production event_name=push
pkg 2143-k8s-pkg 2143-Labs/2143-k8s         146        ref=refs/heads/main event_name=push,schedule,workflow_dispatch
REPO=2143-Labs/2143-k8s fj site-fj 2143-Labs/site 147   ref=refs/heads/main event_name=push
pkg site-pkg     2143-Labs/site             147        ref=refs/heads/main event_name=push,workflow_dispatch
# game-builds builds two games that live on GitHub: it reads their private copies and bumps argo.
fj game-builds   2143-Labs/game-builds       148        ref=refs/heads/main event_name=workflow_dispatch
SCOPE=read:repository REPO=2143-Labs/Dino-Dash fj game-builds-dino 2143-Labs/game-builds 148 ref=refs/heads/main event_name=workflow_dispatch
SCOPE=read:repository REPO=2143-Labs/Moss-And-Wool fj game-builds-moss 2143-Labs/game-builds 148 ref=refs/heads/main event_name=workflow_dispatch
pkg slapp-pkg    2143-Labs/Slapp            133        ref=refs/heads/master event_name=push,workflow_dispatch

extra=$(sql "select ai.name from authorized_integration ai join \"user\" u on u.id=ai.user_id where u.lower_name='$BOT' and ai.name not in ($names)")
[ -z "$extra" ] || { echo "not in this table: $extra" >&2; rc=1; }
exit $rc
