# Penpot (penpot.john2143.com)

Self-hosted Penpot from the upstream chart (`https://helm.penpot.app`, chart `penpot`, pinned in `apps/penpot.yaml`; Renovate bumps it). The chart bundles neither Postgres nor Redis, so the stack is:

- `apps/penpot.yaml` — frontend, backend, exporter, admin console, MCP server. All values are inline there.
- `apps/penpot-db.yaml` → `workloads/penpot-db/` — CNPG `penpot-db`, 2 instances (`big`, `closet`), 20Gi + 8Gi WAL, WAL archive and a daily base backup offsite (barman-cloud, same shape as `temporal-db`).
- `apps/penpot-redis.yaml` → `workloads/penpot-redis/` — cache and WebSocket coordination, no persistence.
- Route: `workloads/gateway/templates/penpot-route.yaml` (uploads tier: `uploads-rate-limit`, `uploads-inflight-limit`, `crowdsec-bouncer-noappsec`; asserted in `policies/edge.yaml`). It lives in the gateway chart, not the Penpot chart, because CI only renders local charts.
- Assets: SeaweedFS bucket `penpot-assets`, identity `penpot` in `scripts/seaweedfs-rotate.py`, rendered into `default/penpot-s3`. No assets PVC. Offsite via the NAS `offsite-seaweedfs` job ([offsite data](offsite-data.md)).
- OpenBao, mount `consumers`: `john2143-com/default/penpot-secrets` (`apiSecretKey`, `oidcClientSecret`, `smtpUsername`, `smtpPassword`), `john2143-com/default/penpot-db-password` (`username`, `password`), `john2143-com/default/penpot-s3` (written by the rotate script).

## Login and mail

- **SSO only.** Flags disable password login and self-registration; OIDC registration creates the profile. Pocket ID client `Penpot` (`https://au.2143.me`), callback `https://penpot.john2143.com/api/auth/oidc/callback`, `client_secret_post`. Who may sign in is decided by that client's group restriction in Pocket ID, not by Penpot. Decided 2026-12-06: the client stays open to **All Users** of Pocket ID; any Pocket ID account may create a Penpot profile.
- **Lockout recovery:** add `enable-login-with-password enable-prepl-server` to `config.flags`, then `kubectl -n default exec deploy/penpot-backend -- python3 manage.py create-profile`. Remove the flags afterwards.
- **Mail** goes through Stalwart submission, `stalwart-stalwart.stalwart.svc:587` (STARTTLS), as account `penpot@m.2143.me`. Stalwart rejects a sender that differs from the authenticated account. The password is a Stalwart app password on that account.

## Why the values look the way they do

Each of these broke something during the first deploy (2026-12-06):

- **S3 endpoint is the full `…svc.cluster.local` name.** The frontend nginx serves `/assets/by-id/` by proxying the backend's presigned S3 URL through `resolver 10.43.0.10`, and nginx resolvers ignore resolv.conf search domains. A short name 502s every asset.
- **The route removes `X-Forwarded-Host` and `X-Forwarded-Port`.** nginx forwards the browser's headers to S3, and SeaweedFS verifies SigV4 against `X-Forwarded-Host/Port` when present — so every asset 403'd with `SignatureDoesNotMatch`. Penpot builds its URLs from `publicUri` and does not need them.
- **`PENPOT_SSRF_ALLOWED_HOSTS=au.2143.me`.** Split-horizon DNS answers `au.2143.me` with the internal LB (`192.168.6.6`), and Penpot's SSRF guard blocks private targets, so OIDC discovery failed. Only the issuer host is allowlisted.
- **Backend `JAVA_TOOL_OPTIONS=-XX:-EnableDynamicAgentLoading`.** Beyla/OBI used to attach a Java agent to every JVM on its nodes; with it attached the backend sat at its CPU limit for the whole startup probe and was killed twice. Beyla was removed on 2026-12-20 ([app telemetry](app-telemetry.md)), so nothing attaches an agent any more. The flag stays as a guard against dynamic agents.
- **`PENPOT_MCP_AUTH_URI` is set before Penpot can serve it.** OAuth for MCP ships in 2.20.0 (backend `/api/mcp/oauth`, frontend consent page, MCP `WWW-Authenticate` challenge). The 2.19.5 MCP server never reads the variable, so it is inert until the chart moves to 2.20 — see *MCP* below.
- **`internalResolver: 10.43.0.10`** — kube-dns is dual-stack; nginx needs a v4 resolver.

## MCP

The MCP server runs in multi-user mode. Until the chart ships Penpot 2.20, a client authenticates with the per-user MCP key from Penpot (**MCP → Connect** in a file):

```
https://penpot.john2143.com/mcp/stream?userToken=<key>
```

Percent-encode the key if it contains `+`, `/` or `=`. Design access also needs the file open in **one** browser tab connected via **MCP → Connect**: the server allows one plugin connection per token, and a second tab's connection is rejected and drops the first. Regenerating the key disconnects every client using the old one.

### Switching to OAuth (Penpot 2.20)

`PENPOT_MCP_AUTH_URI` is already set, so the chart bump is the whole server-side change. Renovate holds minor chart bumps for approval on the Dependency Dashboard; once the 2.20 chart's PR exists:

1. Before merging, take an on-demand backup (admin kubeconfig) and wait for `phase: completed` — 2.20's migrations run at boot and have no downgrade, so going back to 2.19 means restoring it:
   ```
   kubectl -n default create -f - <<'EOF'
   apiVersion: postgresql.cnpg.io/v1
   kind: Backup
   metadata: {generateName: penpot-db-pre-2-20-}
   spec: {cluster: {name: penpot-db}, method: plugin, pluginConfiguration: {name: barman-cloud.cloudnative-pg.io}}
   EOF
   ```
2. Check `curl -s https://penpot.john2143.com/.well-known/oauth-authorization-server/api/mcp/oauth` returns JSON naming the `authorize`, `token` and `register` endpoints, and that `POST /mcp/stream` without a token answers 401 with a `WWW-Authenticate` header carrying `resource_metadata`.
3. Point each client at `https://penpot.john2143.com/mcp/stream` (no `userToken`). The client registers itself, opens the Penpot consent page in the browser, and stores the token it gets back.
4. Revoke the old MCP key in Penpot (Your account → Access tokens) once no client uses `?userToken=`.

## Operating

- Admin console (`penpot-admin-console`, port 3000) has no route; reach it with `kubectl -n default port-forward svc/penpot-admin-console 3000:3000`.
- Health: `kubectl -n argocd get app penpot penpot-db penpot-redis`; `curl -s -o /dev/null -w '%{http_code}\n' https://penpot.john2143.com/readyz`.
- An asset problem shows up as non-200 `GET /assets/by-id/…` lines in `kubectl -n default logs deploy/penpot-frontend`; the code after `us=307 :` is SeaweedFS's answer.
