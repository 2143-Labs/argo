# Replace argo deploy keys with Forgejo Authorized Integrations

## Context

`2143-Labs/argo` moved from GitHub to Forgejo (`git.2143.me`, v17.0.4) on 2026-12-21, and Argo CD reads it there. CI in nine GitHub repos still pushes image bumps to the GitHub mirror with deploy keys: the job goes green, nothing deploys, and the next mirror sync overwrites the commit (this happened to john2143.com image 250). John wants no deploy keys where a short-lived, app-like identity fits.

End state: every CI job that pushes to argo sends its own OIDC token to Forgejo over HTTPS. Forgejo checks it against an **Authorized Integration** owned by a non-admin bot user, `argo-ci`, which can write to `argo` only. No deploy key can write to argo from CI, on either forge. The rule is written into argo's docs.

John's decisions: move all argo pushers, john2143.com first; the bot gets a normal Pocket ID login so its integrations can be edited in the web page; the executing agent merges the PRs once john2143.com has deployed. GitHub `production` approvals stay with John.

Facts the steps rely on (checked 2026-12-22):
- An integration acts as its owner, limited by its scopes and repos. The owner must not be an argo admin: `POST /repos/{o}/{r}/keys` needs only repo admin, so an admin-owned integration could mint a permanent deploy key.
- There is no API for integrations. The CLI can create but not list, edit or delete. The web page (Settings → Authorized Integrations) shows only the signed-in user's own.
- The audience (`u:<user id>:<uuid>`) is generated at creation and is not secret. Commit it in the workflow. A recreated integration gets a new one.
- CLI defaults are scope `all` and repo `all`. Always pass both flags.
- Git over HTTPS accepts `Authorization: Bearer <jwt>`. SSH does not work with integrations. argo is public, so cloning needs no auth.
- Pocket ID "federated client credentials" authenticate an OIDC *client*, not a user, so they cannot open Forgejo's settings page. A plain Pocket ID user is used instead.
- `Amandistry/aross.studio` and `Sooperu/1stanniversary` are outside the John2143 and 2143-Labs owners: never open a PR or push there, even though John's GitHub login can write to the second.
- balabusta, aross.studio and 1stanniversary also rebuild and deploy every Sunday (cron 00:00 UTC, in practice 04:00–13:00). Next: 2026-12-27.
- Claim rules compare exactly, including case: GitHub's name is `Sooperu/1stanniversary`, capital S.
- The bump commits are authored by `github-actions[bot]` or `forgejo-actions[bot]`, so `git log` never shows `argo-ci`. The pusher is in Forgejo's activity feed. A deploy-key push shows there as `2143-Labs`, an integration push as `argo-ci`.
- Forgejo 17.0.4 is the latest release. Its Actions tokens carry `repository`, `repository_id`, `ref` and `event_name` (`services/actions/auth.go`).
- `git.2143.me` skips the WAF but still applies CrowdSec IP bans, including the community blocklist. GitHub runners use shared addresses, so one can occasionally get a 403.

Working rules: use worktrees under `~/repos/worktrees/<repo>-argo-ci`, based on a freshly fetched default branch. Existing ones to reuse: `~/repos/worktrees/argo-john2143-com-ci-role` (argo PR #12) and `~/repos/worktrees/john2143.com-argo-bump-openbao` (john2143.com PR #52). GitHub uses `gh`, Forgejo uses `fj`. `closet.local`'s login shell is fish, so run remote bash as `ssh closet.local bash -s`.

## Approach

### 1. Create the bot login
The agent does this with John's Pocket ID admin API key, written here as the placeholder `<Pocket ID admin API key>`. Pass the placeholder to `bash` exactly as written: the harness replaces it with the real key when the command runs. Never print the key, and never put the placeholder in a file-writing tool call, which would save the real key. If the first call below returns 401, the placeholder no longer resolves: ask John for the key, or he follows **By hand** below.

1. Create the user, in group `forgejo` only. **Never** add it to `forgejo-admins`, which maps to Forgejo site admin. The group must be in the create call: without one, Pocket ID adds its default sign-up groups (`open_web_signup`, `juush_user`, `vikunja`).
```bash
POCKET_ID_API_KEY='<Pocket ID admin API key>'
api() { printf 'header = "X-API-Key: %s"\n' "$POCKET_ID_API_KEY" | curl -fsS -K - -H 'Content-Type: application/json' "$@"; }
AU=https://au.2143.me/api
gid=$(api "$AU/user-groups?search=forgejo" | jq -er '.data[]|select(.name=="forgejo").id')
uid=$(api "$AU/users?search=argo-ci" | jq -r '.data[]|select(.username=="argo-ci").id')
[ -n "$uid" ] || uid=$(jq -n --arg g "$gid" '{username:"argo-ci",email:"argo-ci@2143.me",emailVerified:true,firstName:"argo",lastName:"CI",displayName:"argo CI",isAdmin:false,userGroupIds:[$g]}' | api -X POST "$AU/users" -d @- | jq -er .id)
api "$AU/users/$uid" | jq -c '[.username,.isAdmin,[.userGroups[].name]]'
```
Expect `["argo-ci",false,["forgejo"]]`.
2. First sign-in, which makes Forgejo create the account. Get a single-use code with `api -X POST "$AU/users/$uid/one-time-access-token" -d '{"ttl":"15m"}' | jq -er .token`, without printing it. In a **new, clean** browser profile (never John's own tabs or the relay), open `https://au.2143.me/lc/<code>` and sign in, skip the passkey offer, then open `https://git.2143.me/user/oauth2/pocketid` and accept if asked. The page must show `argo-ci` as signed in. Close the browser. No passkey is added: a new code is made each time the page is needed, so the bot has no standing credential.
3. Give it write access to argo's code and nothing else, through an org team (`fj` is logged in as `John2143`; team names must be alphanumeric):
```bash
fj org team create -H git.2143.me --write-permissions code -d "CI pushes to argo" 2143-Labs argoci
fj org team repo add -H git.2143.me 2143-Labs argoci argo
fj org team member add -H git.2143.me 2143-Labs argoci argo-ci
```

**By hand:** Pocket ID → Administration → Users → Add user with the same values, then **Login code** on its page. Use the code in a private window, then sign in to `https://git.2143.me` with Pocket ID. In Forgejo: `2143-Labs` → Teams → New team `argoci`, specific repositories, Code = Write and everything else No access; add repo `argo` and member `argo-ci`.

Done when this prints exactly `argo-ci|f|t|argoci:1=2:false:2143-Labs/argo|0` (not admin, active, one team with only code = write on argo only, no direct collaborations):
```bash
ssh closet.local bash -s <<'E'
pg=$(kubectl -n default get pods -l cnpg.io/cluster=forgejo-db,cnpg.io/instanceRole=primary -o jsonpath='{.items[0].metadata.name}')
kubectl -n default exec "$pg" -c postgres -- psql -U postgres -d forgejo -At -c "select u.lower_name,u.is_admin,u.is_active,(select string_agg(t.lower_name||':'||coalesce((select string_agg(x.type||'='||x.access_mode, ',' order by x.type) from team_unit x where x.team_id=t.id and x.access_mode>0),'-')||':'||t.includes_all_repositories||':'||coalesce((select string_agg(r.owner_name||'/'||r.name, ',') from team_repo tr join repository r on r.id=tr.repo_id where tr.team_id=t.id),'-'), ';') from team_user tu join team t on t.id=tu.team_id where tu.uid=u.id),(select count(*) from collaboration c where c.user_id=u.id) from \"user\" u where u.lower_name='argo-ci'"
E
```

### 2. Protect argo `main` from force pushes
argo has no branch protection today, so any writer could rewrite or delete `main`. Direct pushes must keep working, for CI and for John:
```bash
mcp-forgejo create_branch_protection --owner 2143-Labs --repo argo --branch-name main --enable-push --required-approvals 0 --no-enable-status-check
```
By hand: argo → Settings → Branches → add a rule for `main`, push **enabled**, no whitelist, no approvals, no status checks.

Done when `mcp-forgejo get_branch_protection --owner 2143-Labs --repo argo --rule main` shows push enabled with no push whitelist, and the next ordinary push or merge to `main` succeeds. This also blocks John's own force pushes to `main`; removing the rule allows them again. Undo: delete the rule on the same page.

### 3. argo PR #12: integration script and the written standard
On branch `ci/john2143-com-argo-role`, merge `origin/main`, then restore `scripts/bao-forgejo-ci.sh` and `docs/forgejo.md` from `origin/main` (this drops the john2143-com Bao role the PR added). Then:

**a.** Add `scripts/forgejo-ci-integrations.sh` (mode 755). No existing script covers this; `scripts/bao-forgejo-ci.sh` is the model for its header style.

```bash
#!/usr/bin/env bash
# Authorized Integrations that let CI push to 2143-Labs/argo without a deploy key. This table is
# their source of truth.
#
#   ssh closet.local bash -s < scripts/forgejo-ci-integrations.sh
#
# Each row belongs to the Forgejo user argo-ci (not an admin; write on argo only) and gets scope
# write:repository on 2143-Labs/argo. The run creates missing rows, prints every audience (not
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
canon() { # claim=value... in lookup's order; a comma makes it an "in" rule
  local a c v
  for a in "$@"; do
    c=${a%%=*} v=${a#*=}
    if [[ $v == *,* ]]; then echo "$c:in=$(tr , '\n' <<<"$v" | LC_ALL=C sort | paste -sd,)"; else echo "$c:eq=$v"; fi
  done | LC_ALL=C sort | paste -sd' '
}
integration() { # name issuer claim=value...
  local name=$1 issuer=$2 a flags=() row want
  shift 2
  names+="${names:+,}'$name'"
  want="$issuer $SCOPE false $REPO $(canon "$@")"
  row=$(lookup "$name")
  if [ -z "$row" ]; then
    for a in "$@"; do if [[ ${a#*=} == *,* ]]; then flags+=(--claim-in "$a"); else flags+=(--claim-eq "$a"); fi; done
    kubectl -n default exec deploy/forgejo -c forgejo -- forgejo --config /run/forgejo/app.ini \
      admin user create-authorized-integration --username "$BOT" --name "$name" --issuer "$issuer" \
      --description "argo scripts/forgejo-ci-integrations.sh" --scope "$SCOPE" --repo "$REPO" "${flags[@]}" </dev/null >/dev/null
    row=$(lookup "$name")
  fi
  echo "$name ${row%%|*}"
  [ "${row#*|}" = "$want" ] || { printf 'DRIFT %s\n  want %s\n  live %s\n' "$name" "$want" "${row#*|}" >&2; rc=1; }
}
gh() { local n=$1 repo=$2 id=$3; shift 3; integration "$n" "$GITHUB" "repository=$repo" "repository_id=$id" runner_environment=github-hosted "$@"; }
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
fj rots4         2143-Labs/rots4           38         ref=refs/heads/main event_name=push
fj dotfiles      John2143/dotfiles         3          ref=refs/heads/master event_name=push

extra=$(sql "select ai.name from authorized_integration ai join \"user\" u on u.id=ai.user_id where u.lower_name='$BOT' and ai.name not in ($names)")
[ -z "$extra" ] || { echo "not in this table: $extra" >&2; rc=1; }
exit $rc
```
john2143.com does not bind `environment`, because `[direct-prod]` commits deploy without it.

**b.** In `docs/forgejo.md`:
- Add a bullet **Machine access**, directly before **CI credentials**, stating the order of preference: (1) the job's own short-lived identity: an Authorized Integration when the target is Forgejo, a GitHub App when the target is GitHub; (2) OpenBao through the job's OIDC token, for real secrets such as registry or S3 credentials; (3) a deploy key only when neither can work, with the reason recorded in the **Deploy keys** bullet. Integrations are owned by a non-admin bot, never by a person or an admin, and always bind repository, repository id, ref and event. Name the script, and say how to sign in as `argo-ci` and that it must never join `forgejo-admins`.
- After it, add a bullet **Deploying by hand** for when CI, Forgejo's token check or Pocket ID is broken: edit the image tag in argo, commit, and `git push` to `main` over SSH with a personal key; Argo CD does the rest. State that integrations do not need Pocket ID to be up, only signing in to edit them does.
- Replace the **Deploy keys** bullet with the keys that remain and why: `dotfiles-fleet-rots4` (read; the flake input is `git+ssh`), and on GitHub `forgejo-mirror` (Forgejo's push mirror stores an SSH key or password). `rots4-ci-argo` and `dotfiles-ci-argo` stay listed as "being removed" until step 7.

**c.** In `docs/deploying-a-private-repo-game.md`, replace the deploy-key bullet for pushing to argo (the `ssh-keygen` / `curl …/keys` / `bao kv put` recipe and the role paragraph after it) with: add a row to the script, run it, commit the audience, and push over HTTPS as rots4's `scripts/ci-argo-bump.sh` does. Change "with a write deploy key" in the Prod bullet to "through an Authorized Integration".

**d.** Commit a copy of this plan as `docs/2026-12-22-ci-authorized-integrations.md`, so it can be finished or undone by hand without this session. Make the copy with this command, not a file-writing tool, so that neither the key nor its placeholder reaches git; the `grep` must print `0`:
```bash
sed -E 's/[$][$]AU2143ME_[A-Z0-9]+:M[$][$]/<Pocket ID admin API key>/g' local://argo-ci-authorized-integrations-plan.md > docs/2026-12-22-ci-authorized-integrations.md
grep -c 'AU2143ME_[A-Z0-9]' docs/2026-12-22-ci-authorized-integrations.md
```
argo's docs treat files with dated names as records, so the copy needs no index entry.

Retitle the PR `feat(forgejo): let CI push to argo through Authorized Integrations` and rewrite its body to match. Run `shellcheck` and argo's `scripts/validate-doc-links.sh`. Then run the script **from the branch**:
```bash
ssh closet.local bash -s < scripts/forgejo-ci-integrations.sh
```
Expect eleven `name u:<id>:<uuid>` lines and exit 0. Run it again: same audiences, exit 0. These are the `<AUD:name>` values below. Merge the PR.

### 4. Proof: john2143.com PR #52
On branch `ci/argo-bump-openbao`, merge `origin/master`, delete `scripts/ci-argo-bump.sh`, `scripts/ci-openbao-read.sh` and `scripts/forgejo-known_hosts`, and restore `.github/workflows/build.yaml` from `origin/master`. In job `update-argo`, add a job-level `permissions` block and replace the `actions/checkout` step with the **standard step**:

```yaml
    permissions:
      id-token: write # Forgejo accepts this job's OIDC token instead of a deploy key
```
```yaml
    - name: Check out argo from Forgejo
      env:
        # Authorized Integration "john2143.com" (argo scripts/forgejo-ci-integrations.sh). Not a secret.
        AUDIENCE: "<AUD:john2143.com>"
      run: |
        set -euo pipefail
        git clone -q https://git.2143.me/2143-Labs/argo.git .
        jwt=$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=$AUDIENCE" | jq -er .value)
        echo "::add-mask::$jwt"
        git config http.https://git.2143.me/.extraheader "Authorization: Bearer $jwt"
```
It clones into the empty workspace on `main`, so the later `sed`, commit and `git push` lines stay as they are. The token in `.git/config` is acceptable only because these runners are single-use GitHub-hosted machines.

**Check that pull requests are refused.** Before merging, add a temporary job `oidc-negative` to the PR: `if: github.event_name == 'pull_request'`, `runs-on: ubuntu-latest`, `permissions: { id-token: write }`. It gets a token for the same audience, requests `https://git.2143.me/2143-Labs/argo.git/info/refs?service=git-receive-pack` with that bearer token, and passes only if the status is `401`. A `403` is CrowdSec banning that runner's address, not a refusal by the rules: re-run the job. When it is green, remove the job in a new commit.

Update the PR title (`ci: push argo image bumps to Forgejo with the job's OIDC token`) and body, then merge with `gh pr merge 52 -R John2143/john2143.com --merge` (squash is disabled there). **HUMAN:** John approves `production` for `update-prod`, then for `update-argo`.

Done when Forgejo argo `main` has `bump john2143.com images to <run number>`, the activity feed (see Verification) shows `argo-ci` as its pusher, and both the home web pod and the current worker version run that tag. **Do not start step 5 before this.**

### 5. The other GitHub repos
One PR per row, branch `ci/argo-oidc`, in this order. In each: add `id-token: write` to the pushing job's permissions, use the standard step with that repo's audience and integration name, and delete any `git remote set-url origin git@github.com:2143-Labs/argo.git` line. Leave the rest of the job alone.

| Repo | File, job | Specifics |
|---|---|---|
| 2143-Labs/balabusta | `build.yaml`, `update-argo` | Before Sunday 2026-12-27 00:00 UTC |
| 2143-Labs/how.poe.sale | `build.yml`, `deploy` | Add job-level `permissions: { id-token: write }`. The primary checkout has two dirty files that are not ours: work only in the worktree. |
| John2143/listen-brick | `build.yaml`, `update-argo` | Checkout is `~/repos/listen-brick-2143`. Its bump step has no `git remote` line. |
| 2143-Labs/Moss-And-Wool | `deploy.yml`, `bump` | Replace `contents: read` with `id-token: write`. Two PRs: one to `dev`, and the same change to `master` on branch `ci/argo-oidc-master`; the branches have diverged and each runs its own copy. |
| 2143-Labs/Dino-Dash | `deploy.yml`, `bump` | Same as Moss-And-Wool, two PRs. |
| 2143-Labs/steam-lobby | `build.yaml`, `promote-reference` | Replace `contents: read` with `id-token: write`. Delete the `DEPLOY_KEY` env line and the `test -n "$DEPLOY_KEY"` line in that job only. Leave `promote-timestone` alone: its target repo is archived. |

Merge each when its PR checks pass, and confirm its bump lands (see Verification) before the next. Every merge except steam-lobby's rebuilds and deploys that branch's current code. Do **not** dispatch a steam-lobby promotion to test it; note on the card that the next real promotion is its first test.

**aross.studio and 1stanniversary:** no PR. Create one card per repo in project 11 holding the exact replacement for job `update-argo` in `.github/workflows/build.yaml` (standard step, `id-token: write`, the `git remote set-url` line removed, audience filled in), for John to pass to the repo's owner. Each card also carries the stopgap until the owner applies it: after a Sunday build, set the new run number in argo by hand, in `workloads/friends/aross/deployment.yaml` (`ghcr.io/amandistry/aross.studio:<n>`) or `workloads/friends/anni/deployment.yaml` (`ghcr.io/sooperu/1stanniversary:<n>`). Without it the site keeps running its current image; nothing goes down.

### 6. rots4 and dotfiles (Forgejo Actions, shared self-hosted runners)
These runners persist, so keep the token in the environment, not in a file. Both jobs already set `enable-openid-connect: true`.

**rots4**, `scripts/ci-argo-bump.sh`: in the non-dry-run branch, replace the Bao read, key file, `GIT_SSH_COMMAND` and SSH clone with:
```bash
  argo=$dir/argo
  # Full clone (argo is 3.6 MB): a shallow clone can fail the retry rebase below with "no merge base".
  git clone -q https://git.2143.me/2143-Labs/argo.git "$argo"
  # Audience of the Authorized Integration "rots4" (argo scripts/forgejo-ci-integrations.sh). Not a secret.
  jwt=$(curl -fsS -H "Authorization: bearer $ACTIONS_ID_TOKEN_REQUEST_TOKEN" "$ACTIONS_ID_TOKEN_REQUEST_URL&audience=<AUD:rots4>" | jq -er .value)
  echo "::add-mask::$jwt"
  export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://git.2143.me/.extraheader GIT_CONFIG_VALUE_0="Authorization: Bearer $jwt"
```
Rewrite the header comment to match. In `build_nix.yml` job `deploy`, drop `nixpkgs#openssh` from the tool list and "it has no ssh" from its comment. Remove `rots4-ci-argo` from the comment in `scripts/ci-openbao-read.sh`, fix the credentials line in `CLAUDE.md`, and delete `scripts/forgejo-known_hosts`, which nothing else in rots4 uses.

**dotfiles**, `.github/workflows/build-frigate-genai.yml` job `update-argo`: the clone step becomes `git clone -q https://git.2143.me/2143-Labs/argo.git "$GITHUB_WORKSPACE/argo"`, renamed `Clone 2143-Labs/argo`. In `Commit and push to argo repo`, after `git commit` and before the push loop, add the same `jwt=`, `add-mask` and `export GIT_CONFIG_*` lines with `<AUD:dotfiles>`. Getting the token there keeps it fresh after the slow smoke test. Drop `$RUNNER_TEMP/argo-key` from the cleanup step and `dotfiles-ci-argo` from the comments here and in `scripts/ci-openbao-read.sh`. Keep `scripts/forgejo-known_hosts`: the fleet workflows use it.

One Forgejo PR each. Merge rots4 first and confirm, then dotfiles. The rots4 merge deploys rots prod, as every green `main` build does.

### 7. Remove the old keys
Only after steps 4 and 5 have landed their bumps (steam-lobby excepted) and rots4 and dotfiles have each landed **two** as `argo-ci`. Parts 1 and 4 cannot be undone, only replaced with new keys.
1. **GitHub argo deploy keys:** delete every write key except `forgejo-mirror`, with `gh repo deploy-key delete <id> -R 2143-Labs/argo`: 155056768 john2143-com-gh-actions, 156701513 dotfiles-frigate-genai-ci, 158939531 aross.studio, 159688604 steam-lobby-ci, 159978076 1stanniversary-gha, 163082527 listen-brick, 164850556 balabusta-gha, 168423529 how-poe-sale-ci, 168424887 moss-and-wool-gha, 168493289 dino-dash-gha, 169047322 rots4-ci-argo. Anything still using one then fails visibly instead of losing its deploy. Until their owners apply the patch, that includes aross.studio and 1stanniversary (the live key behind `1stanniversary-gha`): their images still build, but `update-argo` goes red. Say so on both cards.
2. **GitHub secret `DEPLOY_KEY_ARGO`:** `gh secret delete DEPLOY_KEY_ARGO -R <repo>` in John2143/john2143.com, John2143/listen-brick and 2143-Labs/{balabusta,how.poe.sale,steam-lobby,Dino-Dash,Moss-And-Wool}.
3. **argo PR** `chore(openbao): drop the argo deploy-key roles`: remove from `scripts/bao-forgejo-ci.sh` the `dotfiles-ci-argo` policy and role, the `rots4-ci-argo` role and their header lines, and remove both keys from the **Deploy keys** bullet. Merge.
4. **HUMAN:** in Forgejo, argo → Settings → Deploy keys, delete `rots4-ci-argo`, `dotfiles-ci-argo` and `john2143-com-ci-argo`. Then run (fish):
```fish
bao login -method=oidc
for n in rots4-ci-argo dotfiles-ci-argo john2143-com-ci-argo
    bao delete auth/jwt-forgejo/role/$n
    bao delete auth/jwt-github/role/$n
    bao policy delete $n
    bao kv metadata delete -mount=consumers john2143-com/default/$n
end
```

### 8. Cards
- #3562: replace the description with this approach and the current state. Set `start_date` when work starts. Close it after step 7.
- New card, project 11: "Replace the remaining deploy keys". List `dotfiles-fleet-rots4` (needs the flake input on HTTPS, or a git URL rewrite in CI), the five `forgejo-mirror` keys (a GitHub App, which could also fix #3542), and the `2143-k8s` keys.
- New card, project 11, due 2026-12-30: "Replace the Pocket ID API key `cloud-tenants` before it expires 2026-12-31 05:00 UTC". The `cloud-tenants` CronJob uses it on every run and fails without it. Pocket ID can only renew a key after it expires, and that also changes its value, so create a new one and follow the rotation steps in argo `workloads/secrets/cloud-tenants-reconciler.yaml`.
- New card, project 11, unless one exists: "Upgrade Pocket ID from v2.19.3 to v3". v3.3.0 is current; the upgrade guide is https://pocket-id.org/docs/setup/upgrade-to-v3. This plan does not need it.

## Critical files & anchors
- `argo/scripts/bao-forgejo-ci.sh`: header style to copy; loses two roles in step 7.
- `argo/docs/forgejo.md`, "Platform: canonical forge, CI and mirrors": where the standard goes.
- `john2143.com/.github/workflows/build.yaml`, job `update-argo`: the first use and the template for step 5.
- `rots4/scripts/ci-argo-bump.sh`, the `else` branch after `--dry-run`: the only part that changes.
- `dotfiles/.github/workflows/build-frigate-genai.yml`, job `update-argo`: clone and push are separate steps with a long smoke test between them.

## Verification
- **Limits (steps 1–3):** step 1's query shows `argo-ci` is not an admin and can write only code, only on argo. The script's second run exits 0 with no `DRIFT`, which proves the live scope is `write:repository` on `2143-Labs/argo` only.
- **Refused (step 4):** `oidc-negative` gets `401` with a real GitHub token from a pull request. The same audience works after the merge, so the refusal comes from the rules.
- **Accepted (steps 4–6), after each merge:** the job log shows the push, then
  ```bash
  git -C ~/repos/argo fetch -q origin && git -C ~/repos/argo log origin/main -5 --format='%h %cI %s'
  curl -s 'https://git.2143.me/api/v1/repos/2143-Labs/argo/activities/feeds?limit=10' | jq -r '.[]|select(.ref_name=="refs/heads/main")|[.created,.op_type,.act_user.login]|@tsv'
  ```
  shows that repo's bump commit, and a `commit_repo` entry by `argo-ci` at the same time. An entry by `2143-Labs` means a deploy key was used. Confirm the running image with `kubectl … get pods -o wide`, not only the job colour: the original fault was a green job.
- **Dry run (step 6):** `GITHUB_SHA=$(git rev-parse HEAD) scripts/ci-argo-bump.sh --dry-run <argo checkout>` in rots4 still prints only the tag lines.
- **Clean end (step 7):** `gh api repos/2143-Labs/argo/keys --jq '.[].title'` prints only `argo read` and `forgejo-mirror`. This `deploy_key` query on the Forgejo database returns no rows (run it as in step 1):
  ```sql
  select k.name from deploy_key k join repository r on r.id=k.repo_id where r.name='argo';
  ```

## Rollback
No step takes a running site down: if a bump fails to land, the current image keeps running.

| After step | To undo |
|---|---|
| 1–2 | `fj org team delete -H git.2143.me 2143-Labs argoci`; delete the branch rule in argo's settings; disable `argo-ci` in Pocket ID |
| 3 | Revert the PR; delete the integrations as `argo-ci`. Nothing uses them yet |
| 4–5 | Revert that repo's PR. This restores a job that pushes to the GitHub mirror and deploys nothing, so deploy by hand meanwhile |
| 6 | Revert that repo's PR. The Bao keys and Forgejo deploy keys still work until step 7 |
| 7 | Make a new key: `ssh-keygen`, add it under argo → Settings → Deploy keys, store it in Bao, then revert the step 6 and step 7 PRs |

- **A bad image was deployed:** `git revert` the bump commit in argo and push. This works the same as today.
- **Stop all CI writes at once:** remove `argo` from the team, with `fj org team repo rm -H git.2143.me 2143-Labs argoci argo` or in the web page. It covers every repo.

## Assumptions & contingencies
- **One shared bot** for all repos. Each repo still has its own rules; pushes all show as `argo-ci`, and the commit message names the repo.
- **Step 4's push fails after the merge:** nothing deploys and production stays as it was. Compare the token's claims with the rules by adding a step that prints only the decoded payload's claim names and values, never the token. If `repository_id` or `runner_environment` is missing or differs, correct the script's table, edit the integration as `argo-ci`, and re-run the job. If pushes over HTTPS cannot work at all, stop and report: the Bao key and role for john2143.com still exist until step 7, and commit `b99b02a` on PR #52 has the working deploy-key version.
- **A clone or push gets 403 on a GitHub runner:** CrowdSec has banned that runner's address. Re-run the job to get another one. If it happens more than once a month, card it; do not exempt GitHub's address ranges, which anyone can rent.
- **A push is rejected as non-fast-forward:** another bump landed in the seconds between. Most of these jobs push once without a retry, as they do today. Re-run the job: it clones again.
- **Git reports a duplicate `Authorization` header** in rots4 or dotfiles: `actions/checkout` has set its own for `git.2143.me`. Set `persist-credentials: false` on that job's checkout.
- **balabusta misses Sunday's run:** its weekly rebuild is not deployed and the site keeps running the current image. Re-run the workflow after its merge.
- **An integration must be edited:** sign in as `argo-ci` with a new one-time code (step 1, part 2), make the change under Settings → Authorized Integrations, then the script's table is updated to match so the drift check passes.
