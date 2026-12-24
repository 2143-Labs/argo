#!/usr/bin/env bash
# Moves GitHub repositories to Forgejo with their issues, PRs and releases.
#   forgejo-import.sh import [--as <new-name>] <owner/repo>...   copy and verify; changes nothing on GitHub
#   forgejo-import.sh cutover [--keep-actions] <owner/repo>...   Forgejo becomes primary, GitHub the mirror
#   forgejo-import.sh pull <owner/repo>...                       GitHub stays primary, Forgejo copies it hourly
# Uses a temporary Forgejo token, deleted on exit, and `gh auth token` to read GitHub.
set -euo pipefail
cmd=${1:-}; shift || true
case $cmd in import|cutover|pull) ;; *) sed -n '2,7p' "$0" >&2; exit 2 ;; esac
as="" keep=0
while [[ ${1:-} == --* ]]; do
  case $1 in --as) as=$2; shift 2 ;; --keep-actions) keep=1; shift ;; *) echo "unknown option $1" >&2; exit 2 ;; esac
done
[ -z "$as" ] || [ $# -eq 1 ] || { echo "--as takes one repository" >&2; exit 2; }
tmp=$(mktemp -d) tname=import-$(date +%s) port=18300
cleanup() {
  ssh -S "$tmp/s" -O exit closet.local 2>/dev/null || true
  # shellcheck disable=SC2087  # $tname must expand here; the rest is escaped
  ssh closet.local bash -s <<E || echo "delete Forgejo token $tname by hand" >&2
pg=\$(kubectl -n default get pods -l cnpg.io/cluster=forgejo-db,cnpg.io/instanceRole=primary -o jsonpath='{.items[0].metadata.name}')
kubectl -n default exec "\$pg" -c postgres -- psql -U postgres -d forgejo -Atqc "delete from access_token where name='$tname'"
E
  rm -rf "$tmp"
}
trap cleanup EXIT
svc=$(ssh closet.local "kubectl -n default get svc forgejo -o jsonpath='{.spec.clusterIP}'")
ssh -f -N -M -S "$tmp/s" -o ExitOnForwardFailure=yes -L "$port:$svc:80" closet.local
FJT=$(ssh closet.local "kubectl -n default exec deploy/forgejo -c forgejo -- forgejo --config /run/forgejo/app.ini admin user generate-access-token --username john2143 --token-name $tname --scopes write:repository,write:organization,write:issue --raw")
GHT=$(gh auth token)
export FJT GHT
FJ=http://127.0.0.1:$port
fj() { curl -sS --max-time 3600 -H @<(printf 'Authorization: token %s' "$FJT") -H 'Content-Type: application/json' "$@"; }
set_fj() { fj -f -o /dev/null "$@"; } # a change that must succeed
# An empty repo answers 404 for PRs, so no header means 0; a real loss still differs from GitHub's count.
total() { fj -o /dev/null -D - "$FJ/api/v1/repos/$1" | tr -d '\r' | awk 'tolower($1)=="x-total-count:"{n=$2} END{print n+0}'; }
gh_refs() { git ls-remote --refs --heads --tags "git@github.com:$1.git" | sort; }
fj_refs() { git -c http.extraHeader="Authorization: Basic $(printf 'git:%s' "$FJT" | base64 -w0)" ls-remote --refs --heads --tags "$FJ/$1.git" | sort; }
# Writes the refs GitHub has and Forgejo lacks to $tmp/missing. A listing that fails stops the repo.
compare() { # github-repo forgejo-repo
  gh_refs "$1" >"$tmp/g"; fj_refs "$2" >"$tmp/f"
  comm -23 "$tmp/g" "$tmp/f" >"$tmp/missing"
}
rc=0

import() { # owner/repo
  local r=$1 dst=${1%%/*}/${as:-${1#*/}} meta code want got
  meta=$(gh api "repos/$r")
  [ "$(jq -r .full_name <<<"$meta")" = "$r" ] || { echo "$r: GitHub calls it $(jq -r .full_name <<<"$meta")" >&2; return 1; }
  [ "$(jq .fork <<<"$meta")" = false ] || { echo "$r: fork, not moved" >&2; return 1; }
  code=$(fj -o /dev/null -w '%{http_code}' "$FJ/api/v1/repos/$dst")
  if [ "$code" = 404 ]; then
    code=$(jq -n --arg r "$r" --arg o "${dst%%/*}" --arg n "${dst#*/}" --argjson m "$meta" '{service:"github",clone_addr:"https://github.com/\($r)",auth_token:env.GHT,repo_owner:$o,repo_name:$n,private:$m.private,description:($m.description//""),mirror:false,lfs:false,wiki:$m.has_wiki,issues:true,pull_requests:true,labels:true,milestones:true,releases:true}' |
      fj -o "$tmp/out" -w '%{http_code}' -X POST --data @- "$FJ/api/v1/repos/migrate")
    [ "$code" = 201 ] || { echo "$dst: import failed, HTTP $code: $(jq -r '.message//empty' "$tmp/out")" >&2; return 1; }
    set_fj -X PATCH -d '{"has_actions":false}' "$FJ/api/v1/repos/$dst"
  else echo "$dst: already on Forgejo, verifying only"; fi
  [ "$(fj "$FJ/api/v1/repos/$dst" | jq .private)" = "$(jq .private <<<"$meta")" ] || { echo "$dst: VISIBILITY DIFFERS" >&2; return 1; }
  compare "$r" "$dst"
  want=$(gh api graphql -f o="${r%%/*}" -f n="${r#*/}" -f query='query($o:String!,$n:String!){repository(owner:$o,name:$n){issues{totalCount} pullRequests{totalCount} releases{totalCount}}}' --jq '.data.repository|"\(.issues.totalCount) \(.pullRequests.totalCount) \(.releases.totalCount)"')
  got="$(total "$dst/issues?type=issues&state=all&limit=1") $(total "$dst/pulls?state=all&limit=1") $(total "$dst/releases?limit=1")"
  [ "$want" = "$got" ] || { echo "$dst: COUNTS DIFFER issues/prs/releases github=$want forgejo=$got" >&2; return 1; }
  # An archive (--as) is compared by counts only: the live repo keeps changing GitHub's branches.
  [ -n "$as" ] || [ ! -s "$tmp/missing" ] || { echo "$dst: MISSING REFS" >&2; cat "$tmp/missing" >&2; return 1; }
  echo "$dst ok: $(wc -l <"$tmp/f") refs, issues/prs/releases $got"
}
cutover() { # owner/repo
  local r=$1 d u
  compare "$r" "$r"
  [ ! -s "$tmp/missing" ] || { echo "$r: GitHub moved since the import:" >&2; cat "$tmp/missing" >&2; return 1; }
  if [ "$(gh api "repos/$r" --jq .archived)" = true ]; then
    set_fj -X PATCH -d '{"archived":true}' "$FJ/api/v1/repos/$r"
  else
    [ "$keep" = 1 ] || gh api -X PUT "repos/$r/actions/permissions" -F enabled=false
    set_fj -X PUT "$FJ/api/v1/repos/$r/topics/github-mirror"
  fi
  for d in "$HOME"/repos/*/; do
    u=$(git -C "$d" remote get-url origin 2>/dev/null) || continue
    u=${u%.git}
    case $u in git@github.com:"$r"|https://github.com/"$r") git -C "$d" remote set-url origin "ssh://git@git.2143.me/$r.git"; echo "  repointed $d" ;; esac
  done
  echo "$r: Forgejo is primary"
}
pull() { # owner/repo
  local r=$1 code
  [ "$(gh api "repos/$r" --jq .private)" = false ] || { echo "$r: private; a pull mirror would store a GitHub token" >&2; return 1; }
  code=$(fj -o /dev/null -w '%{http_code}' "$FJ/api/v1/repos/$r")
  if [ "$code" = 404 ]; then
    jq -n --arg r "$r" '{service:"git",clone_addr:"https://github.com/\($r).git",repo_owner:($r|split("/")[0]),repo_name:($r|split("/")[1]),private:false,mirror:true,mirror_interval:"1h0m0s"}' |
      set_fj -X POST --data @- "$FJ/api/v1/repos/migrate"
  fi
  # Actions off: otherwise a workflow pushed on GitHub could run on our own runners.
  set_fj -X PATCH -d '{"has_actions":false}' "$FJ/api/v1/repos/$r"
  [ "$(fj -f "$FJ/api/v1/repos/$r" | jq -r '"\(.mirror) \(.has_actions)"')" = "true false" ] || { echo "$r: not a pull mirror with Actions off" >&2; return 1; }
  compare "$r" "$r"
  [ ! -s "$tmp/missing" ] || { echo "$r: not in sync yet, rerun" >&2; return 1; }
  echo "$r ok: pull mirror, $(wc -l <"$tmp/f") refs"
}
# Not `"$cmd" "$r" || rc=1`: bash switches `set -e` off inside a function called that way.
for r in "$@"; do
  set +e; (set -e; "$cmd" "$r"); s=$?; set -e
  [ "$s" = 0 ] || { echo "FAILED $cmd $r" >&2; rc=1; }
done
exit $rc
