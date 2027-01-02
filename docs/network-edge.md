# Internet edge: Verizon → MikroTik → MetalLB

How a packet from the internet reaches a pod, what has to be configured for a new
public port, and how to get back into the router when something breaks. The
forward tables below are the record of state that lives on the two routers, not
in this repository: update them in the same change that edits a router.

**Live state:** the current VIPs, ports and switch topology are in
[network-inventory.html](network-inventory.html) (flat map) and
[network-diagram.svg](network-diagram.svg) (port level). This guide owns the
procedure; the inventory owns the numbers.

## Path

```
internet → 108.56.153.222 (Verizon CR1000B, 192.168.0.1)
  └─ DMZ host → 192.168.0.2 (MikroTik RB5009, interface 2GWAN)
       └─ dst-nat (comment "<service> (<proto>/<port>) -> .6.X") → 192.168.6.X
            └─ BGP /32 from MetalLB (ECMP across announcing speakers, multipath) → node → kube-proxy → pod

internet → 2600:4040:25fc:8d00::/56 (Verizon CR1000B, IPv6 firewall Low)
  └─ static route 2600:4040:25fc:8df0::/60 → MikroTik WAN 2600:4040:25fc:8d00:6f4:1cff:fee3:7127
       └─ forward accept (comment "v6 native: <service> (<proto>/<port>) -> 8df1::X")
            → 2600:4040:25fc:8df1::X, no NAT
            └─ BGP /128 from MetalLB → node → kube-proxy → pod
```

- **The Verizon router sends everything to the MikroTik.** Since 2026-12-08 the
  CR1000B DMZ IPv4 Host is `192.168.0.2` and its DMZ IPv6 Host is `Mikrotik_Router`
  (MAC `04:f4:1c:e3:71:27`). All unsolicited inbound IPv4 reaches the MikroTik, so
  the MikroTik firewall is the only gate. That day 30 UDP probes from
  outside to the unlisted port 40404 hit its `defconf: drop all not coming from LAN`
  input rule. Before the DMZ, unlisted ports never reached the MikroTik. IPv6 no
  longer rides that DMZ: since 2026-12-12 the CR1000B routes the /60 to the same
  box, so the DMZ IPv6 Host setting no longer decides anything for the /60; the
  routed path below is the v6 path in.
- **A public port needs only its MikroTik dst-nat** to the service's `.6.x` address.
  The DMZ carries every port, so inbound reachability does not depend on a Verizon
  forward: with the whole forward table removed, `443 80 25 587 993 7777 30033`
  still answer (measured 2026-12-10). The table is nevertheless a live surface with
  unexplained behaviour — emptying it on 2026-12-10 took the entire edge down and
  re-adding a forward restored it, while the DMZ read as active both before and
  after — so record what is there and never empty it as an experiment.
  Entries targeting `192.168.0.152` are duplicates for a second reason: that
  address is the MikroTik's own DHCP address on `2GWAN` (`/ip dhcp-client` bound),
  so they land on the same box as `.0.2` and would misroute if the lease were ever
  handed to another device.
- `home-pi` (`192.168.0.154`) sits on the Verizon LAN beside the MikroTik, so its
  forward bypasses the MikroTik.
- **Inbound IPv6 arrives on a routed /60, not through NAT66.** The CR1000B holds
  `2600:4040:25fc:8d00::/56`. Since 2026-12-12 it routes `2600:4040:25fc:8df0::/60`
  to the MikroTik's WAN address `2600:4040:25fc:8d00:6f4:1cff:fee3:7127` (EUI-64 of
  the MikroTik MAC) with a static route, and its own IPv6 firewall is set to **Low**,
  so everything addressed into the /60 crosses to the MikroTik and the MikroTik
  firewall is the only gate. The MikroTik keeps a blackhole for `8df0::/60`
  (distance 250) as a floor; the connected LAN `/64` and MetalLB's `/128`s are more
  specific and win.
- **`2600:4040:25fc:8df0::/64` is the LAN prefix.** It is advertised from a static
  `/ipv6 nd prefix` entry (valid 2h, preferred 1h), not from the address: the bridge
  address `2600:4040:25fc:8df0::1` carries `advertise=no`. The `fd00:1::/64` ULA
  stays, from a dynamic prefix entry, so every host holds both.
- **The LAN prefix is guarded against a renumber.** Router script
  `v6-routed-prefix-guard` (source
  `dotfiles/network-configs/scripts/v6-routed-prefix-guard.rsc`, run every minute by
  the `test-script` of netwatch `v6-routed-prefix-guard`) sets that static prefix's
  preferred-lifetime to `0s` when the WAN global address leaves
  `2600:4040:25fc:8d00::/56`, so hosts deprecate their `8df0::` addresses at the next
  RA; it puts `1h` back when the address returns. A renumber costs clients their
  global address, not their connectivity — see the runbook below.
- **Public service VIPs live in `2600:4040:25fc:8df1::/64`**, one per Service from
  the MetalLB `services` pool, with the host part of the `fd00:6::X` numbering it
  replaces (`fd00:6::32` → `2600:4040:25fc:8df1::32`). Nothing auto-assigns a GUA:
  every Service in this repository pins its v6 address. Traefik takes
  `2600:4040:25fc:8df1::6` from the `ingress` pool. The router's BGP filter chain
  `metallb-in` accepts the `/128`s inside `8df1::/64`.
- **There is no NAT66.** An `8df1::` VIP is reached by plain forward accepts, one per
  port, commented `v6 native: <service> (<proto>/<port>) -> 8df1::X` and placed above
  the defconf forward drop; a reject rule
  (`v6 native: other ports on service VIPs fail fast ...`) answers every other port
  on `8df1::/64` with ICMP admin-prohibited, so a wildcard-AAAA name with no v6
  listener falls back to IPv4 instead of hanging. `/ipv6 firewall nat` holds no
  masquerade, no dst-nat and no hairpin at all any more. LAN hosts and pods egress
  from their own `8df0::` address, so remote services see the client's real GUA; a
  source that has only a ULA (`fd00:1::`) has no IPv6 internet and falls back to
  IPv4.
- **The LAN → VIP path is asymmetric, and the firewall allows it.** A LAN client
  dials `8df1::X` over the bridge and the node answers on-link, so conntrack sees
  one direction only. The forward rule
  `lan -> routed service VIPs (replies return on-link)` accepts it above
  `defconf: drop invalid`, the IPv6 twin of the IPv4 `allow inter-subnet routing`.
- **A VIP is answered only by the nodes running a backend; the router ECMPs it
  across those speakers.** Traefik's Service is `externalTrafficPolicy: Local`, so
  a node serves `8df1::6` only while it runs a ready Traefik pod; MetalLB
  advertises the `/128` from each such node (closet, arch, nas). RouterOS needs
  `multipath` on the BGP instance to install them together: `bgp-instance-1`
  carries `multipath=4` (RouterOS 7.22+, the router runs 7.24.5), so all equal
  paths are ECMP and one speaker's withdrawal removes only its path. Without
  `multipath` the router keeps one active route, and draining or rebooting the
  node that holds it blackholed the VIP until frr there
  went down and the router picked another speaker. Multipath does not help a VIP
  announced by a single speaker, and RouterOS has no resilient hashing: a speaker
  joining or leaving rehashes existing flows ([node-maintenance.md](node-maintenance.md)).
  Multipath on this router previously broke TLS on the WAN hairpin path
  (2026-10-19), which is why that probe belongs in the smoke test whenever
  multipath or the hash policy changes. Not the cause of the 2026-12-13 IPv6
  break (that was the pod-overlay MTU black hole,
  [2026-12-13-ipv6-pmtu-blackhole.md](2026-12-13-ipv6-pmtu-blackhole.md)).
- **`ping`/`traceroute` to a VIP is not a health check.** There is no ICMP service
  mapping, so the packet bounces router ↔ node until the hop limit runs out and the
  router answers `hop limit exceeded` — it does that even when TLS to the same VIP
  answers in milliseconds. Prove reachability with a TCP probe, and when a TLS
  handshake stalls while a small response from the same VIP succeeds, suspect MTU
  before routing: the certificate stream is the first thing big enough to be
  dropped.
- **The routed /60 is anti-spoofed in the raw table.** A raw prerouting rule drops
  anything sourced from `2600:4040:25fc:8df0::/60` that arrives on `WAN`, so a LAN
  address can never be spoofed in from outside.
- **LAN path to the WAN address.** A LAN client that resolves a public name to
  `108.56.153.222` — Tailscale MagicDNS, a DoH browser, a hardcoded resolver — is
  dst-nat'd by the MikroTik to the same `.6.x` target the WAN rule uses, matched
  on `in-interface-list=LAN dst-address-list=wan-public`. Every WAN dst-nat rule
  has a mirror commented `lan hairpin: <the WAN rule's comment>`; the router
  script `lan-hairpin` (run by `/tool netwatch lan-hairpin` every minute) keeps
  `wan-public` equal to the public IPv4 and re-copies each mirror's
  `to-addresses` from its WAN rule, so `ingress-follow` moving the VIP moves them
  too. These mirrors are derived, never hand-edited. The CR1000B is not involved:
  it loops UDP back to the MikroTik but not TCP, which is why LAN clients could
  not reach `443`, `993`, `7777` and friends through the WAN address.
  - **The mirrors need SNAT to work.** The `.6.x` targets sit on the same
    `bridge` as the clients, so a reply from a translated address is switched
    straight back to the client without crossing the router; conntrack then
    never rewrites the source to `108.56.153.222` and the client rejects a
    SYN-ACK from `192.168.6.35` (captured on a client, 2026-12-10). Hairpin
    connections are therefore connection-marked in `prerouting` — before dstnat,
    while the pre-NAT public destination is still visible — and src-nat'd to
    `192.168.5.49/32` on `bridge`, which forces the reply through the router.
    Services therefore see `192.168.5.49` as the client. `lan-hairpin` creates
    and repairs all three pieces (the address, the mark rule, the srcnat rule).
    Direct dials to a VIP are untouched: the mark matches only the public IPv4.
    `.49` is the last address of the static range; `.254` is the iDRAC and the
    DHCP pool is `.50`–`.254`.
  - **Adding a public port:** add the WAN dst-nat rule as usual; the next
    `lan-hairpin` run creates its mirror. Nothing else to edit.
  - **No `wan-public` entry** (router rebooted before the script ran once): LAN
    clients fall back to the CR1000B path — UDP works, TCP does not.
  - `wan-public` follows `john2143.com`'s public A record and is never fresher
    than it: after a Verizon renumber the mirror is stale until the DDNS CronJob
    (`*/15`, TTL 3600) updates the record and caches expire. Public clients are
    stale for the same interval, by construction.
  - LAN clients no longer receive split-horizon answers: the router's six
    `comment="lan-dns forward"` entries are gone, and every client resolves the
    public record and takes the path above.

## Public ports (live 2026-12-12)

Verizon forwards every entry for TCP and UDP ("Both") unless noted; the MikroTik
dst-nats only the protocol the service uses and drops the other. The `.6.x`
addresses and services are owned by [adding-a-workload.md](adding-a-workload.md) §5.
The IPv6 rows need nothing on the Verizon side: the CR1000B already passes the
routed `/60` to the MikroTik, so a `v6 native:` forward accept and the
`8df1::/64` reject decide every v6 port.

| Verizon entry | WAN port | MikroTik rule (comment) | Target | Service |
|---|---|---|---|---|
| web, web3 | 80, 443 | `ingress http (tcp/80) -> traefik VIP (ingress-follow)`, `ingress https (tcp/443) -> traefik VIP (ingress-follow)` | ingress VIP (`.6.6`; kept current by router script `ingress-follow`) | Traefik (`shared-gateway`) |
| mail-smtp, mail-submission, mail-imap | 25, 587, 993 | `mail-smtp (tcp/25) -> .6.13` and the 587/993 twins | `.6.13` | stalwart |
| — (on the edge slot, not through home) | 8443, 3479 | none: the slot's own provider firewall, built from `image/ports.json` (`tcp-8443`, `udp-3479`) | `s1.edge.2143.me` | derper, the tailnet's DERP relay + STUN (region 901; the two platform relays are 902 and 903). Self-signed cert pinned by SHA-256 in headscale's DERP map (no CA chain); clients are admitted through `https://net.2143.me/verify` |
| (9987 entry) | 9987 | `teamspeak voice (udp/9987) -> .6.15` | `.6.15` | ts-voice |
| ts-files | 30033 | `teamspeak file transfer (tcp/30033) -> .6.15` | `.6.15` | ts-voice |
| — (DMZ; no Verizon entry) | 7881 | `livekit dc webrtc tcp (tcp/7881) -> .5.50` | `192.168.5.50` | cloud-argo `livekit/livekit-dc` on plat-home (hostNetwork), the Fluxer `dc` voice server's media TCP. Admitted by plat-home's Proxmox firewall (bigp-tofu `platform/main.tf`) |
| — (DMZ; no Verizon entry) | 7882 | `livekit dc webrtc udp (udp/7882) -> .5.50` | `192.168.5.50` | same, media UDP |
| factorio | 34197 | `factorio (udp/34197) -> .6.28` | `.6.28` | factorio-game |
| mc | 25565 | `minecraft (tcp/25565) -> .6.29` | `.6.29` | minecraft-game |
| (7777 entry) | 7777 | `terraria (tcp/7777) -> .6.35` (MikroTik and Verizon `7777 -> 192.168.0.2` added 2026-12-04) | `.6.35` | terraria-game |
| — (DMZ; no Verizon entry) | 22 | `git ssh (tcp/22) -> .6.36` | `.6.36` | forgejo-ssh (`git.2143.me`; Forgejo's builtin SSH on pod 2222). The router's own SSH on 22 stays WAN-dropped: dst-nat rewrites the packet before the input chain |
| — (DMZ; no Verizon entry) | 2222 | `git ssh alt (tcp/2222) -> .6.36` | `.6.36` | forgejo-ssh, fallback for networks that block outbound 22 |
| rots prod | 36000-37999 | `rots prod gameservers (udp/36000-37999) -> .6.32` (MikroTik 2026-11-10, Verizon `36000-37999 -> 192.168.0.2` added 2026-11-11) | `.6.32` | `rots-prod/rots-gs-<i>-udp`, 1000 slots in use (`36000 + i`) |
| — (IPv6; routed /60, no Verizon element) | 80, 443 on `[2600:4040:25fc:8df1::6]` | `v6 native: ingress http+https (tcp/80,443) -> 8df1::6` (2026-12-12) | `2600:4040:25fc:8df1::6` | Traefik (`shared-gateway`); every HTTPRoute and TLSRoute unchanged. Apex and wildcard AAAA name this VIP, on `john2143.com` and `balabusta.homes`; `*.dsstar.us` and the `2143.me` web names inherit them through their CNAMEs into `john2143.com` |
| — (IPv6; routed /60) | 9987, 30033 | `v6 native: teamspeak voice (udp/9987) -> 8df1::15` and `v6 native: teamspeak file transfer (tcp/30033) -> 8df1::15` (2026-12-12) | `2600:4040:25fc:8df1::15` | ts-voice. Clients find it through SRV `_ts3._udp.john2143.com` → `ts.john2143.com`, whose AAAA is this VIP; `ts` also keeps an A, so a client that ignores SRV falls back to IPv4 |
| — (IPv6; routed /60) | 36000-37999 | `v6 native: rots prod gameservers (udp/36000-37999) -> 8df1::32` (2026-12-12) | `2600:4040:25fc:8df1::32` | rots prod (IPv6): the same `rots-gs-<i>-udp` Services, dual-stack. `rots6.john2143.com` AAAA names the VIP, and the authserver offers it to clients as `udp6` |
| — | 7777 | **none on purpose** | — | terraria-game: the tmodloader pod listens on `0.0.0.0:7777` only (`/proc/net/tcp6` empty), so a v6 rule would forward into a socket that never answers |
| rots qa | 39000-39015 | `rots qa gameservers (udp/39000-39015) -> .6.38` (added by hand with `apps/rots-qa.yaml`; Verizon `39000-39015 -> 192.168.0.2`) | `.6.38` | `rots-qa/rots-gs-<i>-udp`, 16 slots (`39000 + i`): the backend of Steam's `rots-qa` branch |
| rots previews (UDP only. Factorio's udp/34197 falls inside it (only PR N%1000=799 would collide; the factorio rule is listed first)) | 31000-34999 | `rots previews gameservers (udp/31000-34999) -> .6.33` | `.6.33` | `rots-pr-<N>/rots-gs-0-udp`, port `31000+4*(N%1000)` |
| wg | 51820 | none: input rule `wireguard remote access` | the router | `wg-remote` tunnel to the DigitalOcean cluster |
| wg | 51822 | none: input rule `wireguard platform access 51822` | the router | `wg-platform` tunnel to the platform cluster (2026-12-11); see below. The unused 51821 rule was removed 2026-12-23 |
| attic local | 8280 | none (goes to home-pi) | `192.168.0.154` | Attic cache used by the Hetzner nodes |
| minecraft enigmatic skies | 25555 → 32565 | **none** | — | **dead**: nothing forwards 32565; remove it from Verizon |

Every other `.6.x` service has no WAN path by design (LAN and tailnet only),
including LiveKit's `50000/udp`. No TURN listener lives in this cluster at all
any more: TURN is on the edges as plain `tcp/3478`, with no `turns:`/443 path.
The Sunspot test servers (`sunspot-<N>.john2143.com` for labelled pull requests
and `sunspot.john2143.com` for main) take UDP 38000-39000 on `.6.33`
(`fd00:6::33`), shared with the ROTS previews through `allow-shared-ip:
rots-preview`. They are reachable from the house only: there is no Verizon entry
and no MikroTik dst-nat rule (HTTPS arrives through `shared-gateway`).

Those three VIPs are the whole forwarded IPv6 surface. Everything else keeps its
`fd00:6::X` address for LAN and tailnet use and has no v6 path from outside:
stalwart `fd00:6::13` (`m.2143.me` deliberately has no AAAA), minecraft
`fd00:6::29` and factorio `fd00:6::28` (no v6 listener), terraria (binds
`0.0.0.0`). Ports on `8df1::/64` with no accept are rejected, not dropped, so a
client that resolves a wildcard AAAA to a VIP with no listener there falls back
to IPv4 immediately.

### Platform tunnel (`wg-platform`)

Added 2026-12-11. The platform cluster's two cloud voters reach three home
services over a second WireGuard interface on the router, so an app on the
platform does not have to be NAT'd through `pite` (a Raspberry Pi) to reach
home storage. The allow list lives here, on the router, not in a userspace
proxy.

| Piece | State |
|---|---|
| Interface | `wg-platform`, listen `udp/51822`, address `10.98.0.1/24`, running |
| Peers | `platform: plat-bos (wg-home)` → `10.97.0.11/32`; `platform: plat-nyc (wg-home)` → `10.97.0.12/32`. Both reuse the voters' existing `wg-home` keypair; the voters dial `108.56.153.222:51822` (UDP 51822), so no endpoint is stored on the router |
| Input | `wireguard platform access 51822`: accept `udp/51822` `in-interface-list=WAN`, placed before `defconf: drop all not coming from LAN`. The unused `wireguard platform access` rule for UDP 51821 was removed 2026-12-23 (owner approval): Verizon maps external 51821 to pite, which uses that port for `wg-home`, so the voters' 51821-sourced handshakes were delivered to pite until this moved to 51822 (`dotfiles/nixos/platform/wg-home-peers.nix:26-31`) |
| Forward | `wg: platform -> seaweed s3` (`192.168.6.31:8333`), `-> temporal` (`192.168.6.20:7233`), `-> typesense` (`192.168.6.34:8108`), then `wg: platform deny tunnel traffic not allowed above` (`log=yes log-prefix=wg-platform-drop`), all placed immediately before `wg: deny tunnel traffic not allowed above` |
| Home → platform | MongoDB replica set: the masquerade rule `juush: home -> platform mongodb` (`src-address=192.168.0.0/16`, `dst-address=10.97.0.0/24`, `out-interface=wg-platform`) lets home reach the platform MongoDB NodePorts 30017-30019 on `10.97.0.11`/`.12` |
| Voter config | `dotfiles/nixos/platform/wg-home.nix` — the router is a second `wg-home` peer, `allowedIPsAsRoutes = true`, routes for those three `/32`s. The `/32`s are the only home addresses routable through the peer; the router's deny is what enforces it |

The three forward accepts are for the app on the platform only. Nothing on
`192.168.6.0/24` else is reachable from `10.98.0.0/24`; unmatched traffic is
dropped and logged by the platform deny, exactly like the DOKS deny above it.

Rollback, in order:

```routeros
/ip firewall filter remove [find where comment~"^wg: platform"]
/ip firewall filter remove [find where comment="wireguard platform access"]
/interface wireguard peers remove [find where comment~"^platform:"]
/ip address remove [find where interface=wg-platform]
/interface wireguard remove [find where name=wg-platform]
```

Verified 2026-10-16 from check-host.net: TCP 80, 443, 587, 993, 3478, 7881, 8280,
18080, 25565 and 30033 connect from 3 of 3 nodes, and TCP 25 from 2 of 3; UDP
3478, 3479, 9987, 34197, 45000 and 51820 reach the MikroTik. Of those, 3478, 45000-45063,
11753, 18080 and (for now) 7881 are deliberately gone as of 2026-11-13 - see below.
`3479` followed on 2026-11-16: the home relay was retired, so neither the Verizon entry
nor the MikroTik rule exists any more and the port answers nothing from outside.

Verified 2026-11-11 for the ROTS ranges, which is also the method worth reusing: a UDP
probe that only times out proves nothing, because a closed Verizon forward and a silent far
end look identical from outside — the router rule's own packet counter is the real signal.
Fifteen check-host packets to 37999, 37000 and 36500 moved the `rots prod` rule's counter
19 → 34 (all of them arrived); `36875` (slot 875, an instance running) drew a UDP reply from
5 of 5 nodes; `36000` (slot 0, nothing running) drew ICMP unreachable from the VIP. So the
whole range is open WAN → MikroTik → `192.168.6.32` → pod, not just the part with a listener.

**TURN left the house on 2026-11-13.** coturn now runs on the fungible edge —
`s1.edge.2143.me` answers `tcp/3478` and STUN from the internet — so the home Verizon
forwards and the MikroTik dst-nats for `3478` TCP+UDP and `45000-45063` UDP were
retired. `18080` (monero) and `11753` (openrct2) were retired with them, on purpose: monero
because an unpatched P2P daemon on the public internet is a 0-day liability, openrct2 because
it is parked at 0 replicas. Both in-cluster coturns were then deleted outright on 2026-11-15
(`5098365`): `steam-lobby` `.6.14` and `matrix` `.6.21` are gone from the cluster and both
addresses went back to the free pool. No TURN listener of any kind — plain, TLS or `turns:` —
remains in the house. s2 (Hetzner) was dropped on 2026-12-03; s1 is now the only edge slot.

All of them had already stopped arriving (found 2026-11-11 with the counter method: flat under a
probe while `34197/udp` moved), so removing the rules changed no traffic — it only stopped the
config from claiming doors that were not there. `7881` (livekit) stayed a remnants-of-a-move
case until 2026-12-12, when the Matrix LiveKit was deleted and the rule was repointed at
`192.168.5.50` for the Fluxer `dc` voice server (with a new `7882/udp` twin).

## WireGuard links

Every WireGuard link in the estate, with the side that dials first. Host-side
interfaces are declared in `dotfiles` (`nixos/pite-canary.nix`, `nixos/platform/`)
and `2143-k8s/base/wireguard-doks.yaml`; the router side is in `wireguard.md` of
the network-engineer skill.

| Link | Dials → listens | Interface | Carries |
|---|---|---|---|
| A | DOKS `wireguard-doks` → router | `wg-remote`, UDP 51820, `10.99.0.0/24` | DOKS → home Postgres, Temporal, SeaweedFS, Mimir, Loki, Typesense |
| B | plat-bos, plat-nyc → router | `wg-platform`, UDP 51822, `10.98.0.0/24` + `10.97.0.11-12` | platform → SeaweedFS, Temporal, Typesense; home → platform MongoDB |
| C | pite → plat-bos, plat-nyc | `wg-home`, UDP 51821, `10.97.0.0/24` | platform metrics to home Mimir |
| D | pite → s1 | `wg-edge`, UDP 51820, `10.61.0.0/24` | s1 metrics, logs, SSH |
| F | plat-bos, plat-nyc, plat-home mesh | `wg-plat`, UDP 51820, `10.98.1.0/24` | etcd, k3s API, pod network |

- A uses the DDNS name; B uses the home IPv4 literally, so **B breaks if Verizon
  renumbers** until `dotfiles/nixos/platform/wg-home-peers.nix` changes.
- There is no E: the office `edge-lab` connector was retired on 2026-12-23 and
  pite is the only path to s1.
- Tailscale (the home and cloud tailnets) and the Mullvad exits also use WireGuard
  underneath and are not listed here.

## Adding a public port

1. Give the service a pinned `.6.x` address ([adding-a-workload.md](adding-a-workload.md) §5).
   A public service also gets its `8df1::X` twin, in step 5.
2. Check that no existing MikroTik dst-nat range already covers the port: a
   covering range steals the packet before anything else sees it.
   ```
   mikrotik-connect r '/ip firewall nat print terse where chain=dstnat'
   ```
3. MikroTik, with a unique comment in the pattern above:
   ```
   mikrotik-connect r '/ip firewall nat add chain=dstnat action=dst-nat in-interface-list=WAN protocol=<udp|tcp> dst-port=<port> to-addresses=192.168.6.X to-ports=<port> comment="<service> (<proto>/<port>) -> .6.X"'
   ```
4. Verizon admin UI: nothing to do while the DMZ is on (above). To keep the port
   open even with the DMZ off, also forward it to `192.168.0.2`, same port.
5. IPv6, when the service is public **and** binds `::` (check
   `grep -c " 0A " /proc/net/tcp6` inside the pod, and `/proc/net/udp6` for UDP):
   - Pin the GUA VIP at the same host offset as the IPv4, in the Service:
     `metallb.io/loadBalancerIPs: "192.168.6.X,2600:4040:25fc:8df1::X"`. Every
     Service pins its v6 address, because the `services` pool also holds
     `2600:4040:25fc:8df1::10-ff` and nothing may auto-assign from it.
   - One WAN forward accept per port, above the reject:
     ```
     mikrotik-connect r '/ipv6 firewall filter add chain=forward action=accept in-interface-list=WAN dst-address=2600:4040:25fc:8df1::X/128 protocol=<udp|tcp> dst-port=<port> comment="v6 native: <service> (<proto>/<port>) -> 8df1::X" place-before=[find comment="v6 native: other ports on service VIPs fail fast (wildcard-AAAA names fall back to IPv4)"]'
     ```
     No NAT anywhere: the node replies on-link and the
     `lan -> routed service VIPs` accept covers that half. Add nothing to
     `/ipv6 firewall nat`.
   - DNS: give the service a name whose AAAA is that VIP. The values are the
     `V6_*` constants at the top of `workloads/ddns/cronjob.yaml`, next to the
     MetalLB pins, so a new name is a `sync6 <domain> "$V6_X" <subname>` line
     there. Create the name's A record by hand first: an explicit name hides the
     zone wildcard for both families.
   - A service that listens on `0.0.0.0` only cannot use this: the accept would
     forward into a socket that never answers. Keep it IPv4.
   - LAN-only services (frigate, lan-dns, observability, …) keep their `fd00:6::X`
     VIP and get no router accept and no AAAA.
6. Prove it from outside (next section), then add a row to the table above.

Removing a port is the reverse: Verizon entry, MikroTik rule (or the
`v6 native:` accept; select either by its exact comment, never by row number),
DNS name, table row.

## Proving reachability from outside

A test from a home machine proves nothing about the WAN path, and `ping` to the
WAN address always fails (ICMP is filtered upstream).

- TCP: `curl -s -H 'Accept: application/json' 'https://check-host.net/check-tcp?host=108.56.153.222:<port>&max_nodes=3'`,
  then fetch `https://check-host.net/check-result/<request_id>`. A result with an
  `address` field connected.
- UDP: check-host's own UDP verdicts are useless, but its packets are real. Read
  the MikroTik rule's counter before and after a `check-udp` request:
  `mikrotik-connect r ':put [/ip firewall nat get [find comment="<comment>"] packets]'`.
- IPv6, from a host outside the house (plat-nyc: `ssh root@31.132.60.154`): with
  DNS live, `curl -6 -s -o /dev/null -w '%{http_code}' https://rots.john2143.com/`.
  While DNS still names an older address, pin the VIP instead —
  `curl -6 -s -o /dev/null -w '%{http_code}' --resolve rots.john2143.com:443:[2600:4040:25fc:8df1::6] https://rots.john2143.com/`.
  A 200 proves the forward accept, the BGP `/128` and kube-proxy together.
- IPv6 ports with no listener on a VIP must fail fast, not hang: the
  `v6 native: other ports on service VIPs fail fast` reject answers with ICMP
  admin-prohibited, so `time timeout 5 bash -c 'echo > /dev/tcp/2600:4040:25fc:8df1::6/25565'`
  is refused in under a second. A timeout means something above the reject is
  swallowing the packet, or the /60 is not arriving at all.
- IPv6 UDP: the same counter method, on the filter rule rather than a NAT rule:
  `mikrotik-connect r ':put [/ipv6 firewall filter get [find comment="v6 native: rots prod gameservers (udp/36000-37999) -> 8df1::32"] packets]'`.
- check-host rate-limits (`{"error":"limit_exceeded"}`) after roughly a dozen
  requests in a few minutes; space them out.

## Router behaviour around the edge

- **Unannounced addresses fail closed.** The router has blackhole routes
  (distance 250, comments starting `fail-closed:`) for `192.168.6.0/24`,
  `192.168.7.0/24`, `fd00:6::/64` and `fd00:7::/64`, plus one for the routed
  `2600:4040:25fc:8df0::/60`. A VIP that MetalLB does not announce (no Ready
  endpoints, e.g. openrct2) is dropped instead of being ARPed on the bridge, and
  an address inside the routed /60 that is neither the connected LAN `/64` nor a
  MetalLB `/128` is dropped rather than sent back out the default route.
  MetalLB's `/32` and `/128` routes override them. Rollback, if a `.6.x` address
  must ever be on the bridge again:
  `/ip address add address=192.168.6.1/24 interface=bridge comment="rollback: service pool connected"`.
- **The IPv6 forward chain is ordered around the VIPs.** Above
  `defconf: drop invalid` sits `lan -> routed service VIPs (replies return
  on-link)`: a LAN client dials a VIP over the bridge and the node answers
  on-link, so conntrack sees only one direction and would mark the rest invalid —
  the same shape as the IPv4 `allow inter-subnet routing` rule. Below it come the
  `v6 native:` per-port accepts, then the `8df1::/64` reject, then nine
  `block camera subnet WAN egress (v6, by MAC)` drops that keep the camera VLAN
  off the IPv6 internet should a camera ever SLAAC a GUA from `8df0::/64` (they
  were link-local only on 2026-12-12). LAN hosts
  and pods are not masqueraded: they egress from their own `8df0::` address, and
  a ULA-only source has no IPv6 internet at all. Rollback for the v6 rules is
  `remove [find comment="<exact comment>"]` in `/ipv6 firewall filter`.
- **A k8s node never reaches a VIP through the router.** kube-proxy matches a
  node's own connection to any LoadBalancer IP (`8df1::/64`, `fd00:6::/64`,
  `192.168.6.0/24`) in OUTPUT, sends it to any endpoint and masquerades it, so the
  service sees `fd42:42:42:N::` (endpoint on another node, via `flannel-v6.1`) or
  `fd42:42:42:N::1` (endpoint on the same node, via `cni0`) — over IPv4
  `10.42.N.0` or `10.42.N.1` — never the node's own address, and the two
  alternate per connection
  (`pkg/proxy/iptables/proxier.go`, "route LOCAL traffic"; no traffic policy
  changes it). Anything that binds state to the client address must treat the pod
  range as one client per node: every Anubis policy ALLOWs it (rule
  `cluster-internal` in `helm_modules/game-edge/templates/_anubis.tpl`,
  `workloads/anubis-aross-files/policy.yaml`, `workloads/big-oil/anubis.yaml`),
  and the CrowdSec agent whitelists `fd42:42:42::/56`
  (`workloads/crowdsec-agent/agent-whitelists.yaml`; `10.42.0.0/16` is covered
  by the hub's `crowdsecurity/whitelists`).
- **The LAN `/64` is advertised from a static prefix, not from its address.** The
  `/ipv6 nd prefix` entry (comment `routed /60: LAN /64`) carries the lifetimes
  while the bridge address `2600:4040:25fc:8df0::1` carries `advertise=no`, so
  `nd` is the only place to edit: `v6-routed-prefix-guard` drives its
  preferred-lifetime (Path, above), and disabling the entry leaves the address in
  place for the LAN while hosts deprecate at the next RA.
- **WAN 80/443 follow the cluster.** Script `ingress-follow` (source
  `dotfiles/network-configs/scripts/ingress-follow.rsc`), run every minute by the
  `test-script` of netwatch `ingress-follow`, resolves `john2143.com` through the
  router's DNS and rewrites both dst-nat rules when the answer (inside
  `192.168.6.0/24`) differs. Never edit those two rules' targets by hand; the
  script reverts them within a minute.
- **Traefik's address is not pinned anywhere.** The k3s HelmChartConfig in
  `dotfiles/nixos/closet-configuration.nix` sets
  `metallb.io/address-pool: ingress`; the pair (`192.168.6.6`,
  `2600:4040:25fc:8df1::6`) lives only in the `ingress` IPAddressPool. A single-family
  `metallb.io/loadBalancerIPs` pin on this dual-stack Service made MetalLB
  release the address and took every public site down on 2026-10-15 and 10-16
  ([record](2026-10-15-fungible-ingress.md)).

### Renumber runbook

Verizon changes the `/56` rarely, and nothing breaks at once: the guard sets the
LAN `/64`'s preferred-lifetime to `0s` so hosts deprecate their `8df0::`
addresses at the next RA, and the DDNS job logs `prefix renumbered` and leaves
AAAA alone. Clients fall back to IPv4 until these steps are done, in this order.

1. **CR1000B.** Add a static route for the new `/60` to the MikroTik's new WAN
   address; check its IPv6 firewall is still **Low**.
2. **Router**, in this order: the `/ipv6 nd prefix` entry (comment
   `routed /60: LAN /64`), the `8df0::1` bridge address, the `8df0::/60` blackhole,
   the raw anti-spoof rule's source, the `metallb-in` routing-filter rule, the
   `8df1::/64` forward accepts and reject, and the guard script's `lanPrefix` and
   `wanNet`.
3. **argo:** the `8df1::` ranges in `workloads/metallb/values.yaml` and
   `values-prod.yaml`, the pins in `workloads/teamspeak/service.yaml` and
   `apps/rots-web.yaml`, the `V6_INGRESS`/`V6_TS`/`V6_ROTS` constants and the
   `/56` case pattern in `workloads/ddns/cronjob.yaml`, and every allowlist —
   `git grep 2600:4040 -- apps workloads` lists them (gateway lan-only and
   security middlewares, openbao, argocd, longhorn-ui, pocket-id, stalwart,
   crowdsec's whitelist cidr).
4. The `2600:4040:25fc:8df1::6` comment next to Traefik in
   `dotfiles/nixos/closet-configuration.nix`.

Then run the DDNS job by hand and confirm `dig +short AAAA rots.john2143.com
@ns1.desec.io` is the new VIP:

```
kubectl --context closet-as-admin -n ddns create job --from=cronjob/desec-ddns ddns-v6-renumber
kubectl --context closet-as-admin -n ddns wait --for=condition=complete --timeout=180s job/ddns-v6-renumber
kubectl --context closet-as-admin -n ddns logs job/ddns-v6-renumber
kubectl --context closet-as-admin -n ddns delete job ddns-v6-renumber
```

The guard restores `1h` by itself once the WAN address is back inside the new
`/56`.

## Router access and recovery

- Management services: only SSH (22) and Winbox (8291) are enabled. Telnet, FTP,
  web/REST (8081), the API ports and the bandwidth-test server are disabled. To
  re-enable REST in an emergency: `/ip service enable [find name="www" and !dynamic]`.
- None of the MikroTiks has a serial console, and USB is a host port only.
  Recovery, in order:
  1. Winbox or SSH by IP.
  2. Winbox by MAC from any LAN port (works with broken IP settings).
  3. Reset button: the device comes up at `192.168.88.1`, which the LAN reaches
     through the router's `192.168.88.254`.
  4. Netinstall over Ethernet.
- RouterOS changes: select objects by exact comment or name, never by row number
  (`2026-09-17-network-hardening.md` records the outage that rule comes from).
  `/system scheduler` is blocked by device-mode `home`; for a timed rollback, run
  a named script with `:execute` that waits and then checks a flag.

## History

- 2026-10-11: removed the MikroTik `4143 → closet` forward (no linkerd);
  disabled the management services listed above.
- 2026-10-13: headscale STUN moved to UDP 3479 (`800adae`, `5992c84`; MikroTik
  and Verizon forwards added); `192.168.6.1/24` replaced by the fail-closed
  routes; Pi-hole retired, which freed `.6.27`.
- 2026-10-15/16: two Traefik outages from the v4-only annotation, fixed in
  dotfiles `d5a830f`.
- 2026-10-16: Verizon entries with no MikroTik counterpart removed (5432, 5999,
  4143, 5349, 7233, 8080, 30478, 50000-60000); UDP 51820 got its own entry
  (before, it only worked because the 50000-60000 range covered it).
- 2026-11-15/16: the tailnet's relay moved off home. `derper` now runs on both edge
  slots as regions 901/902 (`8443/tcp` DERP + `3479/udp` STUN, self-signed certs
  pinned by SHA-256 in the DERP map), and headscale's embedded DERP (region 999)
  was retired (`13a38b5`): the `headscale stun` rule and its `.6.18` VIP are gone.
  `derp-r` (region 900) stays as a third region.
- 2026-12-03: s2 (Hetzner) was dropped. `s1` is the only edge slot; DERP regions
  are 900 (`derp-r`) and 901 (`s1`), and `s2.edge.2143.me` no longer resolves.
- 2026-12-07: the DERP fleet is 901 (`s1`), 902 (`plat-nyc`) and 903 (`plat-bos`);
  region 900 (`derp-r`) is retired, and with it the DOKS derper (Deployment, both
  Services including the `30478/udp` NodePort, and the `derp-r.2143.me` HTTPRoute)
  plus the `doks-us-nyc` exit node (`2143-k8s` PR #27). TURN runs on the two platform
  nodes as `turn1.edge` (plat-nyc) and `turn2.edge` (plat-bos): coturn on 3478 tcp+udp
  relaying from 45000-45999, host services, not pods. `derp-r.2143.me` still resolves
  through the zone wildcard `*.2143.me` but serves no TLS.
- 2026-12-10: s1 stays, as the backup relay, by the owner's decision; retirement is
  deferred. Region 901 and `s1.edge.2143.me` remain in the DERP map, and s1 stays under
  edge-tofu's daily drift check. The primaries are 902 and 903 for DERP, and
  `turn1`/`turn2` for TURN.
- 2026-12-12: **native IPv6 on the routed /60, NAT66 removed.** The CR1000B routes
  `2600:4040:25fc:8df0::/60` to the MikroTik with its own IPv6 firewall on **Low**;
  the LAN `/64` is advertised from a static `/ipv6 nd prefix` under router script
  `v6-routed-prefix-guard`. Traefik, ts-voice and rots-prod moved to
  `2600:4040:25fc:8df1::6`, `::15` and `::32`, reached through `v6 native:` forward
  accepts with a fail-fast reject for every other port in `8df1::/64`, and the
  apex/wildcard, `rots6` and new `ts` AAAA records name those VIPs from DDNS
  constants. The IPv6 masquerade, every v6 dst-nat and the `lan-hairpin6` pair
  (`fd00:1::1`) are gone: LAN hosts and pods egress from their own `8df0::`
  address, a ULA-only source has no IPv6 internet and falls back to IPv4, and the
  crowdsec whitelist gained the LAN `/64` instead of the hairpin address. argo
  PRs #299 and #300; the flip ran the DDNS job by hand as `ddns-v6-cutover`.
