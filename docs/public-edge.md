# Public edge: gating routes on `shared-gateway`

Every HTTPRoute rule on `shared-gateway` carries exactly one of these gates. CI (`scripts/validate-route-gates.sh`) enforces it.

| Hostname | Gate (ExtensionRef filters, in this order) | Example |
|---|---|---|
| `*.ts.2143.me` (LAN + tailnet only) | `lan-only` | `workloads/immich/ingress.yaml` |
| Public, class A — browser and login surfaces | `public-rate-limit`, `public-inflight-limit`, `crowdsec-bouncer` | `workloads/gateway/templates/grafana-route.yaml` |
| Public, class B — machine, API and bulk bodies (S3, LLM prompts, webhooks that are not GitHub's, upload APIs, JSON APIs) | `public-rate-limit`, `public-inflight-limit`, `crowdsec-bouncer-noappsec` | `workloads/llm-proxy/httproute.yaml`, `workloads/big-oil/httproute.yaml` |
| HTTP → HTTPS redirect | `RequestRedirect` only | `workloads/gateway/templates/john2143-http-to-https.yaml` |
| Public game hosts — browser games behind Anubis (`dino-dash`, `moss-and-wool`, `how-poe-sale`, `rots-web`; all four via `helm_modules/game-edge`) | `public-rate-limit`, `public-inflight-limit`, `crowdsec-bouncer-game` | `workloads/dino-dash/templates/httproute.yaml` |
| Public file and design hosts — Seafile (`seafile.john2143.com`), Penpot (`penpot.john2143.com`) | `uploads-rate-limit`, `uploads-inflight-limit`, `crowdsec-bouncer-noappsec` | `workloads/gateway/templates/seafile-route.yaml`, `workloads/gateway/templates/penpot-route.yaml` |
| Customer file host behind Anubis (`files.aross.studio`) — no bouncer | `uploads-rate-limit`, `uploads-inflight-limit` | `workloads/gateway/templates/files-aross-studio-route.yaml` |

Definitions and values: `workloads/gateway/templates/security-middlewares.yaml` (rate limits, bouncers) and `workloads/gateway/templates/lan-only-middleware.yaml`. Do not copy values into docs.

## Rules

- **A `.ts.2143.me` rule always carries `lan-only`.** The name is private only in DNS; the gateway serves any routed hostname a client sends to the WAN address.
- **AppSec inspects in-band only.** `crowdsec-bouncer` runs CVE virtual patches (`crowdsecurity/vpatch-*`): a matching request gets one 403 and the client keeps its access. The out-of-band OWASP CRS pass was removed on 2026-11-28 after it banned a paying customer for six ordinary `PATCH` saves in 30 s — CRS defaults allow only `GET HEAD POST OPTIONS`, so every REST verb scores, and six scores in 30 s from one address are a 4 h IP ban on every stream-gated host. `scripts/validations/appsec-no-outofband.sh` keeps it out of every appsec config in this repo.
- **No detector bans on a response code or on request volume alone.** An app's 401/403/404 is a valid answer to a valid user, and a page load is not a crawl. `DISABLE_SCENARIOS` in `workloads/crowdsec-agent/agent-daemonset.yaml` removes `crowdsecurity/http-generic-bf` (with `LePresidente/http-generic-401-bf` and `-403-bf`), `crowdsecurity/http-probing` and `crowdsecurity/http-crawl-non_statics` at every agent start. Measured 2026-12-07, they made 115 bans in 5 days; 110 duplicated a signature ban and the rest were bots. Scenarios that read a status code may stay only if they also need an attack path or payload. No scenario defined in this repo may read one. `scripts/validations/agent-no-response-bans.sh` enforces both.
- **Class B is for machine traffic and bulk bodies.** `crowdsec-bouncer-noappsec` keeps IP-reputation bans and skips AppSec entirely; use it for S3, LLM prompts, webhooks that are not GitHub's, upload APIs and JSON APIs, so no in-band signature can 403 a bulk body. WebDAV and CalDAV prefixes (`workloads/vikunja/ingress.yaml`, `/dav`) stay class B for the same reason.
- **A detector may create a ban only under three conditions:** a 7-day back-test shows it banning nobody who was being served; a probe from outside the trusted ranges exercises it on a schedule; and a Grafana alert names the client it banned. Nothing inside the house can observe a ban — `clientTrustedIps` skips the bouncer for every household, tailnet and cluster address — so the probe and the alerts are the test, not the owner's own browsing.
- **A blocked client sees a page, not a bare 403.** `banFilePath` on all seven bouncer Middlewares serves `workloads/traefik-plugin/ban.html`: it says the site is up, that the block expires on its own, and how to reach a person. A bare 403 from the proxy is indistinguishable from an outage, which is what the 2026-11-28 customer concluded for three hours. The page reaches the nodes as ConfigMap `traefik-ban-page`, mounted by the `closet` HelmChartConfig at `/etc/traefik/ban-page`; the plugin parses the path in `New()` and Traefik runs `abortOnPluginFailure: true`, so the mount must be live before the Middlewares name it, and `scripts/validations/bouncer-settings.sh` keeps both settings identical across all seven copies.
- **One host can mix classes by path.** Give each class its own rule (example: `workloads/steam-lobby/mm-route.yaml`, the `/joinlobby` rule is class B).
- **An API path stays out of Anubis.** Anubis challenges by user agent, so a JSON client would get the challenge page where it expects JSON. A host that serves both splits by path: the API rule points straight at the app with the class-B gate, and everything else goes through Anubis. Classify the host by its consumers, not its browser page — `big-oil.john2143.com` is class B end to end because its browser content is a static, read-only charts page that only reads the `/v1` JSON, and the only request body is the bounded anonymous order-book upload (`POST /v1/poe2/books`, also on `big-oil-orderbook.john2143.com`) (`workloads/big-oil/httproute.yaml`, `workloads/big-oil/httproute-orderbook.yaml`).
- **Middlewares resolve only in the route's own namespace.** A route outside `default` needs its own copies, identical to the `default` definitions (precedents: `workloads/pocket-id/templates/security-middlewares.yaml`; `apps/openbao.yaml` `extraObjects`). When a `default` definition changes, change every copy in the same commit: `git grep -n 'name: crowdsec-bouncer' -- apps workloads`.
- **Per-route limits:** never lower the shared values. Define `<app>-rate-limit` / `<app>-inflight-limit` next to the route and point that route's filter at it, on the narrowest rule possible.
- **Who is exempt from what:** rate limits apply to everyone, LAN included (no `excludedIPs`; see the header comment in `security-middlewares.yaml`). CrowdSec checks skip the addresses in the bouncer's `clientTrustedIps` (LAN, tailnet, cluster ranges and the household WAN address), so a ban cannot be tested from home; test from an outside host.
- **Game routes get a flood backstop sized for a cold load.** A cold game load fetches a few hundred assets, mostly `.ogg`; in 2026-11 `http-crawl-non_statics` banned every outside player for it, and that scenario is now disabled everywhere (rule above). `workloads/crowdsec-agent/agent-game-hosts.yaml` tags every request whose Traefik router name starts with `httproute-default-game-` for the flood scenario `john2143/game-http-flood`. Exploit-signature scenarios still apply. The `game-` prefix comes from `helm_modules/game-edge`, so a new game needs no change to the CrowdSec files; a log line with no router name (a stale Traefik replica answering 404) is not tagged.
- **Seafile and Penpot hosts get a higher limit tier.** A Seafile folder view is ~280 thumbnail GETs in one second, and a Penpot workspace load pulls every asset of the file plus PUT/PATCH autosaves. `workloads/crowdsec-agent/agent-upload-hosts.yaml` does for `seafile.john2143.com`, `files.aross.studio` and `penpot.john2143.com` what the game-host file does, with the flood scenario `john2143/upload-http-flood`, and their routes use `uploads-rate-limit` / `uploads-inflight-limit`. Other scenarios still see these hosts: `http-sensitive-files` matches URL suffixes such as `.exe`, `.bak`, `.sql` and `.env` at any status, and Seafile file URLs end in the file name, so a user opening several such files can still be banned where the bouncer runs. Lift a false ban with `cscli decisions delete --ip <ip>` from an agent pod.
- **`files.aross.studio` carries no bouncer.** It is a customer's file host: any CrowdSec decision (a local ban earned on any host, or the CAPI community blocklist hitting a shared VPN or carrier-NAT address) would lock the customer out. Anubis challenges every request and is its bot gate; `uploads-*` is its flood backstop. CI renders the gateway chart and accepts the uploads tier as a gate, so `scripts/validate-route-gates.sh` does check this route, and `policies/edge.yaml` re-checks both uploads middlewares by name.

## Ungated routes

The only rules without a gate are listed, with reasons, in `scripts/route-gate-exemptions.txt`. Adding a line there is a review decision: say why in the commit message.

Per-site statements about a route ("this site must have auth", "this site must not be public") are machine-checked in `policies/edge.yaml`; see [CI validations](ci-validations.md).

## Anubis in front of an app

Anubis is not a gate: it sits behind the route's gate as the backend. Pattern:

- `workloads/anubis-<app>/`: one Anubis Deployment + Service per app, reverse-proxy
  mode, `TARGET` = the app's Service, `REDIRECT_DOMAINS` = the app's hostnames,
  no `PUBLIC_URL`, default policy, persistent signing key.
- A failover `TraefikService` next to the route: Anubis first, the app's Service
  on `502-504`, so an Anubis outage serves the app unfiltered instead of failing.
- The route keeps its gate filters and points `backendRefs` at the TraefikService
  (`group: traefik.io`, `kind: TraefikService`, no port).
- Not for an identity provider, or anything else non-browser clients must reach.
  `au.2143.me` (pocket-id) is the case in point: `/authorize` and
  `/api/oidc/end-session` are browser navigations whose whole request rides in
  the query string, `/.well-known/` is the only OIDC path the stock policy
  allow-lists, and the stock policy challenges every `Mozilla|Opera` user
  agent — so a relying party using a browser-like HTTP client would get the
  challenge HTML wherever it expects JSON.

Chart-embedded variant (the four games; `helm_modules/game-edge`): every game chart depends on the library, and a single `{{ include "game-edge.anubis" … }}` in `workloads/<game>/templates/anubis.yaml` renders Anubis in each environment's own namespace, so every preview gets one, and the route points at its Service directly. There is no failover `TraefikService`: Traefik's `kubernetescrd` provider runs without `allowCrossNamespace`, so a TraefikService in `default` cannot name a Service in the game namespace, and with Anubis down that environment answers 503. Sync waves (Namespace, signing key and policy -2, Anubis -1) make Argo switch the route only after Anubis is ready. A WebSocket path (Dino-Dash `/ws`, ROTS `/ws/<k>`) is not proxied by Anubis — a socket cannot answer a challenge — but the `<routeName>-anubis-ws` forwardAuth Middleware checks the cookie the page already earned on every handshake: a cookieless client gets 401 before a game server sees it. That second instance is rendered by `wsCheck: true` and absent for a game without WebSockets. The policy's `cluster-internal` rule ALLOWs `10.42.0.0/16` and `fd42:42:42::/56` (the k3s cluster CIDRs): a browser on a k8s node reaches the Traefik VIP through kube-proxy, which masquerades it into the pod range with a source that changes per connection, so the IP-bound cookie would fail on the WebSocket gate. Nothing outside the cluster can carry those addresses (Traefik sets `X-Real-Ip` from the socket peer). The standalone policies (`workloads/anubis-aross-files/policy.yaml`, `workloads/big-oil/anubis.yaml`) carry the same rule ahead of their catch-all challenge; a new Anubis instance needs it too.

A new game: label its Application(s) `edge.2143.me/class: game` (CI checks the tag against the library dependency, `scripts/validate-game-edge.sh`), depend on `helm_modules/game-edge`, set its `embed` values for the link preview, include `game-edge.gates` on every rule (`game-edge.wsGates` on its WebSocket rules, with `wsCheck` true) and `game-edge.anubis` once. Its routes are named `game-<routeName>`.

`roadmap.b.hero.rehab` (2143-Labs/timestone-roadmap, not a game) copies the same shape without the library: its chart carries `templates/anubis.yaml` (default bot rules, then challenge, fixed Open Graph card) and the class-A route in `default` points at that Service; `anubis.enabled=false` points it back at nginx. The `mm.b.hero.rehab` lobby join links stay outside Anubis on purpose: a challenge page would sit between a player and the Steam redirect.

### Link previews

Anubis challenges by user agent, and every unfurler worth naming (Discord, Slack,
iMessage, Telegram, WhatsApp, LinkedIn) sends a `Mozilla/5.0 …` agent. It gets
the challenge page, so the page is what has to carry the preview. Every Anubis
therefore sets an `openGraph` block in its policy (`POLICY_FNAME`), which prints
`og:`/`twitter:` tags in the `<head>` of the challenge page:

- `override` — fixed tags for the whole host, and no backend request at all. Used
  where the backend has no tags of its own and where a fetch would be a load
  vector anyway: `helm_modules/game-edge`
  (one payload per game, rendered from the chart's `embed` values; a fetch there
  would cold-start a scaled-to-zero world, which takes longer than Anubis's 5 s
  budget). Override replaces lookup for every path, so never put it on a host
  whose tags vary by path.
- passthrough — no `override`: Anubis fetches the requested path from `TARGET`
  without the visitor's cookies and copies the tags it finds, cached per
  host+path for 1 h. Used for Seafile (`workloads/anubis-aross-files/policy.yaml`),
  whose share pages carry the shared file or folder name. The login page has no
  tags, so a bare link keeps the Anubis title. Only what the app shows a
  logged-out visitor is ever exposed.

Anubis emits only the keys the override supplies, and its `og:image` must be a
raster the platform's image proxy can fetch on its own — that fetch does go to
`TARGET`, so a game with an image wakes for one static file, which is intended.
The fetch is challenged like any other request, so the image path needs an
`ALLOW` rule ahead of the catch-all. The policy emits that rule as
`^{{ regexQuoteMeta <embed.image> }}$`: one file, escaped, not its directory.
`helm_modules/game-edge` fails the render for an image path outside `/icons/` or
`/og.png`, so the hole cannot grow into "whatever the chart says".

`dino-dash`, `moss-and-wool` and `how-poe-sale` each ship a 1200x630 `/og.png`
(the game repo's own screenshot; `embed.image: /og.png`, 1200x630,
`twitterCard: summary_large_image`), and their `index.html` carries the same
tag set for the clients Anubis allows through (real crawlers) or never sees
(anyone reading the HTML directly). Keep the two copies in step — the chart's
`embed` values are the source for the card, the repo's `index.html` for the
page. `rots-web` ships no raster, so its card is a title and a description.

`files.aross.studio` is the passthrough case: Seafile's share pages carry their
own tags, and its image is a static icon under `/media/img/`, which is ALLOWed
(`/media/avatars/` is deliberately not included).

## Not covered

Non-HTTP surfaces (mail 25/587/993, TURN, game servers, MQTT, TLS-passthrough listeners such as `temporal-grpc-mtls` and `turn-john2143-passthrough`) get no edge gate: CrowdSec reads only Traefik's HTTP access log.

## Troubleshooting

**Start with `./scripts/check-traefik-replicas.sh`** (`argo/scripts/check-traefik-replicas.sh`). It asks every replica directly at `<podIP>:8443` with the real SNI and `Host`, and names any replica that answers Traefik's own 404 for a hostname another replica routes; backend 404s, 5xx and timeouts are not compared, so a flaky app cannot raise a false alarm. Gateway status (`attachedRoutes`, `Accepted`, `Programmed`) does **not** reveal this: every replica writes status and a healthy one can win the last write. Run it after any control-plane churn, node reboot or Traefik rollout. All 12 HTTPS listeners now have a canary that answers: the probe uses the route's matched path (not just `/`) and replaces a wildcard's `*` with `canary`, and `dev-to-nonprod` (retired 2026-12-19) names `docs.dev.john2143.com` explicitly because its backend is another Traefik whose own 404 is byte-identical to a stale replica's. It still warns and skips if a listener gains a route that matches nothing that answers.

A replica can lose its routers in two ways that look identical from outside: a plugin that failed to load ([2026-10-16](2026-10-16-traefik-plugin-outage.md)) and a partial configuration built at startup ([2026-10-17](2026-10-17-traefik-partial-config.md)). Both leave `/ping` green, and both are fixed by restarting that replica.

The bouncer plugin comes from a pinned copy on each control-plane node, defined once in `dotfiles/nixos/modules/k3s-server.nix`: the pods mount that store path, and the same directory is readable on the node at `/etc/traefik-plugins/crowdsec-bouncer-traefik-plugin`. Traefik runs with `abortOnPluginFailure`, so a replica that cannot load it exits instead of serving without it.

Node identity has two halves that can disagree. `--node-ip` fixes the Node's `InternalIP` (what the kubelet reports). The address pod traffic actually uses is the annotation `flannel.alpha.coreos.com/public-ipv6`, which flannel picks from the interface when it starts — on a host holding several global IPv6 addresses (DHCPv6 lease, SLAAC, temporary/privacy ones) it can pick a different one from the address `--node-ip` names. Measured 2026-10-21: arch's `InternalIP` is its EUI-64 SLAAC address while its annotation is the `fd00:1::5` DHCPv6 lease, and pite has the same shape (`::2`). Both hosts hold both addresses, so the mesh works. When debugging, compare FDB destinations against the **annotation**, never `ip -6 addr` and never the InternalIP.

| Symptom | Cause | Fix |
|---|---|---|
| A Traefik pod is in CrashLoopBackOff and its previous log says `failed to create plugin builder` | Plugin source missing or broken on that node | `ls /etc/traefik-plugins/crowdsec-bouncer-traefik-plugin/.traefik.yml` on the node; rebuild that node |
| A Traefik pod is stuck in ContainerCreating with a hostPath type error | The node has not been rebuilt since the plugin was added or bumped | Rebuild the node; when bumping the plugin, rebuild arch and nas before closet |
| A host sometimes returns Traefik's own 404 (19-byte `text/plain` body, `x-content-type-options: nosniff`) while other requests work | One replica has no router for it | Per replica: Mimir `sum by(instance) (rate(traefik_service_requests_total[5m])) / sum by(instance) (rate(traefik_entrypoint_requests_total[5m]))` — a value under 0.2 is the bad one, and `kubectl -n kube-system get pods -o wide` maps `instance` to a pod. Restart only that pod. No alert ships for this symptom; the query is the check. |
| Cross-node pod IPv6 fails for one or two nodes after some node's IPv6 address changed | Each node writes its flannel FDB entry for a peer when its own flannel starts, and those entries do not reliably follow a peer's new `public-ipv6` | On every node compare `bridge fdb show dev flannel-v6.1` destinations against the peers' `flannel.alpha.coreos.com/public-ipv6` annotations, then restart `k3s` on the stale nodes (or `bridge fdb replace <VtepMAC> dev flannel-v6.1 dst <new address>`). Changing any node's address therefore means restarting k3s everywhere. |
| `https://<host>` over IPv6 completes TCP but never finishes the TLS handshake — `curl` dies with `unexpected eof while reading` at ~60 s, `-4` is instant, and bodies of 600–1200 B work while 1240 B+ stall | Pod veths are MTU 1450 but `flannel-v6.1` is 1430 (IPv6 VXLAN outer), so a 1378 B segment makes a 1438 B packet that does not fit; the node drops it and no usable ICMPv6 PTB reaches the sender | `ssh <node> 'ip -d link show flannel-v6.1'` shows `mtu 1430 … local fd00:1::…`; `ss -6 -ti dst <vip>` on a stalled client shows Send-Q holding the ClientHello. The clamp is `dotfiles/nixos/modules/ipv6-pmtu-guard.nix` on the nodes plus two `/ipv6 firewall mangle` rules scoped to the `cluster-vip6` list for internet clients. Guide: `dotfiles/docs/network-mtu.md`; record: [2026-12-13](2026-12-13-ipv6-pmtu-blackhole.md) |

The `traefik-restarting` alert reads `kube_pod_container_status_restarts_total` from kube-state-metrics. Check that Mimir is ingesting that scrape before trusting silence: on 2026-10-21 its ingesters were rejecting writes (`failed pushing to ingester mimir-1: context deadline exceeded` in the Alloy logs) and held 2 of the 9 kube-system container series, so a restart on a replica without a series raises nothing.

## Keep this file current

Board task #4 (public-edge reputation-primary gating, 2143 Labs AI Tasks) changes these gates. Every step of it that lands updates this file and `scripts/route-gate-exemptions.txt` in the same commit.
