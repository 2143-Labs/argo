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

## Not set up

Mailer (no `[mailer]`), LFS, Actions runners, repository mirrors. Enabling the mailer needs Stalwart SMTP credentials in OpenBao. Enabling LFS needs `LFS_JWT_SECRET` supplied the same way as the other secrets.
