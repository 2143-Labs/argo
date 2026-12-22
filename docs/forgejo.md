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

Mint `$SECRET` in Pocket ID: **OIDC Clients → Forgejo → secrets**, or `POST /api/oidc/clients/forgejo/secrets` with an admin API key, which returns it once. To replace the source, use `admin auth list`, then `admin auth delete --id <ID>`, then add it again.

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

Forgejo is the canonical forge for the platform repos; GitHub keeps a push mirror of each.

| Forgejo repo | Visibility | GitHub mirror |
|---|---|---|
| `2143-Labs/argo` (this repo) | public | `2143-Labs/argo` |
| `2143-Labs/cloud-argo` | public | `2143-Labs/cloud-argo` |
| `2143-Labs/rots4` | private | `2143-Labs/rots4` |
| `2143-Labs/sunspot` | private | `2143-Labs/sunspot` |
| `John2143/dotfiles` | public | `John2143/dotfiles` |

- **Push mirrors.** Each repo has one SSH push mirror (`sync_on_commit`, every 10 minutes, all branches) to `git@github.com:<repo>.git`, authenticated by a GitHub deploy key titled `forgejo-mirror` (write). A push mirror is `git push --mirror`: **GitHub branches and tags that Forgejo lacks are deleted, and GitHub-only commits are overwritten.** Push to Forgejo (`origin`), never to GitHub; Dependabot or Renovate branches created on GitHub disappear at the next sync. GitHub refuses a deploy key that creates or updates `.github/workflows/*` ("refusing to allow an OAuth App to create or update workflow … without `workflow` scope"), so a commit that touches a workflow file stalls the mirror (`last_error` on `GET /api/v1/repos/<repo>/push_mirrors`) until it reaches GitHub another way, e.g. `git push github <sha>:refs/heads/main` with a user key.
- **Adding a repo to this table.** A Forgejo repo needs a GitHub mirror only when something still reads it from GitHub (sunspot: the cloud image-bumper reads its `build-*` tags there). A repo that lives only on Forgejo needs none. Neither `fj` nor the `mcp__forgejo_*` tools (forgejo-mcp 3.7.1) can manage push mirrors, so step 4 is the web UI or the API with a Forgejo token that has `write:repository`; everything else an agent can do.
  1. Create the empty repo on Forgejo (`mcp__forgejo_create_repo`), and copy everything from GitHub: `git clone --bare git@github.com:<repo>.git`, then `git push ssh://git@git.2143.me/<repo>.git 'refs/heads/*:refs/heads/*' 'refs/tags/*:refs/tags/*'`.
  2. Point the checkouts at Forgejo (`git remote set-url origin ssh://git@git.2143.me/<repo>.git`) and tell every agent working in the repo. Anything pushed to GitHub from here on is deleted by the first sync.
  3. Guard, immediately before step 4: `git ls-remote` of `refs/heads/main` on both sides prints the same sha, and pushing a fresh bare clone of GitHub to Forgejo again prints `Everything up-to-date`.
  4. Create the mirror. UI: repo **Settings → Mirror settings → Push mirror**, remote `git@github.com:<repo>.git`, **Use SSH authentication**, **Sync when commits are pushed**, interval `10m0s`, empty branch filter, **Add**, then **Copy public key**. API: `curl -X POST -H "Authorization: token $FJ_TOKEN" -H 'Content-Type: application/json' https://git.2143.me/api/v1/repos/<repo>/push_mirrors -d '{"remote_address":"git@github.com:<repo>.git","use_ssh":true,"sync_on_commit":true,"interval":"10m0s"}'`; the response's `public_key` is the key.
  5. `gh repo deploy-key add <keyfile> --repo <repo> --title forgejo-mirror --allow-write` (or `gh api -X POST repos/<repo>/keys -f title=forgejo-mirror -f key='<key>' -F read_only=false`).
  6. Sync: **Synchronize now** in the UI, or `curl -X POST -H "Authorization: token $FJ_TOKEN" https://git.2143.me/api/v1/repos/<repo>/push_mirrors-sync` (the first call has returned HTTP 500 once; repeat it). Done when a ref that exists only on Forgejo shows up in `git ls-remote git@github.com:<repo>.git`, and `last_error` on `GET …/push_mirrors` is empty.
  7. Disable GitHub Actions on the GitHub repo (`gh api -X PUT repos/<repo>/actions/permissions -F enabled=false`) and add the repo to the table above.
- **Actions.** GitHub Actions is disabled in all five GitHub repos except argo's `Edge probe` (`.github/workflows/edge-probe.yml`): it needs an address outside the house, runs on GitHub-hosted runners only, and is skipped on Forgejo (`if: github.server_url == 'https://github.com'`). Forgejo Actions runs the same `.github/workflows/` files on the self-hosted runners on VM 101 (dotfiles `nixos/github-configuration.nix`): `forgejo-5`..`forgejo-8` (scope user `John2143`) and `forgejo-9`..`forgejo-12` (scope org `2143-Labs`), labels `self-hosted` and `nixos` (host mode, capacity 1 each).
- **Machine access.** CI gets write access in this order of preference. (1) The job's own short-lived identity: an Authorized Integration when the target is Forgejo, a GitHub App when the target is GitHub. (2) OpenBao through the job's OIDC token, for real secrets such as registry or S3 credentials. (3) A deploy key only when neither can work, with the reason recorded in **Deploy keys**. An Authorized Integration is owned by a non-admin bot user, never by a person or an admin (an admin-owned integration could mint a permanent deploy key), and always binds repository, repository id, ref and event. Argo's table is `scripts/forgejo-ci-integrations.sh`: each job commits its integration's audience (not secret) as `AUDIENCE`, requests a token from `ACTIONS_ID_TOKEN_REQUEST_URL` with it, and clones or pushes over HTTPS with `Authorization: Bearer <jwt>`. The bot is `argo-ci`: a Pocket ID user in group `forgejo` only (**never** `forgejo-admins`, which maps to Forgejo site admin) and a Forgejo team `argoci` with code write on `2143-Labs/argo` only. To sign in as `argo-ci`, mint a one-time code (`POST /api/users/<id>/one-time-access-token` with a Pocket ID admin API key; a TTL over 15 minutes gives the 12-character code the sign-in page accepts) and open its `/lc/<code>` link in a private window, then sign in to `git.2143.me` with Pocket ID.
- **Deploying by hand.** When CI, Forgejo's token check or Pocket ID is broken, edit the image tag in argo, commit, and `git push` to `main` over SSH with a personal key; Argo CD does the rest. Authorized Integrations do not need Pocket ID to be up, only signing in to edit them does.
- **CI credentials.** No CI secret is stored in Forgejo. A job with `enable-openid-connect: true` gets an OIDC token (issuer `https://git.2143.me/api/actions`, audience `https://openbao.ts.2143.me`) and exchanges it at OpenBao auth mount `jwt-forgejo` for a 10-minute batch token; each role binds `repository`/`repository_owner` and, for production writes, `ref` and `event_name`. Mount, roles and their policies: `scripts/bao-forgejo-ci.sh`. Each repo's `scripts/ci-openbao-read.sh` does the exchange. sunspot logs in to the cloud OpenBao instead (`bao.cloud.2143.me`, namespace `t-sunspot`, mount `forgejo-actions/`, role `sunspot-site`; [cloud-argo tenancy guide](https://github.com/2143-Labs/cloud-argo/blob/main/docs/tenancy.md)).
- **zot users.** `rots4-ci` (2143-labs/rots4), `dotfiles-ci` (2143-labs/frigate-genai-*), `argo-ci` (2143-labs/odoo, tmodloader, vpn-enroll), and the read-only `cluster-pull` (`workloads/zot/configmap.yaml`). Every pod that runs a zot image lists `imagePullSecrets: [{name: registry-pull}]`.
- **Deploy keys.** `dotfiles-fleet-rots4` on `2143-Labs/rots4` (read; the dotfiles flake input is `git+ssh`, private key in OpenBao `fleet-patch` field `rots4_deploy_key`), and on GitHub `forgejo-mirror` on each mirrored repo (write; Forgejo's push mirror stores an SSH key or password). `rots4-ci-argo` and `dotfiles-ci-argo` on `2143-Labs/argo` (write; private keys in OpenBao under the same names) are being removed: CI pushes to argo through the `argo-ci` Authorized Integrations instead. CI in rots4 and dotfiles pins the SSH host key with their committed `forgejo-known_hosts` (under `scripts/`, `HostKeyAlias=git.2143.me`).
- **Argo CD** reads `https://git.2143.me/2143-Labs/argo.git` (every Application, plus `app-of-apps` and `roles` from `main.yaml`, which are applied by hand). The rots4 PR previews (`apps/rots-web-preview.yaml`) use the gitea pullRequest generator with Secret `forgejo-token` (`workloads/secrets/argocd-forgejo-token.yaml`; token `argocd-forgejo`, scope `read:repository`).

## Not set up

Mailer (no `[mailer]`), LFS. Enabling the mailer needs Stalwart SMTP credentials in OpenBao. Enabling LFS needs `LFS_JWT_SECRET` supplied the same way as the other secrets.
