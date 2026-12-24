#!/usr/bin/env bash
# Mirrors Forgejo repositories to GitHub every five minutes. A repository is mirrored when it has
# the topic `github-mirror` on Forgejo and a repository of the same name exists on GitHub.
# To mirror a new repo: create the empty GitHub repo, then add the topic.
# Never deletes a ref on GitHub, never moves an existing tag, and pushes the default branch without
# force. Another branch is force-pushed only if Forgejo knows the commit GitHub has (a rebase made
# on Forgejo). Commits that exist only on GitHub are reported as an error, never overwritten.
set -uo pipefail
export HOME=/work GIT_TERMINAL_PROMPT=0
FJ=${FJ:-http://forgejo.default.svc.cluster.local} GH_GIT=${GH_GIT:-https://github.com} DRY_RUN=${DRY_RUN:-0}
minute=$(date +%-M)
fj_token=$(</secrets/forgejo/token) jwt=$(</work/jwt)
bad=()
fail() { echo "ERROR $*"; bad+=("$*"); }
basic() { printf 'Authorization: Basic %s' "$(printf '%s:%s' "$1" "$2" | base64 -w0)"; }
ghapi() { curl -fsS --retry 3 --max-time 60 -H "Authorization: Bearer $1" -H 'Accept: application/vnd.github+json' "https://api.github.com$2" "${@:3}"; }
fjapi() { curl -fsS --retry 3 --max-time 60 -H "Authorization: token $fj_token" "$FJ/api/v1$1"; }

declare -A GH=() TOK=()
while IFS=$'\t' read -r id owner; do
  t=$(ghapi "$jwt" "/app/installations/$id/access_tokens" -X POST | jq -er .token) || { fail "no token for $owner"; continue; }
  TOK[$owner]=$t
  for ((p = 1; ; p++)); do
    page=$(ghapi "$t" "/installation/repositories?per_page=100&page=$p") || { fail "cannot list $owner"; break; }
    while read -r name priv arch; do GH[$name]="$priv $arch"; done < <(jq -r '.repositories[]|"\(.full_name) \(.private) \(.archived)"' <<<"$page")
    [ "$(jq '.repositories|length' <<<"$page")" -eq 100 ] || break
  done
done < <(ghapi "$jwt" /app/installations | jq -r '.[]|[.id,.account.login]|@tsv')
[ "${#TOK[@]}" -gt 0 ] || fail "the GitHub App has no usable installation"

mirror() { # full_name private default_branch
  local repo=$1 priv=$2 def=$3 gpriv="" garch="" dir sha ref old sh dh specs=() leases=()
  local src=$FJ/$repo.git dst=$GH_GIT/$repo.git
  local -A have=()
  read -r gpriv garch <<<"${GH[$repo]:-}"
  [ -n "$gpriv" ] || { fail "$repo: no GitHub repository the App can see"; return; }
  [ "$garch" = false ] || { fail "$repo: archived on GitHub"; return; }
  [ "$priv" = false ] || [ "$gpriv" = true ] || { fail "$repo: private here, public on GitHub: refused"; return; }
  sh=$(basic git "$fj_token") dh=$(basic x-access-token "${TOK[${repo%%/*}]}")
  dir=$(mktemp -d /work/m.XXXXXX)
  if git -c http.extraHeader="$sh" ls-remote --refs --heads --tags "$src" >"$dir/src" &&
     git -c http.extraHeader="$dh" ls-remote --refs --heads --tags "$dst" >"$dir/dst"; then
    while read -r sha ref; do have[$ref]=$sha; done <"$dir/dst"
    while read -r sha ref; do
      old=${have[$ref]:-}
      [ "$sha" = "$old" ] && continue
      if [ -z "$old" ] || [[ $ref == "refs/heads/$def" ]]; then specs+=("$ref:$ref")
      elif [[ $ref == refs/tags/* ]]; then fail "$repo: $ref differs on GitHub, left alone"
      elif fjapi "/repos/$repo/git/commits/$old?stat=false&files=false" >/dev/null 2>&1; then
        specs+=("$ref:$ref") leases+=("--force-with-lease=$ref:$old")
      else fail "$repo: $ref has commits on GitHub that Forgejo never had, left alone"; fi
    done <"$dir/src"
    if [ "${#specs[@]}" -gt 0 ]; then
      echo "$repo: ${specs[*]}"
      if [ "$DRY_RUN" = 0 ]; then
        { git init -q --bare "$dir/r" &&
          git -C "$dir/r" -c http.extraHeader="$sh" fetch -q "$src" '+refs/heads/*:refs/heads/*' '+refs/tags/*:refs/tags/*' &&
          git -C "$dir/r" -c http.extraHeader="$dh" push -q "${leases[@]}" "$dst" "${specs[@]}"; } || fail "$repo: push failed (see above)"
      fi
    fi
  else fail "$repo: cannot list refs"; fi
  rm -rf "$dir"
}

repos=()
for ((p = 1; ; p++)); do
  page=$(fjapi "/repos/search?topic=true&q=github-mirror&limit=50&page=$p") || { fail "Forgejo search failed"; break; }
  mapfile -t batch < <(jq -r '.data[]|select(.empty|not)|"\(.full_name) \(.private) \(.default_branch) \(.mirror)"' <<<"$page")
  repos+=("${batch[@]}")
  [ "$(jq '.data|length' <<<"$page")" -eq 50 ] || break
done
[ "${#repos[@]}" -gt 0 ] || fail "no Forgejo repository has the topic github-mirror"
for r in "${repos[@]}"; do
  # Stop before activeDeadlineSeconds (540) kills the job without an alert.
  [ "$SECONDS" -lt 420 ] || { fail "out of time, not every repository was checked"; break; }
  read -r a b c d <<<"$r"
  [ "$d" = false ] || { fail "$a: a pull mirror of GitHub must not have the topic github-mirror"; continue; }
  mirror "$a" "$b" "$c"
done

echo "done: ${#repos[@]} repos, ${#bad[@]} errors"
[ "${#bad[@]}" -eq 0 ] && exit 0
# One alert an hour for a lasting failure.
[ "$minute" -lt 5 ] && [ -s /secrets/ntfy/ntfy_url ] &&
  curl -sS -o /dev/null -H 'Title: github-mirror failed' -H 'Priority: high' -d "$(printf '%s\n' "${bad[@]:0:5}")" "$(</secrets/ntfy/ntfy_url)"
exit 1
