#!/usr/bin/env bash
# CI only. Commits an image change to argo main as the calling job's own Authorized Integration.
#   git clone -q https://git.2143.me/2143-Labs/argo.git "$dir"
#   AUDIENCE=<audience> "$dir/scripts/ci-bump.sh" "<commit message>" <edit>...
# Edits, each of which must match exactly one line:
#   image <file> <image name, a regex> <new image:tag>    a manifest's `image:` line
#   param <file> <helm parameter> <new value>             a `- { name: x, value: y }` line
# Other edits made in the clone beforehand are committed too. DRY_RUN=1 prints the diff and stops.
# REPO_DIR=<clone> commits to another repository instead (site uses it for 2143-k8s).
# AUDIENCE is not secret (scripts/forgejo-ci-integrations.sh prints it). The job needs
# `enable-openid-connect: true`.
set -euo pipefail
cd "${REPO_DIR:-$(dirname "$0")/..}"
msg=$1; shift
while [ $# -gt 0 ]; do
  [ $# -ge 4 ] || { echo "incomplete edit: $*" >&2; exit 2; }
  case $1 in
    image) p="^([[:space:]]*(- )?image:[[:space:]]*)[^[:space:]]*/$3:[^[:space:]]+" r="\\1$4" ;;
    param) p="^([[:space:]]*- \\{ name: ${3//./\\.}, value: )[^ ]+( \\})\$" r="\\1$4\\2" ;;
    *) echo "unknown edit $1" >&2; exit 2 ;;
  esac
  [ "$(grep -cE "$p" "$2")" = 1 ] || { echo "$2: expected exactly one line for $1 $3" >&2; exit 1; }
  sed -i -E "s|$p|$r|" "$2"
  shift 4
done
if git diff --quiet; then echo "already deployed"; exit 0; fi
[ "${DRY_RUN:-0}" = 0 ] || { git --no-pager diff; exit 0; }
# Exported, not `git -c`: the retry's rebase needs a committer too.
export GIT_AUTHOR_NAME='forgejo-actions[bot]' GIT_AUTHOR_EMAIL='forgejo-actions[bot]@noreply.git.2143.me'
export GIT_COMMITTER_NAME=$GIT_AUTHOR_NAME GIT_COMMITTER_EMAIL=$GIT_AUTHOR_EMAIL
git commit -qam "$msg"
jwt=$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=$AUDIENCE" | jq -er .value)
echo "::add-mask::$jwt"
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://git.2143.me/.extraheader GIT_CONFIG_VALUE_0="Authorization: Bearer $jwt"
for _ in 1 2 3; do
  git push -q origin HEAD:main && { echo "pushed: $msg"; exit 0; }
  git pull -q --rebase origin main
done
echo "could not push to main" >&2
exit 1
