# LAN and cluster DNS (`lan-dns`)

**Status:** stage 1 (LAN clients) live since 2026-10-11 (UTC); its client-facing
half was retired on 2026-12-10, when LAN clients moved to the public record plus
the LAN hairpin. Stage 2 (pods) is pending on board card #23 ("LAN DNS stage 2",
2143 Labs AI Tasks; stage 1 was #22), gated on a clean 7-day soak: no lan-dns
failovers in Loki, both lan-dns pods `2/2`, `check-lan-dns.sh 192.168.6.30` exits
0. (The gate used to be read against `192.168.5.1`, which answers publicly now and
would MISMATCH by design.)

## Contract

A hostname on an HTTPRoute or TLSRoute attached to `shared-gateway`, inside one
of the six zones below, is answered by lan-dns with the gateway address
`192.168.6.6` within about 90 s of the route being applied (route informer, plus
`cache 30`). Since 2026-12-10 the router does not ask lan-dns on behalf of LAN
clients: its only caller is the router script `ingress-follow`, which runs
`:resolve "john2143.com" server=192.168.6.30` every minute to keep the WAN 80/443
dst-nat pointed at the current gateway VIP. LAN clients resolve the public record
and take the LAN hairpin ([network-edge.md](network-edge.md), "LAN path to the WAN
address"). Pods get the same answers after stage 2. Nothing else to do.

Zones: `2143.me`, `john2143.com`, `aross.studio`, `balabusta.homes`,
`chess.dsstar.us`, `mm.b.hero.rehab`.

## Resolution paths

| Client | Resolves via | Behavior |
|---|---|---|
| LAN client | DHCP → router `192.168.5.1` → public DNS (`1.1.1.1`), then the LAN hairpin on the MikroTik ([network-edge.md](network-edge.md), "LAN path to the WAN address") | Route hostnames resolve to the public WAN address and are dst-nat'd to the gateway VIP. The router no longer forwards the zones for clients |
| Pod | **Stage 2, pending:** kube-dns `10.43.0.10` → `coredns-custom` (dotfiles). `split-horizon.server` will send the six zones to `192.168.6.30`; `ts.2143.me` is carved out to MagicDNS (`/etc/resolv.conf` → `100.100.100.100`). Until then pods use the hand-kept `hosts.split-horizon` | Public zones fall back to `1.1.1.1` if lan-dns is unreachable. `.ts` route names come from headscale `extra_records`. Tailnet machine names (`nas.ts`, `office.ts`) resolve to their `100.64.` addresses, which Longhorn backups (`nfs://nas.ts.2143.me`) and llm-proxy (`office.ts.2143.me:11434`) depend on |
| Tailnet device | MagicDNS `100.100.100.100` → headscale | `.ts.2143.me` via `extra_records` (hand-kept, `workloads/headscale/configmap.yaml`), plus the public booking host `book.aross.studio` (John's remote admin; other members cannot reach `.6.6`); everything else public (hairpin) |
| Node shell (closet, nas, …) | `100.100.100.100` | Public (hairpin) |
| Browser with DNS-over-HTTPS | Its own resolver | Bypasses all of this (hairpin) |

## What lan-dns answers

`workloads/lan-dns/` runs CoreDNS with the `k8s_gateway` plugin
(`ghcr.io/k8s-gateway/k8s_gateway:1.8.2`, 2 replicas) behind the LoadBalancer
`192.168.6.30` / `fd00:6::30`. The Corefile is `workloads/lan-dns/configmap.yaml`.

- Only **A** queries in the six zones reach the zone block. Inside it the `hosts`
  block wins, then route hostnames (`k8s_gateway`, `resources HTTPRoute TLSRoute`,
  address from the Gateway's `status.addresses`). No match falls through to
  `1.1.1.1`.
- Every other query type and zone goes to `1.1.1.1`/`1.0.0.1`. That is why MX,
  TXT and AAAA answers match public DNS.
- Why A only: for a routed name `k8s_gateway` answers authoritative NODATA on
  MX/TXT, which would hide `john2143.com`'s SPF and `m.2143.me`'s MX from
  Stalwart. AAAA stays public so the LAN gets no IPv6 answers for these names, as
  before.
- Answer TTL is at most 60 (`cache 30` caps it at 30 in practice). On the router,
  an answer with TTL ≤ 60 came from lan-dns; larger TTLs are public answers.

### The zone list lives in three places

1. The zone line after `# lan-dns-zones` in `workloads/lan-dns/configmap.yaml`.
2. The `k8s_gateway` line in the same file. CI
   (`scripts/validate-lan-dns-zones.sh`) checks that 1 and 2 match and that every
   route hostname in the repo is inside a zone.
3. Dotfiles `coredns-custom` `split-horizon.server` (from stage 2 on).

The router's `comment="lan-dns forward"` entries are gone as of 2026-12-10, so
there is no fourth place to keep in sync.

## How to

- **New route in an existing zone:** nothing.
- **New `.ts.2143.me` name:** also add headscale `extra_records`
  ([adding-a-workload.md](adding-a-workload.md) §3c). Tailnet clients **and pods**
  read `.ts` names from it; LAN clients get route names automatically.
- **New domain:**
  1. Add it to places 1 and 2.
  2. After stage 2: dotfiles place 3, then the owner rebuilds closet and deletes
     the `kube-system` coredns pods one at a time (`reload` does not notice
     imported files).
     Until stage 2, nothing else: LAN clients resolve the public zone directly
     and take the hairpin, so no router change is needed. (Before 2026-12-10 this
     step was a `/ip dns static` FWD entry `comment="lan-dns forward"`; those
     entries are gone.)
- **Non-HTTP LoadBalancer name** (mail, gRPC): add a line to the `hosts` block in
  `workloads/lan-dns/configmap.yaml` and keep it in sync with the Service's LB IP.
- **Name whose LAN answer must be the public one:** label **every** route that
  lists the hostname with `k8s-gateway.dns/ignore: "true"` and a reason comment.
  One unlabelled route carrying the same hostname still makes lan-dns answer
  `.6.6`. Find them with
  `kubectl --context closet-as-admin get httproute,tlsroute,grpcroute -A -o yaml | grep -n '<name>'`.

  `dino-dash`, `moss-and-wool` and `how-poe-sale` carry the label on both of
  their chart routes (the main route and its `-http-to-https` twin) because no
  zone covers `dino.dsstar.us`, `dino-dev.dsstar.us`, `moss.dsstar.us`,
  `moss-dev.dsstar.us` or `how.poe.sale`. Chart templates are rendered by CI
  (`scripts/validate-lan-dns-zones.sh` through `scripts/lib/inventory.sh`), so a
  route added to a chart is checked like any other; only routes embedded in
  Application `helm.values` strings are still unseen.

### Exceptions

| Name | Answer | Why | Where |
|---|---|---|---|
| `imap.m.2143.me`, `smtp.m.2143.me` | `192.168.6.13` | Not routes (Stalwart LB) | `hosts` block |
| `temporal-grpc.john2143.com` | `192.168.6.20` | Its TLSRoute hands TLS to a plaintext frontend and cannot work | `hosts` block + ignore label |
| `factorio.john2143.com` | public | Also the UDP 34197 game address (router dst-nat → `.6.28`); one A record can't serve both | ignore label |

## Which devices it covers

Since 2026-12-10 nothing on the LAN is "covered": the router answers LAN clients
from public DNS, and every client — DHCP DNS, MagicDNS, a hardcoded resolver, a
DoH browser — reaches route hostnames through the LAN hairpin. lan-dns's only
consumer is the router's own `ingress-follow`.

| Devices | Resolution |
|---|---|
| Anything using DHCP DNS (router `192.168.5.1`) | Public answer from `1.1.1.1`; the hairpin reaches the VIP |
| Tailscale devices (office, all k3s nodes, phones or laptops with Tailscale on) | MagicDNS → public answer; the hairpin reaches the VIP |
| Hardcoded resolvers seen in conntrack: `eight-pod` (→ `1.1.1.1`), `192.168.5.8` (→ `8.8.8.8`), `2LM6LY3` (→ `204.14.183.1`) | Public answer; the hairpin reaches the VIP |
| Browsers with DNS-over-HTTPS, Android Private DNS | Public answer; the hairpin reaches the VIP |
| IPv6 DNS | Unchanged: RAs carry no DNS since 2026-10-11 (`/ipv6 nd advertise-dns=no`) and DHCPv6 `ula-dhcp` hands out `fd00:1::1` (option `dns-router-ula`, code 23). The hairpin and its `wan-public` list are IPv4 only, so a client that resolves an AAAA still leaves over its own IPv6 route — the DDNS-kept AAAA points at the same box, but only the `rots prod (IPv6)` port is dst-nat'd there |
| DNSSEC-validating stubs | Every answer is now the public one for these zones, so nothing is contradicted |

## Availability design

- **Readiness is a real lookup.** The `ready-probe` sidecar (busybox) runs
  `nslookup -type=a john2143.com 127.0.0.1:1053` every 10 s and is Ready only if
  the answer is a `192.168.` address. `k8s_gateway` SERVFAILs until its informers
  sync and has no readiness hook of its own, so without the sidecar a pod could be
  Ready and answer nothing. `john2143.com` is the HTTP→HTTPS redirect route
  (`default/john2143-http-to-https`); if that route ever disappears, every pod goes
  unready and MetalLB stops announcing `.30`.
- **2 replicas on different nodes** (required anti-affinity), `maxUnavailable: 0`,
  PDB `minAvailable: 1`.
- **Router failover.** The router no longer depends on lan-dns for client
  resolution; `ingress-follow` keeps its current dst-nat target when the lookup
  fails, which is the same fail-safe as before. The `lan-dns-up`, `lan-dns-down`
  and `lan-dns-watch` scripts and the `lan-dns` netwatch were removed on
  2026-12-10.
- **WAN ingress follows lan-dns.** Router script `ingress-follow` (netwatch
  `test-script`, every 1 min) runs
  `:resolve "john2143.com" server=192.168.6.30` — it asks lan-dns explicitly,
  because the router no longer forwards the zones and a plain `:resolve` would
  return the public address — and points the WAN 80/443 dst-nat rules at the
  answer when it is inside `192.168.6.0/24`. On a timeout or any other answer the
  guard rejects it and the last target is kept
  ([record](2026-10-15-fungible-ingress.md)). The `lan-hairpin` mirrors copy that
  target on their next run.
- **Alerts** (`workloads/observability/grafana-dashboards/lan-dns-alerts.yaml`):
  `lan-dns-replicas` (fewer than 2 available pods for 5 min) is live;
  `lan-dns-failover` (any `lan-dns down` warning from the router in 15 min) can no
  longer fire, because that script was removed on 2026-12-10.
- **No NetworkPolicy.** The per-node SNAT `ipBlock` list used by the covered
  namespaces would turn a node addition or podCIDR change into silent partial loss
  of LAN DNS. Recorded in `workloads/network-policies/00-pattern.yaml`.

## Debugging runbook

Run from office in `~/repos/argo`, in this order.

1. **Which resolver is wrong?**
   ```
   nix develop -c ./scripts/check-lan-dns.sh 192.168.6.30
   nix develop -c ./scripts/check-lan-dns.sh 10.43.0.10
   ```
   lan-dns itself, then pods. Exit 0 means every row is OK; the first resolver
   that fails localizes the fault. (Pods show MISMATCHes until stage 2.)
   **Do not run it against `192.168.5.1` any more:** since 2026-12-10 the router
   answers LAN clients from public DNS, so every row there is a MISMATCH by
   design. What to check instead is the hairpin — `curl -sS -o /dev/null -w
   '%{http_code}\n' https://john2143.com/` from a LAN host, which must print
   `301` ([network-edge.md](network-edge.md), "LAN path to the WAN address").
2. **Is lan-dns up?**
   `kubectl --context closet-as-admin -n lan-dns get deploy,pod,svc -o wide`:
   pods `2/2` Ready, EXTERNAL-IP `192.168.6.30,fd00:6::30`.
   `kubectl --context closet-as-admin -n lan-dns logs deploy/lan-dns -c coredns`
   (only errors are logged). To see every query, change `class error` to
   `class all` in the zone block of `workloads/lan-dns/configmap.yaml`, commit and
   push; `reload` applies it within about a minute with no restart. Revert with a
   second commit; it is noisy, because the router forwards every LAN lookup in
   these zones.
3. **Probe from outside the cluster:**
   `mikrotik-connect r ':put [:resolve tasks.2143.me server=192.168.6.30]'`
   must print `192.168.6.6`. Use the router, not `dig` on office or pite: those
   are k3s nodes, so `dig @192.168.6.30` from them goes through their own
   kube-proxy and proves nothing about the BGP path. The router's `:resolve`
   against v6 VIPs (`server=fd00:6::30`, and other `fd00:6::` VIPs) fails with
   `dns server failure`; that is not a lan-dns fault.
4. **Is the name a route?**
   `kubectl --context closet-as-admin get httproute,tlsroute -A -o wide | grep <name>`.
   Its `parentRefs` must name `shared-gateway` with `namespace: default` (an
   omitted namespace means the route's own namespace), and it must not carry
   `k8s-gateway.dns/ignore`.
5. **Router side:**
   - `mikrotik-connect r '/ip dns static print terse where comment="lan-dns forward"'`:
     empty. The six FWD entries were removed on 2026-12-10; anything here is a
     leftover and should be deleted.
   - `mikrotik-connect r ':put [:resolve "john2143.com" server=192.168.6.30]'`
     must print `192.168.6.6` (the current gateway VIP). This is exactly what
     `ingress-follow` does every minute.
   - `mikrotik-connect r '/ip firewall nat print detail where comment="ingress https (tcp/443) -> traefik VIP (ingress-follow)"'`:
     `to-addresses` is the VIP every WAN and hairpin client reaches.
   - `mikrotik-connect r '/log print where topics~"script" and message~"ingress-follow"'`:
     a `keeping current dst-nat target` warning means the lookup failed or fell
     outside `192.168.6.0/24`; the target is then stale but working.
   - Selecting a static A record by name needs `and type=A`
     (`[find name="john2143.com" and type=A]`); a bare `find name=` also matches
     any FWD entry for the zone apex.
6. **Pod side (after stage 2):**
   `kubectl --context closet-as-admin -n kube-system get cm coredns-custom -o yaml`
   shows the forward. If it was just changed, delete the coredns pods one at a
   time.
7. **Readiness:** a pod at `1/2` is running but cannot answer `john2143.com` from
   routes. See why with
   `kubectl --context closet-as-admin -n lan-dns exec <pod> -c ready-probe -- nslookup -type=a john2143.com 127.0.0.1:1053`.
8. **Metrics and alerts:** Grafana → Alerting shows `lan-dns-replicas` and
   `lan-dns-failover`. Mimir:
   `sum by (rcode) (rate(coredns_dns_responses_total{instance="lan-dns-metrics.lan-dns.svc:9153"}[5m]))`
   (SERVFAIL is the alarm).
9. **Emergency: LAN clients cannot reach a public name.** There is no resolver
   failover to force any more — LAN clients already get public answers, so the
   path to check is the hairpin. Turning it off restores the pre-2026-12-10
   behaviour (UDP works through the CR1000B, TCP does not):
   ```
   mikrotik-connect r '/tool netwatch disable [find name="lan-hairpin"]'
   mikrotik-connect r '/ip firewall nat remove [find comment~"lan hairpin: "]'
   mikrotik-connect r '/ip firewall mangle remove [find comment~"lan hairpin: "]'
   ```
   Note the mangle `remove` and the nat `remove` are separate commands because the
   mark rule lives in the mangle table; the srcnat rule goes with the nat one.
   Undo by re-enabling netwatch and running the script once:
   ```
   mikrotik-connect r '/tool netwatch enable [find name="lan-hairpin"]'
   mikrotik-connect r '/system script run lan-hairpin'
   ```

   **What is no longer a rollback here:** re-adding per-hostname static A records
   on the router. LAN clients never query the router for these zones any more, so
   those records would only affect the router's own `:resolve`. The old
   "full rollback to static records" procedure was removed with the FWD entries on
   2026-12-10.

## Known limits

- LAN clients never see lan-dns answers, so the `hosts`-block exceptions
  (`imap.m.2143.me`, `smtp.m.2143.me`, `temporal-grpc.john2143.com`) no longer
  help them: those names resolve publicly on the LAN and take the hairpin, which
  reaches the same VIPs. `factorio.john2143.com` is unaffected (public in both
  schemes) and the UDP 34197 address still works.
- The `lan-dns-failover` alert can no longer fire: its expression matches a
  `lan-dns down` warning from a router script that was removed on 2026-12-10.
- After stage 2, pods fall back to public answers silently if lan-dns is
  unreachable.
- `k8s_gateway` resolves gateways from `spec.parentRefs`, not `status.parents`,
  so a route the gateway rejected still resolves.
- Routes inside Helm values strings (e.g. `apps/openbao.yaml`) are not CI-checked.
- Metrics come from one pod per scrape (one target behind a ClusterIP).
- The alerts notify nobody until a Grafana contact point is provisioned; they show
  in Grafana → Alerting only. `lan-dns-failover` was verified to evaluate cleanly
  but has not yet fired for real.
- Readiness and netwatch both depend on the `john2143.com` route existing.
- lan-dns answers only while the Gateway has an address. If Traefik's Service
  loses `192.168.6.11` (as on 2026-10-15 and 10-16, see History), every lan-dns pod
  goes unready and the router fails over; the sites behind Traefik are down
  anyway in that case.
- Netwatch counts a timeout as down (drilled); whether it counts SERVFAIL is
  untested. A full outage shows up as a timeout because MetalLB withdraws `.30`
  when no pod is Ready.
- Tailnet DNS is still hand-kept for `.ts.2143.me` (headscale `extra_records`).

## History

- 2026-10-11 (UTC): `lan-dns` deployed (`a3097cd`; alert fix `e1bc8ba`). The
  router's IPv6 DNS hand-out was fixed (RA `advertise-dns=no`, DHCPv6 option
  `dns-router-ula`). The router's 55 static A records were replaced by 6
  `lan-dns forward` FWD entries with netwatch failover.
- Before/after on the router: `check-lan-dns.sh 192.168.5.1` went from 1
  MISMATCH (`factorio.john2143.com` answered `.6.11`) to 0. Of the 55 removed
  names, 52 answer exactly as before; `factorio.john2143.com` now resolves
  publicly on purpose.
- `rots.2143.me` and `prod.rots.2143.me` now resolve publicly (to
  `174.138.108.28`, our DigitalOcean load balancer, which does not serve them)
  because no route serves them; before, they reached a Traefik
  404.
- Pods: 14 MISMATCHes against `10.43.0.10` at cutover (names missing from
  `hosts.split-horizon`). Stage 2 is pending on its follow-up card; CoreDNS still
  uses `hosts.split-horizon` until then.
- 2026-10-15 17:27 – 22:23 and 2026-10-16 14:57 – 18:10 (UTC): Traefik served
  nothing. A k3s re-apply of the Traefik chart reset its MetalLB annotation to
  `192.168.6.11` only (the `fd00:6::10` half had been added by hand); MetalLB
  rejected a one-address request for a dual-stack Service and released `.6.11`.
  Fixed in dotfiles `d5a830f` (HelmChartConfig now pins both). lan-dns went
  unready both times, as designed. The router failed over on 10-15; on 10-16 the
  one-shot re-check passed once and it did not, which is why the down-script now
  starts the `lan-dns-watch` loop.
- 2026-12-10: the client-facing split horizon was retired. The router's six
  `comment="lan-dns forward"` FWD entries, the `lan-dns-up`/`lan-dns-down`/
  `lan-dns-watch` scripts and the `lan-dns` netwatch were removed, and LAN clients
  now resolve the public record and take the LAN hairpin
  ([network-edge.md](network-edge.md), "LAN path to the WAN address"). lan-dns
  stays deployed as the router's ingress-VIP discovery service: `ingress-follow`
  asks it directly with `:resolve "john2143.com" server=192.168.6.30`. The trigger
  was that any LAN client resolving the public IP could not reach a single TCP
  service — the CR1000B loops UDP back to the MikroTik but silently drops TCP. The
  earlier reason for the failover loop (the 10-16 stuck-forward incident) also
  disappears with the forwards.
