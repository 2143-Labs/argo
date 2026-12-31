# Games tracker: ArgoCD status scrape, tracker label, PR tokens

The games page on `status.john2143.com` (`games.html`) shows one card per
2143-Labs game with its environments, replicas, ROTS fleet size and every open
PR with its preview environment. This repository supplies these inputs:
ArgoCD sync/health metrics, the kube-state-metrics scrape behind the replica and
namespace counts, the label that marks an Application as a game, and the
read-only GitHub and Forgejo tokens the gallery's chart renders. The game list,
the feed producer and the page all live in **2143-Labs/status**.

## 1. Metrics in Mimir: ArgoCD status and replica counts

`workloads/alloy/values-prod.yaml` scrapes `argocd-metrics.argocd.svc:8082`
every 3 s as job `argocd`, then keeps only `argocd_app_info` before remote
write. That single metric carries `name`, `sync_status` and `health_status` per
Application (134 series today). The controller's Service admits ingress from
every namespace (`argocd-application-controller-network-policy`), and Alloy
clusters — one peer wins the target hash — so it is reachable from any node.

Everything else the controller exports is dropped on purpose: per-Application
histograms for 130+ Applications would add thousands of series for a page that
needs three labels. The `keep` rule bounds the job at roughly one series per
Application.

```fish
# count(argocd_app_info) should track the Application count
curl -sG http://192.168.6.23:8080/prometheus/api/v1/query \
  --data-urlencode 'query=count(argocd_app_info)'
kubectl get applications -n argocd --no-headers | wc -l
```

If a card's sync/health stays blank, the metric is missing — the feed treats it
as advisory and falls back to replica-derived state, so nothing breaks. Check
the job in Grafana (`{job="argocd"}`) before touching the feed.

Validate the Alloy config before pushing a change to it. A rejected config keeps
the previous one running, so the cluster still looks healthy (`Synced`) and only
the Alloy logs say otherwise:

```fish
yq -r '.alloy.configMap.content' workloads/alloy/values-prod.yaml > /tmp/alloy.alloy
nix run nixpkgs#grafana-alloy -- validate /tmp/alloy.alloy
```

`validate` parses and decodes the file but does not build the components, so
per-argument constraints pass it. The one that bites: Prometheus rejects
`scrape_timeout` > `scrape_interval`, and Alloy's default timeout is 10 s — a
`scrape_interval = "3s"` alone fails the reload with `scrape_timeout (10s)
greater than scrape_interval (3s)`. Check every scrape block:

```fish
python3 - /tmp/alloy.alloy <<'EOF'
import re, sys
src = open(sys.argv[1]).read()
for name, body in re.findall(r'prometheus\.scrape\s+"([^"]+)"\s*\{(.*?)\n\s*\}', src, re.S):
    def dur(key, default):
        m = re.search(rf'{key}\s*=\s*"(\d+)s"', body)
        return int(m.group(1)) if m else default
    interval, timeout = dur("scrape_interval", 60), dur("scrape_timeout", 10)
    print(f"{name:16s} {interval:>3}s / {timeout:>3}s", "" if timeout <= interval else "<-- invalid")
EOF

# after the sync: the only place a rejected config is visible
kubectl -n observability logs -l app.kubernetes.io/name=alloy --tail=50 \
  | grep -i 'failed to evaluate\|failed to reload'
```

### Replica counts: the filtered exporter and the 3 s scrape

Replicas and preview namespaces reach the page in ~3 s, which the 30 s full
gather cannot support — it covers 27 resource types and returns ~4.1 MB. So
`workloads/kube-state-metrics-fast/` runs a second kube-state-metrics restricted
to `--resources=deployments,statefulsets,namespaces` (2,920 samples / 336 KB per
gather, ~7m CPU), Alloy scrapes it every 3 s in `prometheus.scrape "ksm_fast"`,
and the 30 s scrape drops those families in `prometheus.relabel "ksm_slow"`. No
series is reported by both jobs; the fast job keeps `job_name =
"kube-state-metrics"` so every existing query and dashboard still matches.

Both exporters run two replicas, and Alloy scrapes each one through its Service
rather than by pod discovery. That is load-bearing: every replica exports the
whole cluster, so scraping the pods would write each series twice.

```fish
# age of the newest deployment sample in seconds: <= ~4 when the fast path is live
curl -sG http://192.168.6.23:8080/prometheus/api/v1/query \
  --data-urlencode 'query=time() - timestamp(kube_deployment_spec_replicas)' \
  | jq -r '.data.result[0].value[1]'
```

## 2. The `2143.me/tracker: game` label

Carried by the eight game Applications and by the five preview ApplicationSets'
`.spec.template.metadata.labels` (so each generated preview Application inherits
it):

| kind | files in `apps/` |
|---|---|
| prod | `dino-dash.yaml`, `moss-and-wool.yaml`, `how-poe-sale.yaml`, `rots-web.yaml`, `steam-lobby.yaml` |
| dev | `dino-dash-dev.yaml`, `moss-and-wool-dev.yaml`, `rots-qa.yaml` |
| preview ApplicationSets | `dino-dash-preview.yaml`, `moss-and-wool-preview.yaml`, `how-poe-sale-preview.yaml`, `rots-web-preview.yaml`, `steam-lobby-preview.yaml` |

```fish
kubectl get applications -n argocd -l 2143.me/tracker=game
```

That lists the labelled Applications now — one per preview that has an open PR.

**It is not `edge.2143.me/class: game`.** That tag is functional: it promises the
Application's chart depends on `helm_modules/game-edge`, which puts Anubis in
front of every route, and `scripts/validate-game-edge.sh` fails CI when a tagged
Application lacks that dependency (or has it untagged). `steam-lobby` cannot join:
its lobby API is called by native game clients rather than a browser, and an
Anubis challenge in front of it would break them. The tracker label is inert —
nothing consumes it but operators; the feed's game list is `GAMES` in the status
repo's `games_snapshot.py`.

## 3. Tokens for the PR column

Each `GAMES` entry reads its PRs from GitHub, or from Forgejo (`git.2143.me`)
when it says `"source": "forgejo"`. Dino-Dash and Moss-And-Wool stay on GitHub
(John, 2026-12-31), so the feed needs both; every other game repo is on Forgejo.
Each source has its own token:

| source | parameter in `apps/status-design.yaml` | OpenBao key (`consumers`) | ExternalSecret and Secret |
|---|---|---|---|
| GitHub | `games.githubKey` | `john2143-com/status-design/github-pr-reader` | `status-github` |
| Forgejo | `games.forgejoKey` | `john2143-com/status-design/forgejo-pr-reader` | `status-forgejo` |

### GitHub

Fine-grained PAT, created at `github.com/settings/personal-access-tokens/new`:

- Resource owner **2143-Labs**; if the org requires approval, approve it under
  Org settings → Personal access tokens → Pending requests. Until then the API
  answers 403 and the page reports PRs as unavailable.
- Repository access: only `Dino-Dash` and `Moss-And-Wool`. (The token created in
  November 2026 also covers `rots4`, `how.poe.sale` and `steam-lobby`, which the
  feed no longer reads from GitHub; leave them out at the next rotation.)
- Permissions: **Metadata: read**, **Pull requests: read**. One-year expiry.

Store it, typing the value at the prompt (never on argv):

```fish
bao kv put -mount=consumers john2143-com/status-design/github-pr-reader token=-
```

The `-mount=` form matters: `bao kv put consumers/data/...` writes one level too
deep and ESO never finds it (see `adding-a-secret.md` §2).

### Forgejo

An access token with scope `read:repository`, named `status-games`. This creates
it and stores it without printing it:

```fish
ssh closet.local "kubectl -n default exec deploy/forgejo -c forgejo -- forgejo --config /run/forgejo/app.ini admin user generate-access-token --username john2143 --token-name status-games --scopes read:repository --raw" \
  | tr -d '\r\n' | bao kv put -mount=consumers john2143-com/status-design/forgejo-pr-reader token=-
```

Forgejo refuses a second token with the same name: when rotating, delete the old
`status-games` token first (user settings → Applications) or pick a new name.

### How they reach the pod

The two parameters in `apps/status-design.yaml` are what wire these vault keys to
the gallery. The `ExternalSecret`s ship with the gallery's own chart,
`2143-Labs/status` `templates/github-token.yaml` and `templates/forgejo-token.yaml`,
each rendered in `status-design` only when its parameter is set — so no
`status-pr-<N>` preview gets a token, and two Applications never fight over one
object. A key must exist before its parameter merges; otherwise the ExternalSecret
sits in `SecretSyncedError` and the page shows PRs unavailable.

**Rotation** (GitHub emails the owner a week before expiry): repeat the steps for
that source, then wait up to an hour for `refreshInterval: 1h`, or force it:

```fish
kubectl -n status-design annotate externalsecret status-github force-sync=$(date +%s) --overwrite
kubectl -n status-design annotate externalsecret status-forgejo force-sync=$(date +%s) --overwrite
```

The `games` container re-reads the token files on every run, so no restart is
needed.

## 4. Troubleshooting

- **No PRs, page says unavailable.** `prs.ok` is false in
  `curl -s https://status.john2143.com/games-live.json | jq .prs` — it carries the
  reason (`no token`, `github: no token`, `forgejo: no token`, or
  `<repo>: 401/403/404`). One failing source hides the PR list on every card. A 403
  across all GitHub repos is almost always the pending org approval.
- **Replica counts frozen or blank.** The fast exporter is the only source for
  `kube_deployment_*`, `kube_statefulset_*` and `kube_namespace_*`, so a stopped
  pod reads as no data rather than as stale values. In order:
  `kubectl -n kube-state-metrics-fast get pods`, the age query above, and
  `kubectl -n observability logs -l app.kubernetes.io/name=alloy --tail=50 | grep ksm_fast`.
- **Feed not advancing.** `kubectl -n status-design logs deploy/status-design -c games`
  shows only failures; a Mimir outage makes the producer exit 2 and the sidecar
  keeps the last good file.
- **Secret not rendering.**
  `kubectl -n status-design get externalsecret status-github -o jsonpath='{.status.conditions[?(@.type=="Ready")].reason}'`
  should print `SecretSynced`; the same for `status-forgejo`. If ESO reports
  `permission denied`, move the key under `john2143-com/default/` (for example
  `john2143-com/default/status-github-pr-reader`) and change the parameter to match.

## 5. Adding a game

Not here. Add an entry to `GAMES` in 2143-Labs/status's `games_snapshot.py` and
the same id to `designs/games-sample.json`. Add its Application(s) to this
repository with whatever edge gating it needs, tag it
`2143.me/tracker: game` if it is a game. To show PRs, either add the repo to the
GitHub PAT's repository list, or set `"source": "forgejo"` on its `GAMES` entry if
its PRs live on Forgejo.
