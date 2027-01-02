# Make git.2143.me the primary host for John2143 and 2143-Labs

## Context

John wants his repos hosted on Forgejo (`git.2143.me`): PRs, CI, runners and deploys. Repos that already exist on GitHub keep receiving everything as a mirror; new repos are mirrored only if he opts in. No history may be lost, and deploys to argo use Authorized Integrations, never deploy keys.

John's decisions (2026-12-23): **tenant repos stay on GitHub as their main home and Forgejo mirrors them**, because the tenants are GitHub users; `2143-Labs/rots4` keeps its **private** GitHub mirror; nobody pays for GitHub now, so private mirrors stay and no GitHub repo is deleted; GitHub environment approvals become **branch-based CI/CD**; the mirror uses a **GitHub App**; **forks are not moved**.

End state: 91 more repos live on Forgejo with branches, tags, issues, PRs and releases, and one CronJob mirrors them to GitHub without ever deleting or overwriting GitHub-only work; 6 tenant repos are copied from GitHub to Forgejo every hour; the 5 repos moved earlier get their old GitHub PRs as searchable archives; every app of John's builds and deploys from Forgejo.

### Facts the steps rely on (checked 2026-12-23)
- 129 GitHub repos: 27 forks (stay), 5 already on Forgejo (`2143-Labs/{argo,cloud-argo,rots4,sunspot}`, `John2143/dotfiles`), 6 tenant repos (`2143-Labs/tenant-{template,john,sunspot,hamfie,timestone,ewan}`, all public) that **stay on GitHub**, and **91 to move**. All of it needs about 1.2 GB; `forgejo-data` has 19.4 GB free.
- The 5 moved repos were copied with a bare `git push`, so **939 PRs** exist only on GitHub. Those 97 repos hold 531 PRs, 65 issues and 381 releases.
- `POST /api/v1/repos/migrate` with `service: github` imports branches, tags, issues, PRs, reviews, labels, milestones, releases and wiki, keeping numbers. It only creates new repos and carries on if the client disconnects. Authors appear under their GitHub names.
- **Forgejo creates repos public by default** (`DEFAULT_PRIVATE = public`). 15 of the GitHub repos are private: always pass `private`.
- **Public on Forgejo and private on GitHub is a valid state** (John, 2027-01-02): a GitHub copy may be private only because licenses are not respected there. `2143-Labs/sunspot` and `2143-Labs/rots4` are like this on purpose. Do not make them private to match GitHub, and do not make their GitHub copies public.
- **Forgejo run numbers restart at 1.** Images tagged by run number are at 254 (john2143.com), 65 (steam-lobby), 37 (tor), 27 (big-oil), 20 (balabusta), 9 (site), 4 (listen-brick). Every such tag becomes `1000 + run number`.
- Forgejo reads workflows from the first of `.forgejo/workflows`, `.gitea/workflows`, `.github/workflows` that exists. It ignores `permissions:` and has no environments. OIDC needs `enable-openid-connect: true` on the job. `GITHUB_TOKEN` is Forgejo's own job token: write on its own repo only, useless at github.com and ghcr.io.
- Runners: `forgejo-5..8` (user John2143) and `forgejo-9..12` (org), labels `self-hosted` and `nixos` only; `forgejo-13..14` (org), label `validate` only, for argo's checks. All host mode, one job each, all on VM 101. PATH has bash, coreutils, git, nix, node 24, curl, jq, ssh, skopeo, grep, sed, awk, kubectl, `docker` (a Podman shim: no buildx, no `type=gha` cache). It has **no** python3, gcc, tofu, kustomize or sudo; get those with `nix shell nixpkgs#…`.
- zot (`registry.ts.2143.me`) is LAN/tailnet only and needs a login for every pull. The cloud cluster and DOKS cannot reach it.
- `2143-k8s` still pins `imagehost` (john2143.com), but no manifest there uses it since 2026-12-20. john2143.com's `update-prod` job does nothing useful.
- `2143-Labs/argo` on Forgejo has no deploy keys left. The integrations are argo `scripts/forgejo-ci-integrations.sh`, owner `argo-ci`, run with `ssh closet.local bash -s < scripts/forgejo-ci-integrations.sh`.
- Neither cluster's ServiceAccount issuer is a public https URL, so an in-cluster job cannot use an Authorized Integration. Those jobs use a scoped token of a bot user, kept in OpenBao.
- how.poe.sale, steam-lobby, Dino-Dash and Moss-And-Wool **cannot deploy today**: their GitHub org runners are retired and their argo keys are deleted.
- **Every runner on VM 101 is one trust zone.** All jobs run as `github-runner`, a trusted Nix user in the `podman` group, which is as good as root there. dotfiles' `fleet-deploy.yml` writes the SSH key of every NixOS host to disk on that VM while it runs. So whoever can start a job on Forgejo can take over the fleet. Today only John can.
- Other people who pushed in the last three months: Zarbof (Dino-Dash, Moss-And-Wool; almost all commits), Orbsa (Slapp, 3), ewancg (one private repo, 2).
- Forgejo 17.0.5 came out on 2026-12-23 with security fixes, one for code execution during repo creation. 17.x is supported until 2027-01-28.
- The five existing GitHub mirrors match Forgejo exactly (checked by comparing every ref).

### Working rules
- Worktrees live in `~/repos/worktrees/<repo>-<slug>`, based on a freshly fetched default branch. Forgejo PRs use `fj`; a title starting `WIP: ` is a draft. Never open a PR or push to an owner other than John2143 or 2143-Labs.
- `closet.local`'s login shell is fish: run remote bash as `ssh closet.local bash -s`. Home-cluster `kubectl` goes through it; the local context `platform-admin` is the cloud cluster.
- Never print a token. Never run `git push --mirror`, delete a GitHub repo or branch, or force-push a default branch.
- **Nobody but John gets write access to a Forgejo repo** while VM 101 is one trust zone. Others get read access and open PRs from forks; Forgejo holds their CI run until John approves it. Read the diff first, including the workflow files, and use **Approve once**, never **Approve always**.
- One active repo at a time in A10–A13. The next starts only when the previous one's **Done** check passes.

### Running this without an agent
Everything here is plain shell, git, `gh`, `fj` and curl. AI blocks are written for **bash**: type `bash` first. HUMAN blocks are **fish**. `PATCH repos/<r> {…}` (or `PUT`, `POST`, `DELETE`) in the text means:
```bash
read -rsp 'Forgejo token: ' FJ_TOKEN   # John2143, scope write:repository, from Settings → Applications
curl -fsS -X PATCH -H "Authorization: token $FJ_TOKEN" -H 'Content-Type: application/json' https://git.2143.me/api/v1/repos/<r> -d '{…}'
```
The order can stop safely after any block. After A8 all history is on Forgejo and nothing has changed about how apps deploy.

## Execution Blocks

**Standard stop**, used by every AI block: stop, apply the block's rollback, add a HUMAN block below it with the failing command, its error and what was changed, and do nothing further.

### A1 — Close the rots4 exposure
`git.2143.me/John2143/rots4` is **public and can be cloned without a login**: a stale copy (last push 2026-12-19) of the private `2143-Labs/rots4`. Run this first, whatever happens to the rest.
- **Runs:** `fj repo edit John2143/rots4 --private true`. Then check that nothing in it is unique: its only branch is `main` at `e39ba3eb`, and `git -C ~/repos/rots4 merge-base --is-ancestor e39ba3eb origin/main` exits 0. Then count requests to `git.2143.me` for paths starting `/John2143/rots4` since 2026-12-19 from outside the LAN and tailnet (Loki, argo `docs/` observability runbook). If there were any, run `GIT_CONFIG_GLOBAL=/dev/null nix run nixpkgs#gitleaks -- git ~/repos/rots4 --redact` (with `color.ui=always` in the git config, gitleaks scans 0 commits and reports no leaks) and list the findings for H2.
- **Done when:** `curl -s -o /dev/null -w '%{http_code}' https://git.2143.me/api/v1/repos/John2143/rots4` prints `404`, and the clone count is reported.
- **Rollback:** `fj repo edit John2143/rots4 --private false`.
- **If it fails:** standard stop.

### A2 — Upgrade Forgejo to 17.0.5
- **Runs:** follow argo `docs/forgejo.md` **Upgrades**. Confirm that the last CNPG backup and the last Longhorn backup of `forgejo-data` are under 26 hours old. In one argo PR, change both image tags in `workloads/forgejo/deployment.yaml` from `17.0.4-rootless` to `17.0.5-rootless` and the memory limit from 1Gi to 2Gi (imports need it; Dino-Dash is 768 MB). git.2143.me is down for about a minute; apps keep running.
- **Done when:** `curl -s https://git.2143.me/api/v1/version` starts with `17.0.5`, `git ls-remote` works over SSH, and a login through Pocket ID works (`fj whoami`).
- **Rollback:** revert the PR. If 17.0.4 refuses to start because the database was migrated, restore by `docs/db-backups.md` and `docs/offsite-data.md`, both to the same time.
- **If it fails:** standard stop.

### A3 — Prove that Forgejo can be restored
Forgejo is about to hold the only copy of new PRs.
- **Runs:**
  - Database: follow argo `docs/db-backups.md` lines 135–210 with `forgejo-db` as the source, in namespace `db-restore-drill`.
  - Git data: create a Longhorn Volume `forgejo-drill` whose `spec.fromBackup` is the `.status.url` of the newest `backups.longhorn.io` for volume `pvc-98b80b63-a65e-49a4-80d1-f5735ae39cb0`, bind it with a PV and PVC in the same namespace, and mount it read-only in a pod using the Forgejo image.
- **Done when:** `select count(*) from repository` in the copy matches production, and `git -C <mount>/git/repositories/2143-labs/argo.git fsck --connectivity-only` exits 0 (find the path with `ls` if it differs).
- **Rollback:** delete the namespace, PV and volume; do this on success too. Production is only read.
- **If it fails:** standard stop. **Nothing after this block may run until a restore works.**

### H1 — GitHub App: DONE 2026-12-24
John reported this done. Nothing in A4 waits on him any more.
- **Checked:** App `2143-forgejo-mirror`, id `6375066`, owned by `2143-Labs`, permissions Contents: write, Workflows: write, Metadata: read; installed on `2143-Labs` for all repositories. OpenBao `consumers/john2143-com/argocd/github-mirror-app` is at version 1 (written 2026-12-24 07:51 UTC).
- **Not checkable from outside:** the installation on `John2143`, and that the secret's keys are named `appID` and `privateKey`. A4's dry run tests both.
- **To replace the key later:** App settings → generate a new private key, then `bao kv put -mount=consumers john2143-com/argocd/github-mirror-app appID=6375066 privateKey=@<downloaded .pem>`, delete the file and the old key.
- **Moved to H2:** deleting the `John2143/rots4` copy (still there) and rebuilding the issue index (only useful after A2).

### A4 — Mirror job: Forgejo → GitHub
Replaces Forgejo's built-in push mirrors, whose deploy keys cannot push workflow files (card #3542) and which delete GitHub-only refs. The App pattern is copied from cloud-argo `platform/image-bumper/bump.sh`.

**Runs:**
1. argo PR `feat(forgejo): mirror to GitHub with a GitHub App`, adding:
   - `workloads/github-mirror/`: `kustomization.yaml` (a `configMapGenerator` for `mirror.sh` with `disableNameSuffixHash: true`), `cronjob.yaml`, `mirror.sh`; and `apps/github-mirror.yaml`, copied from `apps/cloud-tenants.yaml` with destination namespace `argocd` and no `CreateNamespace`.
   - `workloads/secrets/argocd-github-mirror-app.yaml`: an ExternalSecret `github-mirror-app` in `argocd`, shaped like `argocd-forgejo-token.yaml`, with keys `appID` and `privateKey`, plus `ntfy_url` from store `openbao-shared-ntfy` exactly as `cloud-tenants-reconciler.yaml` does. Add ServiceAccount `eso-shared-ntfy` in namespace `argocd` to `eso-serviceaccounts.yaml`.
   - `cronjob.yaml`: schedule `*/5 * * * *`, `concurrencyPolicy: Forbid`, `backoffLimit: 0`, `activeDeadlineSeconds: 540`, non-root UID 999, read-only root filesystem, all capabilities dropped, `automountServiceAccountToken: false`, and the `dnsPolicy`/`dnsConfig` pin from `workloads/cloud-tenants/templates/cronjob.yaml` (search domain `argocd.svc.cluster.local`). emptyDir `/work` (`sizeLimit: 8Gi`).
     - initContainer `jwt`, image `quay.io/argoproj/argocd:v3.5.2` (it has openssl; the main image does not): signs the App JWT into `/work/jwt`, using the `b64url`/`header`/`payload`/`sig` lines of bump.sh's `token_for_owner`.
     - container `mirror`, image `docker.io/alpine/k8s:1.37.4` (bash, git, curl, jq), memory limit 1Gi. It mounts the existing Secret `forgejo-token` at `/secrets/forgejo` (John2143's `read:repository` token, which sees private repos) and `ntfy_url` at `/secrets/ntfy`.
   - `docs/2026-12-23-forgejo-primary.md`: this plan, so it can be followed without this session. In `docs/forgejo.md`: replace **Push mirrors** and **Adding a repo to this table** with how the job works, the opt-in (create the empty GitHub repo, add the topic `github-mirror`), what each error means, and the shared-runner rule about write access; drop `forgejo-mirror` from **Deploy keys**.
   - `mirror.sh` (tested against local repositories: rebases, deleted branches, GitHub-only commits, private-to-public):

```bash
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
```
2. Let the App through GitHub's rulesets. For `2143-Labs/{argo,cloud-argo,status,timestone-roadmap}` and every ruleset id from `gh api repos/<r>/rulesets --jq '.[].id'`: save the JSON to the session's scratch directory, append `{"actor_id": 6375066, "actor_type": "Integration", "bypass_mode": "always"}` to `bypass_actors`, and `PUT` it back (command in cloud-argo `docs/tenancy.md` lines 702–707).
3. Move the five existing mirrors over. With the job in `DRY_RUN=1`, add the topic to all five (`PUT repos/<r>/topics/github-mirror`) and start a run: `kubectl -n argocd create job --from=cronjob/github-mirror manual-<epoch>`. It must list no differences and end `5 repos, 0 errors`. If the ExternalSecret is not Ready or the `jwt` initContainer fails, the secret's key names or contents are wrong; if the log says `John2143/dotfiles: no GitHub repository the App can see`, the App is not installed on `John2143`. Either one is a standard stop for John to fix: change nothing further, and leave the push mirrors in place. Otherwise set `DRY_RUN=0`. Then for each repo: `DELETE repos/<r>/push_mirrors/<name>`, and delete the GitHub key titled `forgejo-mirror` (`gh repo deploy-key list -R <r>`, `gh repo deploy-key delete <id> -R <r>`).

- **Done when:** a commit on a test branch of `John2143/dotfiles` that edits a comment in `.github/workflows/fleet-bump.yml` is on GitHub within 6 minutes; deleting that branch on Forgejo leaves it on GitHub (then delete it there by hand); the log ends `0 errors`; no GitHub repo has a `forgejo-mirror` key.
- **Rollback:** suspend the CronJob, `PUT` the saved rulesets back, and re-create push mirrors by the old text of `docs/forgejo.md`.
- **If it fails:** standard stop.
- **Retry:** a single failed run, once; the next run starts within 5 minutes anyway.

### A5 — Import script and trial
**Runs:** argo PR adding two scripts (mode 755). `scripts/forgejo-import.sh` runs on `office` and needs `gh`, `jq`, `git` and ssh to `closet.local`:

```bash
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
total() { fj -o /dev/null -D - "$FJ/api/v1/repos/$1" | tr -d '\r' | awk 'tolower($1)=="x-total-count:"{print $2}'; }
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
```
`scripts/ci-bump.sh` is the one place that pushes an image change to argo, used by every repo in A10–A13:

```bash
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
```
Then try it on two repos, `import` then `cutover`: `John2143/timecode` (10 PRs, 13 releases, 13 tags, 8 branches) and one private repo.

If `cutover` reports that GitHub moved: `git clone --bare` from GitHub, push the listed refs to Forgejo **without force**, and rerun. New issues or PRs made on GitHub after the import cannot be added; delete the Forgejo repo and import again if it is not live yet, otherwise re-create them by hand.
- **Done when:** both print `ok`; on Forgejo a merged timecode PR shows its diff and comments and a release has its files; `curl` without a login gets 404 for the private one; the next mirror run has `0 errors` and GitHub's refs are unchanged.
- **Rollback:** the Cutover row of **Rollback**, then `fj repo delete` both.
- **If it fails:** standard stop.

### A6 — The 72 inactive repos
**Runs:**
1. The rest of the inactive set, in batches of 10, `import` then `cutover`. The set is every non-fork repo of both owners, minus the 5 moved repos, minus the 6 tenant repos, minus these 19 **active** ones: `John2143/{john2143.com,listen-brick,little_oil,Timestone-dev,node-rally-tools}`, `2143-Labs/{how.poe.sale,steam-lobby,Dino-Dash,Moss-And-Wool,balabusta,big_oil,site,2143-k8s,status,timestone-roadmap,timestone-logs,timestone-lobby-watcher,edge-tofu,Slapp}`. Expect **72**, the two from A5 included (306 MB; 7 are private). Only `John2143/bingo-homework-solver` uses LFS, and Forgejo's LFS is off: import it normally. Its history is complete, but its large files stay on GitHub only; say so in its Forgejo description.
   Their Actions stay off on both sides. Five are archived on GitHub (`bevy2025`, `rots-authserver`, `ROTS2`, `timestone-argo`, `timestone-tofu`); the script archives them on Forgejo and does not mirror them.
2. `John2143/rocketry` and `2143-Labs/ROTS` have classic branch protections on GitHub: delete them at cutover (`gh api -X DELETE repos/<r>/branches/<branch>/protection`), or a later mirror push is refused.
3. Two local repos: `bigp-tofu` has no remote at all. Create private `John2143/bigp-tofu` on Forgejo and push all branches, after `git -C ~/repos/bigp-tofu ls-files | grep -iE 'tfstate|\.env|\.pem|key'` prints nothing. Its gitignored state files still need their own backup: add that to card #3549. `~/repos/openfronter` points at an old name; repoint it to `2143-Labs/openfrontpro`.
- **Done when:** `import` rerun over all 72 prints `ok` for each; the mirror job reports `0 errors`; the private ones return 404 without a login.
- **Rollback:** per repo, the Cutover row of **Rollback**.
- **If it fails:** for one repo: delete it on Forgejo and import it once more; if that fails too, leave it on GitHub, note it on card #3549 and go on. More than three such repos: standard stop.
- **Retry:** GitHub allows 5,000 API requests an hour; Forgejo waits by itself when they run out.

### A7 — PR history of the five repos moved earlier
**Runs:** `scripts/forgejo-import.sh import --as <name>-github-history <owner>/<name>`, one at a time, for `2143-Labs/argo` (364 PRs), `2143-Labs/cloud-argo` (159), `2143-Labs/rots4` (131), `2143-Labs/sunspot` (55) and `John2143/dotfiles` (230). They cannot go into the live repos, whose Forgejo numbering already restarted at 1. Then set each to archived, with the description `GitHub issues and PRs up to 2026-12 (read-only). Live repo: <owner>/<name>`. Do not run `cutover` on them.

Open GitHub PRs worth keeping are visible there: argo #360 #361 #178, cloud-argo #27, rots4 #115. List them for John; do not re-open them.
- **Done when:** all five print `ok` (counts match), are archived, and the rots4 and sunspot archives return 404 without a login.
- **Rollback:** `fj repo delete <name>-github-history`. The live repos are not touched.
- **If it fails:** standard stop.

### A8 — Tenant repos: Forgejo mirrors GitHub
Tenants keep working on GitHub. Argo, the image bumper, the tenant reconciler and the previews stay exactly as they are.

**Runs:**
1. `scripts/forgejo-import.sh pull 2143-Labs/tenant-{template,john,sunspot,hamfie,timestone,ewan}` (bash expands the braces). Actions are switched off on the copies, so a workflow a tenant pushes on GitHub can never run on John's runners. Never give these repos the topic `github-mirror`; the mirror job refuses it.
2. cloud-argo PR: `docs/tenancy.md`, end of **1. Create the tenant**: run `scripts/forgejo-import.sh pull 2143-Labs/tenant-<name>` from argo so Forgejo has a copy. In **PR previews** and the image-bumper section, say that tenant repos live on GitHub on purpose. In the same PR, `scripts/new-tenant.sh` opens and merges its cloud-argo PR with `fj` (lines 85 and 129–134) instead of `gh`, because cloud-argo itself lives on Forgejo; `scripts/new-tenant.sh` is otherwise unchanged.
- **Done when:** all six print `ok: pull mirror`; a commit pushed to `tenant-john` on GitHub is on Forgejo within 70 minutes; `kubectl get applications -A` on the cloud cluster looks the same as before.
- **Rollback:** `fj repo delete` the copies; revert the PR.
- **If it fails:** standard stop.

### A9 — CI groundwork
**Runs:** argo PR `feat(ci): registry users and roles for the repos moving to Forgejo`:
- `workloads/zot/configmap.yaml`: `accessControl` entries for `2143-labs/{how-poe-sale,steam-lobby,dino-dash,moss-and-wool,balabusta,big-oil}` and `john2143/listen-brick`, each with its own user `<name>-ci` (`read,create,update`) and `cluster-pull` (`read`). No new retention policy: the catch-all keeps every tag, so prod images cannot expire.
- `scripts/zot-ci-users.sh <name>...`: for each name whose `consumers/john2143-com/default/zot-<name>-ci` does not exist, generate a password (`openssl rand -base64 33`), store `{username: <name>-ci, token}` there, and append a bcrypt line (`htpasswd -niBC 10`, password on stdin) to the full existing `htpasswd` value, written with `bao kv patch … htpasswd=-`. It prints names only.
- `scripts/bao-forgejo-ci.sh`: for each of the seven names, `read_policy <name>-ci-registry zot-<name>-ci` and a role of the same name bound to the repository and owner, any ref (PR builds push preview images, as rots4's do). Also:
  - policy `ghcr-push` reading `ghcr-push`; roles `john2143-com-ghcr` (`John2143/john2143.com`, `refs/heads/production`, push), `site-ghcr` (`2143-Labs/site`, main, push + workflow_dispatch), `k8s-ghcr` (`2143-Labs/2143-k8s`, main, push + schedule + workflow_dispatch);
  - role `status-production` (`2143-Labs/status`, main, push + workflow_dispatch) with the existing policy `ci-status-production`;
  - role `ci-edge-drift` (`2143-Labs/edge-tofu`, main, schedule + workflow_dispatch) with policies `ci-edge-drift` and `github-nix-read`.
- Pull secrets, harmless until used: `imagePullSecrets: [{name: registry-pull}]` on the big-oil (both), listen-brick and balabusta Deployments, which run in `default` where the Secret exists; `workloads/secrets/steam-lobby-registry-pull.yaml` (copy of `vpn-endpoints-registry-pull.yaml`) plus ServiceAccount `eso-shared-registry` in `steam-lobby`; and in the charts `how-poe-sale`, `dino-dash`, `moss-and-wool`, `steam-lobby-preview`: copy `workloads/rots-web/templates/registry-pull.yaml` and its `imagePullSecret` values, add ServiceAccount `eso-shared-registry`, and list the secret on every pod spec that runs the game's image.
- In `apps/{how-poe-sale,dino-dash,dino-dash-dev,moss-and-wool,moss-and-wool-dev}.yaml`, add `- { name: image.repository, value: ghcr.io/2143-labs/<image> }` above `image.tag`. It renders the same as today; CI later rewrites both lines in one commit, so a tag is never looked up in the wrong registry.
- `scripts/forgejo-ci-integrations.sh`: let a row override the target with a prefix assignment (`REPO=2143-Labs/2143-k8s fj site-fj …`; the functions already read `$REPO`). Rows are added as each repo moves.
- `docs/forgejo.md`: the new **zot users** and roles, `ci-bump.sh`, and `1000 + run number` tags.

Then create the user for Flux status posts, with no access yet: `forgejo admin user create --username flux-bot --email flux-bot@2143.me --random-password --must-change-password=false >/dev/null` inside the Forgejo pod.
- **Done when:** the PR is merged, every app in it is Synced/Healthy with the same images as before, and `forgejo-ci-integrations.sh` still exits 0.
- **Rollback:** revert the PR. Unused users and roles do no harm.
- **If it fails:** standard stop.

### H2 — Runner disk, one OpenBao session, two small Forgejo jobs
- **Why:** 15 more repos will build on VM 101, whose `/` was 77% full on 2026-12-23. The credentials need your login, and deleting a repo needs your yes.
- **You do:**
  1. **Disk** (finishes card #3737). It waits on nothing, so it can be done at any time, with the VM running. Checked 2026-12-24: `scsi0` is `tank:vm-101-disk-0` (100G) and holds `/` as its last partition; pool `tank` has 1.31T free; PBS backs VM 101 up nightly around 07:00 UTC. A virtual disk can grow but not shrink.
     On bigp (`ssh root@192.168.5.19`, bash):
     ```bash
     qm disk resize 101 scsi0 +100G
     ```
     On `github` (`ssh github`, fish). `sda`/`sdb` can swap at a reboot, so go by the disk's id:
     ```fish
     set d (readlink -f /dev/disk/by-id/scsi-0QEMU_QEMU_HARDDISK_drive-scsi0)
     lsblk $d    # must show 200G, with / on partition 2; otherwise stop
     sudo (nix build --no-link --print-out-paths nixpkgs#cloud-utils.guest)/bin/growpart $d 2
     sudo resize2fs {$d}2
     df -h /
     ```
  2. **GitHub token:** create a classic token with only `write:packages`, for images the cloud cluster and DOKS pull (a GitHub App cannot be relied on for ghcr.io pushes).
  3. **OpenBao:**
     ```fish
     bao login -method=oidc
     cd ~/repos/argo; git pull
     nix shell nixpkgs#apacheHttpd nixpkgs#openssl nixpkgs#jq -c ./scripts/zot-ci-users.sh how-poe-sale steam-lobby dino-dash moss-and-wool balabusta big-oil listen-brick
     env BAO_ADDR=https://openbao.ts.2143.me ./scripts/bao-forgejo-ci.sh
     read -s -P 'ghcr token: ' t; printf %s $t | bao kv put -mount=consumers john2143-com/default/ghcr-push username=John2143 token=-; set -e t
     bao kv metadata get -mount=consumers doks/flux-system/github-token
     ssh closet.local "kubectl -n default exec deploy/forgejo -c forgejo -- forgejo --config /run/forgejo/app.ini admin user generate-access-token --username flux-bot --token-name flux-status --scopes write:repository --raw" | string trim | bao kv put -mount=consumers doks/flux-system/forgejo-token token=-
     ssh closet.local "kubectl -n default exec deploy/forgejo -c forgejo -- forgejo --config /run/forgejo/app.ini admin user generate-access-token --username john2143 --token-name status-games --scopes read:repository --raw" | string trim | bao kv put -mount=consumers john2143-com/status-design/forgejo-pr-reader token=-
     ```
  4. Same session, if not done yet, the end of the previous migration: `for n in rots4-ci-argo dotfiles-ci-argo john2143-com-ci-argo; bao delete auth/jwt-forgejo/role/$n; bao delete auth/jwt-github/role/$n; bao policy delete $n; bao kv metadata delete -mount=consumers john2143-com/default/$n; end`.
  5. **Consent requested:** delete the stale `John2143/rots4` copy: `fj repo delete John2143/rots4`. Its only branch, `main` at `e39ba3eb`, is contained in `2143-Labs/rots4`. **Window:** any time; it is private since A1. **Approve by:** no deadline, and nothing waits on it. If A1 reported clones, decide what to rotate from its list.
  6. In Forgejo: Site administration → Dashboard → run **Rebuild issue indexer** (the 17.0.5 notes ask for it, so it must come after A2).
- **Expect:** `df -h /` on `github` shows about 197G; each `bao kv put` prints `version 1`. If the `metadata get` line fails, the mount or path differs: stop there and say so.
- **Confirm:** go if `bao kv metadata get -mount=consumers john2143-com/default/ghcr-push` and `… doks/flux-system/forgejo-token` both work.
- **Blocks:** A10.

### Reference: moving an active repo (used by A10–A13)
1. Tell the other agents and people (`secretaryctl ask "broadcast to all chats: <repo> moves to git.2143.me now; push there, not to GitHub"`). Wait for running GitHub jobs to finish.
2. `forgejo-import.sh import` and `cutover` (add `--keep-actions` only where the table says so). Open PRs keep their numbers. If GitHub has a classic branch protection (only john2143.com `master`, which requires `build`), delete it now with `gh api -X DELETE repos/<r>/branches/<branch>/protection`, or the mirror's push is refused.
3. If argo gets bumped: add the integration row, with the repo id from `GET repos/<r>` (`.id`), named `<name>-fj` because the GitHub-issued row of the plain name still exists; run the script; note the audience.
4. On a branch, `git mv .github/workflows .forgejo/workflows` and convert it with the rules below. This leaves no workflow for GitHub to run. Switch Actions on (`PATCH repos/<r> {"has_actions":true}`), open the PR, get it green, merge. For john2143.com and status, protect the default branch on Forgejo: `POST repos/<r>/branch_protections {"rule_name":"<branch>","enable_push":true,"enable_status_check":true,"status_check_contexts":["<context>"]}`, with the context copied from `GET repos/<r>/commits/<PR head sha>/statuses` (Forgejo's names look like `CI / build (pull_request)`, not `build`).
5. In argo, switch the repo's preview ApplicationSet, if it has one: replace `github:` with the `gitea:` block of `apps/rots-web-preview.yaml` (only `repo` differs), and add `- { name: image.repository, value: registry.ts.2143.me/2143-labs/<image> }`.
6. **Done** when a push produced a green run, argo `main` has the bump with pusher `argo-ci` (`curl -s 'https://git.2143.me/api/v1/repos/2143-Labs/argo/activities/feeds?limit=10'`), the running pod uses the new image, a test PR gets a preview if the repo has them, and the commit is on GitHub.

**Conversion rules**
- `runs-on: ubuntu-*` → `[self-hosted, nixos]`. Delete `permissions:`, `environment:` and steps that install tools with `sudo` or `apt-get`. Keep the fork-PR guards. `actions/checkout@v7`.
- `docker/setup-buildx-action`, `login-action`, `build-push-action`, `metadata-action` → plain `docker build` and `docker push`, with no cache flags (the runner keeps its layer cache).
- `setup-python`, `setup-node`, `setup-opentofu`, kustomize → `nix shell nixpkgs#python312`, `#nodejs_24`, `#opentofu`, `#kustomize -c …`.
- `${{ github.run_number }}` as a tag → a first step `echo "tag=$((1000 + GITHUB_RUN_NUMBER))" >> "$GITHUB_OUTPUT"`.
- A path filter naming `.github/workflows/…` → `.forgejo/workflows/…`.
- Workflow-level `concurrency: {group: "<name>-${{ github.ref }}", cancel-in-progress: ${{ github.event_name == 'pull_request' }}}`, so an older push cannot deploy after a newer one.
- Copy rots4's `scripts/ci-openbao-read.sh` into the repo, changing only its header comment.

**Registry login** (job needs `enable-openid-connect: true`; for ghcr.io use the ghcr role, key `ghcr-push` and host `ghcr.io`):
```yaml
      - name: Log in to the registry
        run: |
          set -euo pipefail
          export DOCKER_CONFIG="$RUNNER_TEMP/docker-config"; mkdir -p "$DOCKER_CONFIG"
          echo "DOCKER_CONFIG=$DOCKER_CONFIG" >> "$GITHUB_ENV"
          c=$(mktemp); trap 'rm -f "$c"' EXIT
          scripts/ci-openbao-read.sh <name>-ci-registry john2143-com/default/zot-<name>-ci "$c"
          jq -j .token "$c" | docker login registry.ts.2143.me -u "$(jq -r .username "$c")" --password-stdin
```
End the job with `if: always()` → `rm -rf "$DOCKER_CONFIG"`. Repos that push Nix-built tarballs use `skopeo login --authfile "$RUNNER_TEMP/auth.json"`, `REGISTRY_AUTH_FILE` and `skopeo copy --format oci`, as rots4's `build_nix.yml` step "Push images" does.

**Argo bump** (the edits come from the table; `AUDIENCE` is not secret):
```yaml
  deploy:
    needs: build
    if: github.event_name != 'pull_request' && github.ref == 'refs/heads/<deploy branch>'
    runs-on: [self-hosted, nixos]
    enable-openid-connect: true
    steps:
      - name: Point argo at the new image
        env:
          AUDIENCE: "<audience of <name>-fj>"
          TAG: ${{ needs.build.outputs.tag }}
        run: |
          set -euo pipefail
          dir=$(mktemp -d); trap 'rm -rf "$dir"' EXIT
          git clone -q https://git.2143.me/2143-Labs/argo.git "$dir"
          "$dir/scripts/ci-bump.sh" "bump <name> image to $TAG" <edits>
```

**Branches instead of environments.** Only john2143.com has a real approval today. Repos with a manual gate get a `production` branch: the default branch builds and tests, and a push to `production` builds and deploys. Create `production` from the default branch and protect it: `POST repos/<r>/branch_protections {"rule_name":"production","enable_push":true,"enable_push_whitelist":true,"push_whitelist_usernames":["John2143"]}`. Promote with `git push origin origin/master:production` (or `origin/main:production`).

### A10 — Apps that deploy, John is the only pusher
**Runs:** the reference move for each row, in this order.

| Repo | Deploy branch, integration claims | Specifics (`Z` = `registry.ts.2143.me/2143-labs`) |
|---|---|---|
| how.poe.sale | `main`; push | `skopeo` to `Z/how-poe-sale:sha-<sha>`. Edits: `param apps/how-poe-sale.yaml image.repository Z/how-poe-sale`, `param apps/how-poe-sale.yaml image.tag "$TAG"`. Close GitHub PR #27 and its imported copy first; the primary checkout has 2 dirty files that are not ours. Preview: yes. |
| steam-lobby | `production` (new); push | `main` and PRs build, test and push (`pr-<n>` for previews). Drop `workflow_dispatch` and both `promote-*` jobs; `timestone-argo` is archived. The deploy job keeps promote-reference's Python edit (GAME_MODES, Recreate) via `nix shell nixpkgs#python3`, with its image pattern changed to `\S+/steam-lobby[:@]\S+` and the output to `Z/steam-lobby:$TAG`; it runs in the argo clone, followed by `ci-bump.sh` with no edits. This Deployment is `Recreate`: check that the tag is in zot (`skopeo inspect`) before pushing the bump. **Do not push `production` just to test**: John's next promotion is the first run. Preview: yes (`steam-lobby-preview`, `image.repository` parameter). |
| balabusta | `main`; push,schedule | Finish before Sunday 2026-12-27 00:00 UTC, or after that run. `Z/balabusta`. Edit: `image workloads/friends/balabusta/deployment.yaml balabusta "Z/balabusta:$TAG"`. |
| John2143/listen-brick | `main`; push | `registry.ts.2143.me/john2143/listen-brick`. Edit: `image workloads/listen-brick/deployment.yaml listen-brick …`. Checkout is `~/repos/listen-brick-2143`. |
| big_oil | none; no integration row | Build and push `Z/big-oil` only, as today; delete the "Make the container package public" step. The gate's nix shell already works. |
| John2143/john2143.com | `production` (new); `ref=refs/heads/production`, push | Images stay on **ghcr.io** (the cloud cluster pins one), role `john2143-com-ghcr`. `master` and PRs only build; `production` builds, pushes both images and deploys. Delete job `update-prod` and the `[direct-prod]` rule. Edits: `image` on `workloads/imageserver/deployment.yaml` (`john2143\.com`) and `workloads/john2143-worker/workerdeployment.yaml` (`john2143\.com-worker`), and the existing `unsafeCustomBuildID` sed, run in the clone before `ci-bump.sh`. |
| 2143-k8s | — | Before `site`. See below. |
| site | `main`; push, **target `2143-Labs/2143-k8s`** | ghcr.io, role `site-ghcr`. In `promote`, replace the `ssh-key` checkout with an anonymous clone of `2143-k8s`, run its Python and kustomize steps there in `nix shell nixpkgs#python3 nixpkgs#kustomize`, then clone argo as in **Argo bump** and push with `REPO_DIR=<2143-k8s clone> "$dir/scripts/ci-bump.sh" "bump site image to $TAG"` (no edits: it commits what those steps changed). First `fj org team repo add -H git.2143.me 2143-Labs argoci 2143-k8s`. |

**2143-k8s** (Flux on DOKS). Uses the `flux-bot` user from A9 and its token from H2: `PUT repos/2143-Labs/2143-k8s/collaborators/flux-bot {"permission":"write"}`, on this repo only. Then one PR: `gitrepository.yaml` url → `https://git.2143.me/2143-Labs/2143-k8s.git`; `notification-provider.yaml` → name `forgejo-status`, `type: gitea`, `address: https://git.2143.me/2143-Labs/2143-k8s`, secret `forgejo-token` (alert `providerRef` too); `externalsecrets-flux-system.yaml` → the new key; delete the `imagehost` image entry. Workflows: `deploy-status.yml` posts to `https://git.2143.me/api/v1/repos/$GITHUB_REPOSITORY/statuses/$GITHUB_SHA` with `Authorization: token $GITHUB_TOKEN`; in `tor.yml`, replace `git-auto-commit-action` with a plain commit and push, and the wait loop with `curl` on `…/api/v1/repos/<r>/commits/$sha/statuses`, reading `.status` (Forgejo's field) instead of `.state`; `derper.yml` gets `branches: [main]`; both push to ghcr.io with role `k8s-ghcr`. Flux still reads GitHub until this commit reaches it through the mirror, then switches itself. **Done** when `kubectl -n flux-system get gitrepository 2143-k8s` (context `2143prod`) shows the Forgejo URL Ready and a commit gets a `Flux/prod` success status on Forgejo.
- **Done when:** each row passes check 6 of the reference.
- **Rollback:** per repo: revert its workflow PR, then the Cutover row of **Rollback**. The current image keeps running throughout.
- **If it fails:** standard stop.
- **Retry:** a failed job, once.

### A11 — Repos that Argo CD or tools read directly
**Runs:** the reference move for each row, in this order. Finally run `forgejo-import.sh import 2143-Labs/timestone-logs` (no cutover) and write its repo id into H3.

| Repo | What changes |
|---|---|
| status | argo: add `https://git.2143.me/2143-Labs/status.git` to `apps/default-project.yaml`; switch `repoURL` in `apps/status-design.yaml` and `apps/status-design-preview.yaml`; preview generator → `gitea`. CI: convert `ci.yml` and `deploy.yml`; keep the job name `test`; `infra/bao-env.sh` logs in at `jwt-forgejo`; keep the `deploy` pointer branch (the job token can push it). Protect `main`: status check `test`. **The droplet keeps pulling from the GitHub mirror**: the status page must work when home is down, and changing its cloud-init could replace the droplet. Do not touch `infra/main.tf`. `scripts/games_snapshot.py`: **done differently on 2026-12-31** (status #35 and #36, argo #100). Each game names its PR source, GitHub or Forgejo, and each source has its own token, because Dino-Dash and Moss-And-Wool stay on GitHub. Keep `games.githubKey` as it is; `forgejo-pr-reader` is `games.forgejoKey`. See `docs/games-tracker.md`. |
| timestone-roadmap | argo: project entry, `apps/timestone-roadmap.yaml`, preview generator and `repoURL`. No CI. |
| edge-tofu | `drift.yml`: `jwt-forgejo`; clone dotfiles from Forgejo; replace the `github.token` in `NIX_CONFIG` with the `github-nix-token` value read after login, as dotfiles' workflows do (move the login before the build and mint a second token for the plans, because the first lasts 10 minutes). `pr.yml`: `nix shell nixpkgs#python312` and `#opentofu`, drop the Nix installer, and put `render` in concurrency group `edge-tofu-render`, because it writes fixed `/tmp` paths on a shared machine. |
| timestone-lobby-watcher, node-rally-tools | No CI. dotfiles `flake.nix`: `git+https://git.2143.me/2143-Labs/timestone-lobby-watcher` and `git+https://git.2143.me/John2143/node-rally-tools`, then `nix flake update <input>` for those two only. |
| little_oil, Timestone-dev | `cutover --keep-actions`: their Windows and signed builds need GitHub's runners, and a mirrored push or tag still starts them. Add `.forgejo/workflows/pr.yml` for PRs: `nix build -L`; for Timestone-dev `nix build .#timestone .#timestone-install-linux`. In little_oil delete `.github/dependabot.yml`; its PRs would only exist on the mirror. Releases keep being published on GitHub. |
| Slapp | `cutover --keep-actions`; nothing deploys its image yet, and its open PR #5 already plans a new registry. |
- **Done when:** each repo's CI is green on Forgejo, its Argo apps are Synced from the Forgejo URL, `nix flake check --no-build` passes in dotfiles, and little_oil's Windows build still starts on GitHub from a mirrored push.
- **Rollback:** as A10. For Argo sources, put the GitHub `repoURL` back; the mirror is current.
- **If it fails:** standard stop.

### H3 — Two roles for timestone-logs
- **Why:** its image goes to the timestone tenant's registry, whose OpenBao only you can change.
- **You do**, with `<id>` from A11 (the org id is 34):
  ```fish
  set -x BAO_ADDR https://bao.cloud.2143.me
  bao login -method=oidc -path=oidc -namespace=t-timestone role=tenant
  bao write -namespace=t-timestone auth/forgejo-actions/role/timestone-logs-main role_type=jwt user_claim=repository bound_audiences=$BAO_ADDR bound_subject='repo:2143-Labs-34/timestone-logs-<id>:ref:refs/heads/main' token_policies=github-ci token_ttl=5m
  bao write -namespace=t-timestone auth/forgejo-actions/role/timestone-logs-pr role_type=jwt user_claim=repository bound_audiences=$BAO_ADDR bound_subject='repo:2143-Labs-34/timestone-logs-<id>:pull_request' token_policies=github-ci token_ttl=5m
  ```
- **Expect:** `Success! Data written to: auth/forgejo-actions/role/…` twice.
- **Confirm:** go if `bao read -namespace=t-timestone auth/forgejo-actions/role/timestone-logs-main` shows the subject with the right id.
- **Blocks:** A12 only.

### A12 — timestone-logs
**Runs:** the reference move. `ROLE` as today; auth path `github-actions` → `forgejo-actions`; plain `docker build` and two pushes; keep the `build-<sha7>` tag push, which the image bumper waits for. The image bumper keeps reading that tag from GitHub, where the mirror puts it within 5 minutes, as it already does for sunspot. If a login is refused, print only the token's `sub` claim in a debug run and add a HUMAN block to rewrite the role with it.
- **Done when:** a push to `main` builds, `build-<sha7>` is on GitHub, and the next bumper run moves tenant-timestone to it.
- **Rollback:** as A10.
- **If it fails:** standard stop.

### H4 — How Zarbof works on Dino-Dash and Moss-And-Wool
- **Why:** Zarbof makes almost every commit there. Write access on Forgejo today would let any workflow he pushes, or anyone using his account, read the SSH key of all your machines (see Facts).
- **Question:** which of these?
  - **a) Fork PRs, now.** He gets read access, opens PRs from a fork, and you approve each CI run and merge. No new machine. His PRs get no preview, because fork jobs get no OIDC token.
  - **b) A separate runner VM first (recommended if he stays this active).** A second NixOS VM takes the org-wide and user-wide runner jobs, and VM 101 is re-registered for John's own infrastructure repos only. Then he can have write access. This needs its own plan.
  - **c) Keep both games on GitHub.** Forgejo pulls a copy only if they become public, because the pull mirror refuses private repos. They still need working GitHub runners before they can deploy.
- **Answer needed:** a, b or c. **Until you answer, both repos stay on GitHub untouched**, and everything else goes on. Even with b, someone with write access to a repo that deploys can push anything to argo; that was equally true with the old deploy key.
- **Blocks:** A13 only.

### A13 — Dino-Dash and Moss-And-Wool (after H4 answer a, or b once its VM works)
**Runs:** have Zarbof sign in once at git.2143.me (Pocket ID group `forgejo`, never `forgejo-admins`), then the reference move for each row, then give him `read` (a) or `write` (b) as a collaborator.

| Repo | Deploy branch, integration claims | Specifics (`Z` = `registry.ts.2143.me/2143-labs`) |
|---|---|---|
| Dino-Dash | `master`→`apps/dino-dash.yaml`, `dev`→`apps/dino-dash-dev.yaml`; `ref=refs/heads/master,refs/heads/dev`, push | Convert `deploy.yml` on **both** branches (they diverged). Tags `web-sha-…`/`server-sha-…` on `Z/dino-dash`; `image.tag` stays `sha-<sha>`. Leave `ci.yml` manual-only, as dsstar asked: `nix shell nixpkgs#nodejs_22 -c npm …`. Open PR #15 is Zarbof's: tell him to merge `dev` in. Preview: yes. |
| Moss-And-Wool | same with `moss-and-wool`/`-dev` | Both branches. `Z/moss-and-wool:sha-<sha>`. Preview: yes. |

If either repo does move to Forgejo later, set `"source": "forgejo"` on its `GAMES` entry in the status repo. With H4 answered c, skip this whole block.
- **Done when:** both pass check 6 of the reference, and Zarbof has confirmed that he can open a PR.
- **Rollback:** as A10.
- **If it fails:** standard stop.

### H5 — Close GitHub's side doors
- **Why:** org members can push to every GitHub repo today, and a push to a mirror is refused by the mirror job and has to be merged by hand.
- **You do:**
  1. Only if Dino-Dash and Moss-And-Wool are still on GitHub: add Zarbof as a direct **Write** collaborator on both.
  2. GitHub → 2143-Labs → Settings → Member privileges → Base permissions → **Read** (it is Write today). Tenants keep push access: tilderain and vevota, ewancg and SofiaOliva are direct collaborators on their own repos.
  3. Tell Orbsa (Slapp) and ewancg (a private repo) that the repo moved and that they can open PRs on git.2143.me; add them to Pocket ID group `forgejo` and give read access when they ask.
  4. Pocket ID → user `argo-ci` → create a login code, sign in to git.2143.me in a private window, and under Settings → Authorized Integrations delete `john2143.com`, `balabusta`, `how.poe.sale`, `listen-brick`, `steam-lobby`, and, once moved, `Dino-Dash` and `Moss-And-Wool`. **Keep `aross.studio` and `1stanniversary`**: those repos belong to other people and stay on GitHub.
- **Expect:** the integrations page lists `aross.studio`, `1stanniversary`, `rots4`, `dotfiles` and the new `…-fj` rows.
- **Confirm:** go if `gh api orgs/2143-Labs --jq .default_repository_permission` prints `read`.
- **Blocks:** A14.

### A14 — Turn off what GitHub no longer does
**Runs:**
1. GitHub secrets of moved repos: `DEPLOY_KEY_2143_K8S` and `PAT_PACKAGES` (john2143.com, site, steam-lobby), and the write keys on `2143-Labs/2143-k8s` (`john2143.com CI`, `site CI`, `argocd` once Argo no longer uses it) and, once moved, Moss-And-Wool ("Kael"; ask Zarbof who that is first). Leave Timestone-dev's Azure secrets.
2. dotfiles PR: remove runner `john2143-com` and `timestone-dev` (its jobs use GitHub-hosted runners) with their tmpfiles and mounts. Keep `oh-my-pi`, a fork that stays. On GitHub, disable the leftover workflow in `John2143/dotfiles`, and Actions in `rots4`, `cloud-argo` and `dotfiles`; keep argo's `Edge probe`, which must run outside the house.
3. Remove the deleted `gh` rows from `scripts/forgejo-ci-integrations.sh`; it must exit 0. Set the direct collaborators on moved GitHub repos to read; leave the tenant repos alone.
4. Remove `https://github.com/2143-Labs/{argo,status,timestone-roadmap}.git` from argo's project. Remove argo's `github-token` ExternalSecret once `git grep github-token` in argo finds only its own definition. Keep the `cloud-tenants` GitHub token: the tenant reconciler still uses it.
5. Cards: close #3542, #3551, #3563, #3565 and #3737; close #3564 with the note that tenants stay on GitHub by decision; update #3549 with the final list and #3733 with what is left. New cards: Renovate still opens argo PRs on GitHub (last 2026-12-20), point it at Forgejo; a separate runner VM, if H4 was not answered b.
6. Run every check in **Verification**.
- **Done when:** **Verification** passes.
- **Rollback:** secrets and keys cannot be brought back; mint new ones by the repo's old workflow. Everything else: revert the PR.
- **If it fails:** standard stop.

## Critical files & anchors
- cloud-argo `platform/image-bumper/bump.sh`, `token_for_owner`: the App JWT code to reuse in A4. The script itself does not change.
- argo `scripts/forgejo-ci-integrations.sh`: source of truth for who may deploy; `integration()` reads `$REPO`.
- argo `scripts/bao-forgejo-ci.sh`, `read_policy`/`role`: the only place CI roles are defined.
- rots4 `.github/workflows/build_nix.yml` jobs `publish` and `deploy`, and sunspot `.github/workflows/site.yml`: the two working Forgejo pipelines to copy from (Nix tarballs, and Docker builds).

## Verification
- **Nothing lost:** `scripts/forgejo-import.sh import <all 91>` in verify mode prints `ok` for each right after its import: every GitHub branch and tag has the same sha on Forgejo, and issue, PR and release counts match. (Later runs may differ, because Forgejo moves on.)
- **Nothing exposed:** for every repo marked private on Forgejo, `curl -s -o /dev/null -w '%{http_code}' https://git.2143.me/api/v1/repos/<r>` prints 404. Visibility on GitHub does not decide this.
- **Mirror safety:** in a scratch repo pair, (a) a commit made only on GitHub's default branch makes the job report an error and is still there afterwards; (b) a branch deleted on Forgejo stays on GitHub; (c) a private Forgejo repo with a public GitHub twin is refused.
- **Deploys:** every deploying repo has at least one bump on argo `main` by `argo-ci` (steam-lobby: at John's next promotion), and `kubectl get pods -A -o jsonpath='{..image}' | tr ' ' '\n' | sort -u` shows the new tags running.
- **Refused:** a PR in john2143.com cannot deploy: its token gets `401` from `https://git.2143.me/2143-Labs/argo.git/info/refs?service=git-receive-pack`.
- **Clean end:** `gh api repos/<r>/keys` lists no write key on any moved repo; the integrations script exits 0; the mirror job has run for 24 hours with `0 errors`.
- **Tenants untouched:** each `tenant-*` repo on Forgejo reports `mirror: true, has_actions: false`, and its GitHub `main` has had no commit from this work.
- **One trust zone:** the only users with write access to any Forgejo repo are John2143, `argo-ci` (argo, 2143-k8s) and `flux-bot` (2143-k8s), unless H4 was answered b.

## Rollback
No commit that exists only on GitHub is ever deleted or overwritten, so GitHub stays a full copy of the code. Issues, PRs and releases made on Forgejo after a cutover exist only there.

| Stage | To undo |
|---|---|
| Mirror job (A4) | Suspend the CronJob. Re-add a push mirror by argo `docs/forgejo.md` if it must stay off |
| Import, before cutover | Delete the Forgejo repo; GitHub is untouched |
| Cutover | Remove the topic, `gh api -X PUT repos/<r>/actions/permissions -F enabled=true`, `git remote set-url origin` back. Push to GitHub any commits made on Forgejo since. PRs opened on Forgejo since then stay there |
| CI conversion (A10–A13) | Revert the workflow PR. Deploy by hand: edit the tag in argo and push |
| Bad image | `git revert` the bump commit in argo |
| Tenant copies (A8) | Delete the Forgejo copy; GitHub was never changed |

## Assumptions & contingencies
- **The public `John2143/rots4` copy is deleted**, since the private repo contains all of it. John runs the deletion in H2; A1 makes it private until then.
- **All 27 forks stay on GitHub**, including the ones in use: `oh-my-pi`, `Timestone`, `cert-manager-webhook-desec` (both clusters deploy from it), `zigbee-rs` and `Lidarr`. Their GitHub Actions and runner stay.
- **Windows builds stay on GitHub's runners** (little_oil, Timestone-dev): Forgejo's runner supports only Linux.
- **ghcr.io stays** for john2143.com, site, tor and derper, because machines outside the house pull them. Old images there are not deleted.
- **GitHub releases of little_oil and Timestone-dev** made after the move appear on GitHub only.
- **An import runs Forgejo out of memory** (pod `OOMKilled`): raise the limit to 4Gi for the import and retry.
- **GitHub refuses the App's push with "without workflows permission":** the installation has not accepted the permission. John approves it on the App's installation page.
- **The mirror run exceeds 9 minutes** on the first run after a big batch: move topics over in smaller groups.
- **"Tenants" means the six `tenant-*` repos.** The timestone tools (`timestone-logs`, `-roadmap`, `-lobby-watcher`) move, because only John has pushed to them in the last three months.
- **A job stays "waiting":** its `runs-on` still names an `ubuntu` label, or all runners of that scope are busy.
- **Order can change** except: A1–A3 before everything, A4 and A5 before A6–A8, H2 before A10, and `2143-k8s` before `site`.
