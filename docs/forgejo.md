# Forgejo (git.2143.me)

Self-hosted Forgejo (rootless image `codeberg.org/forgejo/forgejo:<tag>-rootless`, tag pinned in `workloads/forgejo/deployment.yaml`), deployed 2026-12-18. Public repositories can be browsed anonymously. Pocket ID is the only way to sign in.

- `apps/forgejo.yaml` → `workloads/forgejo/`: one-replica Deployment (`Recreate`, UID 1000), ConfigMap `forgejo-config` (app.ini without secrets), PVC `forgejo-data` (`longhorn-3`, 20Gi, nightly Longhorn backup plus offsite mirror), Service `forgejo` (ClusterIP 80 → 3000), and Service `forgejo-ssh` (LoadBalancer `192.168.6.36`, v4 only).
- `apps/forgejo-db.yaml` → `workloads/forgejo-db/`: CNPG `forgejo-db`, 2 instances on `longhorn-cnpg`, `pg_trgm` created at initdb. It has a WAL archive and a daily base backup offsite (barman-cloud, same layout as `penpot-db`).
- Route: `workloads/gateway/templates/forgejo-route.yaml` on `shared-gateway` listener `2143-me-wildcard-https`, class B gate (`public-rate-limit`, `public-inflight-limit`, `crowdsec-bouncer-noappsec`; asserted in `policies/edge.yaml`). Git smart-HTTP pushes large bodies, so no AppSec.
- DNS: `git.2143.me` is an **A record only**, written by the DDNS CronJob (`sync 2143.me m git` in `workloads/ddns/cronjob.yaml`). There is deliberately no AAAA: the SSH VIP has no public IPv6, and a CNAME into `2143.me` would inherit the Traefik AAAA and send SSH clients to a dead v6 address.
- Router: MikroTik dst-nat `git ssh (tcp/22) -> .6.36` and `git ssh alt (tcp/2222) -> .6.36`, with the `lan-hairpin` mirrors ([network edge](network-edge.md)). The Verizon box is in DMZ, so it needs no entry.

## Secrets

OpenBao, mount `consumers` ([adding a secret](adding-a-secret.md)):

- `john2143-com/default/forgejo-secrets`: `SECRET_KEY`, `INTERNAL_TOKEN`, `JWT_SECRET`. ExternalSecret `workloads/secrets/default-forgejo-secrets.yaml`.
- `john2143-com/default/forgejo-db-password`: `username` (`forgejo`), `password`. ExternalSecret `workloads/secrets/default-forgejo-db-password.yaml`. CNPG's managed role and the app both use it.

The init container `config` runs `environment-to-ini`, which merges these values (as `FORGEJO__<section>__<KEY>` env vars) into the ConfigMap's app.ini and writes `/run/forgejo/app.ini` to an emptyDir. Secrets therefore never reach git or the backed-up PVC.

- Do not rotate `SECRET_KEY`: Forgejo encrypts stored secrets (2FA secrets among them) with it.
- `JWT_SECRET` must be base64url of exactly 32 bytes.

`forgejo admin …` in an exec does **not** read `GITEA_APP_INI`, so always pass `--config /run/forgejo/app.ini`:

```
kubectl -n default exec deploy/forgejo -- forgejo --config /run/forgejo/app.ini admin user list
```

## Login (Pocket ID)

- Pocket ID client `Forgejo` (id `forgejo`) at `https://au.2143.me`: confidential, PKCE, callback `https://git.2143.me/user/oauth2/pocketid/callback`, group-restricted to `forgejo` and `forgejo-admins`. **Inviting someone means adding them to group `forgejo` in Pocket ID.** Forgejo itself has registration disabled.
- `forgejo-admins` maps to Forgejo site admin, and Forgejo **recomputes** the admin flag from the `groups` claim on every login. To grant admin, add the user to the group; to revoke it, remove them from it. Changing the flag in the Forgejo UI is undone at their next login.
- `ENABLE_INTERNAL_SIGNIN=false` and `ENABLE_BASIC_AUTHENTICATION=false` mean there are no local passwords. Git over HTTPS uses an access token as the password; tokens still work with basic auth.
- The auth source lives **in the database, not in git**. Create it with:

```
kubectl -n default exec deploy/forgejo -- forgejo --config /run/forgejo/app.ini admin auth add-oauth \
  --name pocketid --provider openidConnect --key forgejo --secret "$SECRET" \
  --auto-discover-url https://au.2143.me/.well-known/openid-configuration \
  --scopes "openid email profile groups" --group-claim-name groups --admin-group forgejo-admins
kubectl -n default rollout restart deploy/forgejo
```

Mint `$SECRET` in Pocket ID: **OIDC Clients → Forgejo → secrets**, or `POST /api/admin/clients/forgejo/secrets` with an admin API key, which returns it once. To replace the source, use `admin auth list`, then `admin auth delete --id <ID>`, then add it again.

### Break glass (Pocket ID down)

1. Set `ENABLE_INTERNAL_SIGNIN = true` in `workloads/forgejo/configmap.yaml` and let Argo sync. Reloader restarts the pod.
2. Run `forgejo --config /run/forgejo/app.ini admin user change-password --username <user> --password <pw>`.
3. Log in, do what is needed, then revert the ConfigMap.

## Access tokens

`forgejo admin user generate-access-token --username <u> --token-name <n> --scopes <list> --raw` creates a token. The API can't delete one here: `DELETE /api/v1/users/{u}/tokens/{id}` requires password basic auth, which is disabled. Delete it from the user's settings page in the browser, or on the CNPG primary:

```
PRIMARY=$(kubectl -n default get pods -l cnpg.io/cluster=forgejo-db,cnpg.io/instanceRole=primary -o jsonpath='{.items[0].metadata.name}')
kubectl -n default exec "$PRIMARY" -c postgres -- psql -U postgres -d forgejo -Atc "DELETE FROM access_token WHERE name='<name>' RETURNING id;"
```

## SSH

- Forgejo's builtin SSH server listens on pod port 2222. `forgejo-ssh` publishes it as 22 and 2222 on `192.168.6.36`. Clone URLs show `ssh://git@git.2143.me/<owner>/<repo>.git` (port 22). Port 2222 is a fallback for networks that block outbound 22.
- `.6.36` is a separate VIP, not `.6.6`, for two reasons. Traefik's Service is `externalTrafficPolicy: Local`, so MetalLB cannot share its address with another pod set. And Traefik has no entrypoint for 22.
- With `externalTrafficPolicy: Local` and one replica, MetalLB advertises `.6.36` only from the node whose Forgejo pod is Ready. While the pod restarts, or while it waits on the database (for example during a CNPG switchover), the router has no route and SSH times out. Check `/ip route print where dst-address=192.168.6.36/32` on the router before suspecting the dst-nat rules.
- One hostname serves web and SSH because LAN split-horizon is off: clients resolve the public IP, and the router splits by port, sending 443 to `.6.6` and 22 to `.6.36`. **If the `lan-dns forward` entries on the router are restored**, LAN clients will get `.6.6` for `git.2143.me` and SSH from the LAN breaks. Fix it with a second name: an A record `git-ssh.2143.me`, a `lan-dns` hosts entry pointing at `192.168.6.36`, and `SSH_DOMAIN = git-ssh.2143.me`.
- The host key is on the PVC at `/var/lib/gitea/data/ssh/gitea.rsa` (RSA 4096, fingerprint `SHA256:lj20x3rImNV9Tu6QyoEanVZ00ToCGrivnY19nn373+M`). Forgejo generated it on first start, and it survives restarts and PVC restores (checked 2026-12-19 across a rollout restart).
- Users add their SSH keys under **Settings → SSH / GPG Keys** in the browser. `POST /api/v1/user/keys` refuses token auth (it needs password basic auth, which is off). An admin token can add a key for any user with `POST /api/v1/admin/users/{username}/keys`.

## Backups and restore

- Database: CNPG + barman-cloud to B2 (WAL archive plus a daily base backup at 05:00 UTC). See [offsite database backups](db-backups.md).
- Repositories: PVC `forgejo-data` gets the Longhorn nightly backup at 03:00 (retain 30) and the offsite mirror on Sunday at 06:00. See [offsite data](offsite-data.md).
- **Restore the DB and the PVC to the same point in time.** The DB holds repository metadata (repos, users, issues, keys) and the PVC holds the git data. Restoring only one leaves repositories missing or orphaned.
- The OIDC auth source is in the DB. A DB restored from before the source existed has no login: re-run `add-oauth` with a freshly minted client secret, then restart the Deployment.
- Drill a restore before relying on it.

## Upgrades

Change the image tag in **both** the init container and the container in `workloads/forgejo/deployment.yaml`. Before upgrading, check that the last CNPG backup and the last Longhorn backup are recent, and read the release notes: there is no downgrade path once migrations run. 17.x is supported until 2027-01-28. v18 is due about 2027-01-14 and v19 LTS about 2027-04-15.

## Platform: canonical forge, CI and mirrors

Forgejo is the primary host for the repos of John2143 and 2143-Labs. PRs, CI and deploys happen here; GitHub keeps a copy of every repo that existed there. Plan and history: [Forgejo as primary host](2026-12-23-forgejo-primary.md).

- **GitHub mirrors.** The CronJob `github-mirror` (namespace `argocd`, `workloads/github-mirror/mirror.sh`) runs every five minutes and copies each Forgejo repo that has the topic `github-mirror` to the GitHub repo of the same name. Its identity is the GitHub App `2143-forgejo-mirror` (id 6375066, installed on both owners; Secret `github-mirror-app`). It never deletes a branch or tag on GitHub (a merged branch stays there until you run `git push github --delete <branch>`, after it is gone from Forgejo), never moves an existing tag, and pushes the default branch without force. It force-pushes another branch only when Forgejo knows the commit GitHub has, which is the case after a rebase. Push to Forgejo (`origin`), never to GitHub.
  - **Mirror a new repo** (opt-in): create the empty GitHub repo with the same name and visibility, then add the topic `github-mirror` under the repo's title on Forgejo. If the GitHub repo has rulesets, add the App to their bypass list.
  - **Stop mirroring:** remove the topic. The GitHub copy stays as it is.
  - **Check it:** `kubectl -n argocd logs job/<newest github-mirror job>` ends with `done: <n> repos, 0 errors`. A failing run posts to ntfy at most once an hour. `DRY_RUN=1` in the CronJob lists the pushes without making them.
- **Mirror errors.**

  | Message | Meaning and fix |
  |---|---|
  | `no GitHub repository the App can see` | The GitHub repo does not exist, has another name, or the App is not installed on that owner. |
  | `archived on GitHub` | Unarchive it there, or remove the topic. |
  | `private here, public on GitHub: refused` | Make the GitHub repo private, or the Forgejo repo public. |
  | `<tag> differs on GitHub, left alone` | A tag was moved. Delete the GitHub tag by hand if Forgejo's is right. |
  | `<branch> has commits on GitHub that Forgejo never had` | Someone pushed to GitHub. Fetch that branch, merge it on Forgejo, and the next run pushes it. |
  | `push failed (see above)` | On the default branch, usually commits made on GitHub (fix as above) or a ruleset without the App in its bypass list. `without workflows permission`: accept the permission on the App's installation page. |
  | `a pull mirror of GitHub must not have the topic` | The repo is copied from GitHub to Forgejo (the `tenant-*` repos). Remove the topic. |

- **Games that stay on GitHub.** The author of Dino-Dash and Moss-And-Wool works on GitHub (John's decision, 2026-12-29), and our runners build them:
  1. `github-mirror` also copies `PULL_REPOS` (`workloads/github-mirror/cronjob.yaml`) from GitHub to private Forgejo repos of the same name, as the bot `mirror-bot` (Secret `forgejo-mirror-bot`). A branch deleted on GitHub stays here. Without that Secret the job skips this part.
  2. For each changed branch it starts `build.yml` in the private repo `2143-Labs/game-builds`, which runs `nix build` on the copy and pushes `sha-<commit>` tags to zot. For `master` (prod) and `dev` it then updates argo.
  3. PR previews still follow the pull requests on GitHub.

  Actions must stay off on the copies, and only John pushes to `game-builds`: a workflow or script from a game, run on our runners, could read the fleet's SSH key. The Nix sandbox is what contains the games' code, so nothing else from their checkouts may run there. The author does not see build results; read them under `game-builds` → Actions.
- **Who may write.** Every runner on VM 101 is one trust zone: a job there can reach the credentials of any other job, including the fleet deploy. So nobody but John gets write access to a repo here. The exceptions are bots: `argo-ci` (argo, 2143-k8s), `flux-bot` (2143-k8s), `mirror-bot` (the two game copies, and `game-builds` without its branches) and `renovate` (argo: update branches, PRs and the dashboard issue). `renovate`'s token could also push to argo's `main`: John kept the branch rule without a push whitelist on 2026-12-27, so leave `automerge` off in `renovate.json`. Others get read access and open PRs from a fork; Forgejo holds the CI run of a fork PR until John approves it. Read the diff first, workflow files included, and use **Approve once**, never **Approve always**.
- **Actions.** GitHub Actions is disabled in all five GitHub repos except argo's `Edge probe` (`.github/workflows/edge-probe.yml`): it needs an address outside the house, runs on GitHub-hosted runners only, and is skipped on Forgejo (`if: github.server_url == 'https://github.com'`). Forgejo Actions runs the same `.github/workflows/` files on the self-hosted runners on VM 101 (dotfiles `nixos/github-configuration.nix`): `forgejo-5`..`forgejo-8` (scope user `John2143`) and `forgejo-9`..`forgejo-12` (scope org `2143-Labs`), labels `self-hosted` and `nixos` (host mode, capacity 1 each).
- **Machine access.** CI gets write access in this order of preference. (1) The job's own short-lived identity: an Authorized Integration when the target is Forgejo, a GitHub App when the target is GitHub. (2) OpenBao through the job's OIDC token, for real secrets such as registry or S3 credentials. (3) A deploy key only when neither can work, with the reason recorded in **Deploy keys**. An Authorized Integration is owned by a non-admin bot user, never by a person or an admin (an admin-owned integration could mint a permanent deploy key), and always binds repository, repository id, ref and event. Argo's table is `scripts/forgejo-ci-integrations.sh`: each job commits its integration's audience (not secret) as `AUDIENCE`, requests a token from `ACTIONS_ID_TOKEN_REQUEST_URL` with it, and clones or pushes over HTTPS with `Authorization: Bearer <jwt>`. The bot is `argo-ci`: a Pocket ID user in group `forgejo` only (**never** `forgejo-admins`, which maps to Forgejo site admin) and a Forgejo team `argoci` with code write on `2143-Labs/argo` only. To sign in as `argo-ci`, mint a one-time code (`POST /api/users/<id>/one-time-access-token` with a Pocket ID admin API key; a TTL over 15 minutes gives the 12-character code the sign-in page accepts) and open its `/lc/<code>` link in a private window, then sign in to `git.2143.me` with Pocket ID.
- **Deploying by hand.** When CI, Forgejo's token check or Pocket ID is broken, edit the image tag in argo, commit, and `git push` to `main` over SSH with a personal key; Argo CD does the rest. Authorized Integrations do not need Pocket ID to be up, only signing in to edit them does.
- **CI credentials.** No CI secret is stored in Forgejo. A job with `enable-openid-connect: true` gets an OIDC token (issuer `https://git.2143.me/api/actions`, audience `https://openbao.ts.2143.me`) and exchanges it at OpenBao auth mount `jwt-forgejo` for a 10-minute batch token; each role binds `repository`/`repository_owner` and, for production writes, `ref` and `event_name`. Mount, roles and their policies: `scripts/bao-forgejo-ci.sh`. Each repo's `scripts/ci-openbao-read.sh` does the exchange. sunspot logs in to the cloud OpenBao instead (`bao.cloud.2143.me`, namespace `t-sunspot`, mount `forgejo-actions/`, role `sunspot-site`; [cloud-argo tenancy guide](https://github.com/2143-Labs/cloud-argo/blob/main/docs/tenancy.md)).
- **zot users.** `rots4-ci` (2143-labs/rots4), `dotfiles-ci` (2143-labs/frigate-genai-*), `argo-ci` (2143-labs/odoo, btcpay, tmodloader, vpn-enroll), one user `<name>-ci` per app repo that builds here (`how-poe-sale`, `steam-lobby`, `dino-dash`, `moss-and-wool`, `balabusta`, `big-oil`, `listen-brick`, `photo-streams`; made by `scripts/zot-ci-users.sh`), and the read-only `cluster-pull` (`workloads/zot/configmap.yaml`). CI reads its password through the OpenBao role `<name>-ci-registry` (`scripts/bao-forgejo-ci.sh`). Every pod that runs a zot image lists `imagePullSecrets: [{name: registry-pull}]`.
- **Where images go.** Never ghcr.io. CI sets the tags of our own images, so list every registry path of ours in the disabled `packageRules` entry of `renovate.json`; otherwise Renovate warns that it cannot look them up. Images pulled only at home go to zot. Images that the cloud cluster or DOKS pull go to Forgejo's own registry, `git.2143.me/2143-labs/<image>`, which is public and needs no pull secret. CI logs in there with a `write:package` Authorized Integration (the `pkg` rows in `scripts/forgejo-ci-integrations.sh`): the job's token is the password, `docker login git.2143.me -u argo-ci`. The images are stored on `forgejo-data`. While the house is offline a remote node can only start images it already has, so pin a tag and use `imagePullPolicy: IfNotPresent`.
- **Deploying from CI.** A job points argo at a new image with `scripts/ci-bump.sh`: it clones argo anonymously, runs the script with the integration's `AUDIENCE`, and the script changes exactly one line per edit and pushes to `main`. Repos with a manual gate deploy from a protected `production` branch (`git push origin origin/main:production`); Forgejo has no environments. **Image tags made from the run number are `1000 + run number`**, because Forgejo's run numbers started again at 1 and GitHub had already used the low ones.
- **Deploy keys.** `dotfiles-fleet-rots4` on `2143-Labs/rots4` (read; the dotfiles flake input is `git+ssh`, private key in OpenBao `fleet-deploy` field `rots4_deploy_key`). `2143-Labs/argo` has no write deploy key: CI pushes to it through the `argo-ci` Authorized Integrations. Dotfiles pins the SSH host key with its committed `forgejo-known_hosts` (under `scripts/`, `HostKeyAlias=git.2143.me`) for its fleet workflows.
- **Argo CD** reads `https://git.2143.me/2143-Labs/argo.git` (every Application, plus `app-of-apps` and `roles` from `main.yaml`, which are applied by hand). The rots4 PR previews (`apps/rots-web-preview.yaml`) use the gitea pullRequest generator with Secret `forgejo-token` (`workloads/secrets/argocd-forgejo-token.yaml`; token `argocd-forgejo`, scope `read:repository`).

## Not set up

Mailer (no `[mailer]`), LFS. Enabling the mailer needs Stalwart SMTP credentials in OpenBao. Enabling LFS needs `LFS_JWT_SECRET` supplied the same way as the other secrets.
