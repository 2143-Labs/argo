# Argo CD: GitHub push webhook, signed with a secret from OpenBao

**Date:** 2026-09-29
**Updated:** 2026-12-31. Forgejo is now the primary remote, so argo's pushes come from Forgejo hook `1` on `2143-Labs/argo`. GitHub hook `662488712` is deleted. Sections that describe the GitHub hook's history are kept as written.
**Status:** implemented and **verified**. A push to `main` now reaches Argo CD within about a second. Deliveries are HMAC-signed. Both argocd-server and argocd-applicationset-controller reject unsigned or forged requests.
**Scope:**
- Forgejo hook `1` on `2143-Labs/argo` (replaced GitHub hook `662488712`).
- GitHub hook `663721590` on `2143-Labs/steam-lobby`.
- OpenBao entry `consumers/data/john2143-com/argocd/webhook-github`.
- `workloads/secrets/argocd-webhook-github.yaml`.
- `Secret/argocd/argocd-secret`, which gains the keys `webhook.github.secret` and `webhook.gogs.secret` (same value).

## What it does

1. On a push to `main` of `2143-Labs/argo`, Forgejo POSTs to `https://argo-webhook.john2143.com/api/webhook`.
   - The name resolves to a LAN address for Forgejo, so `[webhook] ALLOWED_HOST_LIST` in `workloads/forgejo/configmap.yaml` must list it.
   - The route is HTTPRoute `argocd-webhook` in `workloads/argocd/ingress.yaml`, pointing at `argocd-server:80`.
   - The route has **no filters, on purpose**: a CrowdSec ban or rate limit must never block a delivery.
2. argocd-server checks the `X-Gogs-Signature` HMAC (Forgejo sends `X-Gogs-*` headers) against `webhook.gogs.secret` in `argocd-secret`. It then refreshes every Application whose source is `https://git.2143.me/2143-Labs/argo` at `HEAD`, since a push to the default branch `main` counts as `touchedHead: true`.
   - That was 115 Applications on 2026-12-31.
   - None of them sets `argocd.argoproj.io/manifest-generate-paths`, so every push refreshes all of them. That is the same load the poll already caused.
3. Auto-sync applies the change. Polling (`timeout.reconciliation`, default 180 s) is unchanged and stays as the fallback when a delivery is lost.

Measured on the push of `9c09579`, through the GitHub hook:
- Pushed at 18:17:08Z.
- GitHub delivery `push 200` at 18:17:09Z.
- The `secrets` app was `Synced` at `9c09579` by 18:17:10Z.

Before this change, the same measurement was about 114 s (`27bad5f`: pushed 21:40:59Z, auto-synced 21:42:53Z). That was pure polling.

## Why it was broken until 2026-09-29

- Hook `662488712` had existed since 2026-08-07 with `content_type: form`.
- Argo CD parses only JSON, so every delivery returned 400. The argocd-server log showed `Webhook processing failed: invalid character 'p' looking for beginning of value`, and GitHub's response body showed `Webhook processing failed`.
- It was **never a router problem**. The HTTPRoute, the gateway listener and DNS had worked end to end the whole time.
- The earlier note in `2026-08-09-ingress-hardening.md` said otherwise and has been corrected.

The fix switched the hook to `content_type: json` and added a secret on both sides.

## Where the secret lives

| Where | What |
|---|---|
| OpenBao | `consumers/data/john2143-com/argocd/webhook-github`, key `secret` (64 hex chars) |
| ExternalSecret | `argocd/webhook-github` (`workloads/secrets/argocd-webhook-github.yaml`, owned by the `secrets` Application) |
| Kubernetes | `Secret/argocd/argocd-secret`, keys `webhook.github.secret` and `webhook.gogs.secret` |
| Forgejo | Secret of hook `1` on `2143-Labs/argo` |
| GitHub | `config.secret` on hook `663721590` (steam-lobby); write-only, GitHub shows it masked |

The vault key is `secret`. The ExternalSecret maps it onto the two dotted Argo key names explicitly through `data[].remoteRef.property`. It does not use `dataFrom.extract`, so anything added to the vault entry later can never land in `argocd-secret`.

The ExternalSecret is **`creationPolicy: Merge`**, unlike every other file in `workloads/secrets/`, which use `Owner`:
- argocd-core (`bootstrap/argocd/install.yaml`) creates `argocd-secret`, and it holds Argo CD's own keys: `admin.password`, `admin.passwordMtime`, `server.secretkey`, `tls.crt`/`tls.key` and `oidc.au.clientSecret`.
- `Owner` would replace the whole Secret and destroy those keys.
- `Merge` adds the two keys and never creates the Secret. If `argocd-secret` is missing, the ExternalSecret reports `SecretMissing` and does nothing.

`target.template` (`engineVersion: v2`, `mergePolicy: Merge`, no templates) is **required**:
- When `target.template` is nil, ESO copies the ExternalSecret's own labels and annotations onto the target Secret. You can see this on any Owner-rendered Secret here: it carries the ExternalSecret's `argocd.argoproj.io/tracking-id`.
- On `argocd-secret` that copy would overwrite argocd-core's tracking-id (`argocd-core:/Secret:argocd/argocd-secret`).
- Setting the template turns the copy off. Provider data still passes through untouched.

ESO does add its own `reconcile.external-secrets.io/managed=true` label and `reconcile.external-secrets.io/data-hash` annotation to `argocd-secret`. argocd-core stayed `Synced` after the merge (its `ignoreDifferences` in `apps/argocd-core.yaml` already covers `/data`). If it ever reports OutOfSync on those two fields, add them to that same `ignoreDifferences` entry as `jqPathExpressions`.

Verified after the merge:
- `argocd-secret` holds exactly the 7 previous keys plus `webhook.github.secret`.
- The tracking-id is unchanged.
- `argocd-core` and `secrets` are both `Synced/Healthy`.

## Consumers of the same key

| Component | Hook | Picks up a new value |
|---|---|---|
| argocd-server | Forgejo hook `1` on `2143-Labs/argo` (`push`) → `argo-webhook.john2143.com/api/webhook` | Within seconds. `watchSettings` notices the change and logs `github secret modified. restarting` (an in-process restart, not a pod restart) |
| argocd-applicationset-controller | GitHub hook `663721590` on `2143-Labs/steam-lobby` (`pull_request`) → `applicationset-webhook.john2143.com/api/webhook` | **Only at startup.** It reads the settings once in `NewWebhookHandler` |

The applicationset-controller was restarted at 2026-09-29 18:33Z (`kubectl -n argocd rollout restart deploy/argocd-applicationset-controller`) so that it loaded the new key. Until then it had been running since 2026-09-17, before the key existed, and accepted unsigned events. Results after the restart:
- A ping from GitHub on `663721590` returned `200`.
- A forged signature returned `400`, logged as `Webhook processing failed: HMAC verification failed`.
- A missing signature header returned `400`, logged as `missing X-Hub-Signature-256 Header`.
- All three ApplicationSets (`friend-sites`, `steam-lobby-preview`, `vpn-endpoints`) stayed `ErrorOccurred=False` / `ResourcesUpToDate=True`.

The ping sent before the restart also returned `200`. That was expected, since GitHub was already signing with the same secret.

## Rotation

The order matters. Setting the secret on the hooks before Argo means a mismatch only costs webhook-driven refreshes, and polling covers those. Commands are fish, run from the repo root. `bao` and `openssl` are not on PATH.

```fish
umask 077
od -An -vtx1 -N32 /dev/urandom | tr -d ' \n' > /dev/shm/argo-webhook-secret
test (wc -c < /dev/shm/argo-webhook-secret | string trim) = 64; and echo LEN_OK
jq -n --rawfile s /dev/shm/argo-webhook-secret '{secret: $s}' > /dev/shm/argo-webhook-bao.json
jq -n --rawfile s /dev/shm/argo-webhook-secret '{content_type: "json", secret: $s}' > /dev/shm/argo-webhook-gh.json

# 1. OpenBao. Use -mount=consumers with NO data/ prefix.
BAO_ADDR=https://openbao.ts.2143.me nix run nixpkgs#openbao -- kv put -mount=consumers john2143-com/argocd/webhook-github @/dev/shm/argo-webhook-bao.json

# 2. The Forgejo hook: copy the value, then paste it into Secret at
#    https://git.2143.me/2143-Labs/argo/settings/hooks/1 and save.
wl-copy < /dev/shm/argo-webhook-secret   # after saving: wl-copy --clear
#    The GitHub hook (steam-lobby).
gh api -X PATCH repos/2143-Labs/steam-lobby/hooks/663721590/config --input /dev/shm/argo-webhook-gh.json --jq '{content_type, url}'

# 3. Render now instead of waiting up to refreshInterval (10m). This is an operator action.
kubectl -n argocd annotate externalsecret webhook-github force-sync=(date +%s) --overwrite

# 4. The applicationset controller only reads the secret at startup.
kubectl -n argocd rollout restart deploy/argocd-applicationset-controller

shred -u /dev/shm/argo-webhook-secret /dev/shm/argo-webhook-bao.json /dev/shm/argo-webhook-gh.json
```

Between step 2 and step 3, argo deliveries return 400 with `HMAC verification failed`, and Argo falls back to polling. This is harmless.

Never read the value back from OpenBao, Forgejo, GitHub or Kubernetes to "check" it. List key names only.

## Verify

```fish
# Recent deliveries (expect 200) and the "Test delivery" button, which sends a push event of the latest commit:
# https://git.2143.me/2143-Labs/argo/settings/hooks/1

# argocd-server: expect "Received push event … touchedHead: true" plus N x "refreshing app from webhook".
# Always filter these logs: unfiltered argocd-server output includes OIDC login lines.
kubectl -n argocd logs deploy/argocd-server --since=5m | jq -Rr 'fromjson? | select(.msg | test("Received push event|refreshing app from webhook|Webhook processing failed|HMAC")) | .msg' | string replace -r 'refreshing app from webhook.*' 'refreshing app from webhook' | sort | uniq -c

# Enforcement: a forged signature must be rejected with 400.
curl -sS -o /dev/null -w '%{http_code}\n' -X POST https://argo-webhook.john2143.com/api/webhook \
  -H 'Content-Type: application/json' -H 'X-Gogs-Event: push' \
  -H 'X-Gogs-Signature: 0000000000000000000000000000000000000000000000000000000000000000' \
  --data '{}'

# applicationset-controller (steam-lobby PR hook): expect ping 200, then a forged ping rejected with 400,
# logged as "Webhook processing failed: HMAC verification failed".
# Keep the curl on one line: a line-wrapped paste drops the signature header, and the test then fails
# with "missing X-Hub-Signature-256 Header" instead of exercising the HMAC check.
gh api -X POST repos/2143-Labs/steam-lobby/hooks/663721590/pings
gh api "repos/2143-Labs/steam-lobby/hooks/663721590/deliveries?per_page=1" --jq '.[0] | [.delivered_at, .event, .status_code] | @tsv'
curl -sS -o /dev/null -w '%{http_code}\n' -X POST https://applicationset-webhook.john2143.com/api/webhook -H 'Content-Type: application/json' -H 'X-GitHub-Event: ping' -H 'X-Hub-Signature-256: sha256=0000000000000000000000000000000000000000000000000000000000000000' --data '{}'
kubectl -n argocd logs deploy/argocd-applicationset-controller --since=5m | jq -Rr 'fromjson? | select(.msg | test("(?i)webhook|HMAC")) | .msg'

# The ExternalSecret and the key (names only).
kubectl -n argocd get externalsecret webhook-github
kubectl -n argocd get secret argocd-secret -o go-template='{{range $k, $v := .data}}{{$k}}{{"\n"}}{{end}}'
```

Results on 2026-09-29:

| Test | argocd-server | applicationset-controller (after the 18:33Z restart) |
|---|---|---|
| Signed delivery from GitHub | `push 200` | `ping 200` |
| Forged signature | `400`, `HMAC verification failed` | `400`, `HMAC verification failed` |
| Missing signature header | `400`, `missing X-Hub-Signature-256 Header` | `400`, `missing X-Hub-Signature-256 Header` |

## Gotchas

- **The content type must be `json`.** A `form` hook fails every delivery with 400. Argo does not accept form-encoded bodies.
- **Never switch the ExternalSecret to `Owner`**, and never drop `target.template`. See above.
- **Once argocd-server has a secret, unsigned deliveries are rejected.** Any new hook pointing at either webhook host must be given the same secret.
- **Leftover key:** `argocd-secret` still holds `applicationset.webhook.github.secret`, written earlier by a `kubectl patch`. Argo CD v3.5.2 never reads that key; the applicationset controller uses `webhook.github.secret` as well. It is harmless. Removing it takes an imperative patch, which is left to the owner.
