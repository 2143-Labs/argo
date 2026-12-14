# IPv6 pod-overlay MTU black hole: TLS stalls to every Gateway VIP over IPv6

> **Correction 2026-12-13:** `office` does have IPv6 — it holds a `2600:4040:25fc:8df0::/64`
> address and, after the clamp, `curl -6 https://net.john2143.com/health` from it returns `200` in
> 2 ms. Its `0/10` row in §3 is a real measurement, not an absent stack, so include it in the
> retest instead of skipping it.

Date: 2026-12-13
Commits: `69f98e27` (module, router exports and the guides — [dotfiles#164](https://github.com/John2143/dotfiles/pull/164)), `3d29fcc5` (check-drift ignores address-list ordering — [dotfiles#167](https://github.com/John2143/dotfiles/pull/167)), this record ([PR #314](https://github.com/2143-Labs/argo/pull/314)) with its corrections ([#317](https://github.com/2143-Labs/argo/pull/317), [#318](https://github.com/2143-Labs/argo/pull/318)).

**Status: COMPLETE and verified.** All six k3s nodes were rebuilt with the module and each one's
generated `firewall-start` carries the single destination-side clamp (re-verified 2026-12-14).

## 1. Symptom

Every HTTPS hostname on a Gateway VIP was unreliable over IPv6 from LAN clients: the TCP
handshake completed, the TLS handshake never did, and the connection died at ~60 s. `curl` over
IPv4 was instant on the same URL. Small response bodies worked; anything from about 1240 B up
stalled.

Two user-visible forms:

- `au.2143.me` and `grafana.john2143.com` "take 30 s and time out".
- OMP showing `litellm · deepseek/deepseek-flash · attempt 2 · waiting for a response`. The stuck
  attempt never reaches Traefik, so the proxy logged nothing for it and the retry "succeeded" on a
  fresh connection. Litellm was healthy the whole time: 2/2 pods, 0 restarts, 0.87 / 0.99 GiB of
  4 GiB, ~0.09 cores, `litellm_in_flight_requests` 1–3, 5 780 × `200` in 24 h, p50 2.3 s. The 14
  `499`s in 24 h are clients hanging up, including the one at 09:31:01Z after 0.76 s — that is the
  "attempt 1" the screenshot replaced.

## 2. Cause

Pods are handed an MTU that does not fit the IPv6 tunnel.

| interface | mtu | detail |
|---|---|---|
| `enp2s0f0` | 1500 | LAN |
| `flannel.1` | 1450 | vxlan id 1 `local 192.168.5.76 dev enp2s0f0 dstport 8472` |
| `flannel-v6.1` | **1430** | vxlan id 1 `local fd00:1::9ab7:85ff:fe23:4890 dev enp2s0f0 dstport 8472` |
| `cni0`, `veth*` | **1450** | what pods get, from `FLANNEL_MTU` |
| `tailscale0` | 1280 | |

`/run/flannel/subnet.env` has `FLANNEL_MTU=1450` and no IPv6 MTU key; `10-flannel.conflist`
delegates to the flannel CNI plugin, which takes the veth MTU from that value. The IPv6 VXLAN is
20 B smaller because its outer header is IPv6 rather than IPv4.

Arithmetic: a full 1378 B segment (1450 − 40 − 20 − 12) makes a 1438 B inner packet; 1438 + 70 B
of outer header exceeds the 1500 B LAN MTU. The node drops it, and no usable ICMPv6
Packet-Too-Big reaches the sender, so the sender retries the same over-size segment until the
connection dies at ~60 s.

`k3s server --help` exposes `--flannel-backend`, `--flannel-iface`, `--flannel-conf` and
`--flannel-cni-conf` — there is no flannel MTU flag — which is why the fix is an MSS clamp and not
a pod-MTU change.

Which direction actually breaks: the **pod's** stream. A TCP SYN-ACK advertises the sender's own
receive MSS, so the client keeps `mss:1378` after any clamp; what was being dropped was the pod's
ServerHello and certificate stream, which is why `curl` reported `unexpected eof while reading`
rather than a connect timeout.

## 3. Before / after

All from the LAN, 2026-12-13.

| check | before | after |
|---|---|---|
| `curl -6 https://au.2143.me/` ×10 from arch | 3–5/10 | **10/10** |
| same from office | 0/10 | **10/10** |
| same from pite / nas / big | 10/10 | 10/10 |
| `curl -6 https://grafana.john2143.com/` ×10 | hung to the 12 s timeout; one probe died at 60 s with `unexpected eof` | **10/10 `302`**, under a second each |
| `curl -6 https://llm.2143.me/health/liveliness` ×10 | 4/6 failures | **10/10 `200`** |
| POST body 600 B / 1200 B | 6/6 | 6/6 |
| POST body 1240 B | 1/6 | **6/6** |
| POST body 1280 B | 0/6 | **6/6** |
| POST body 1400 B | 1/6 | **6/6** |
| POST body 3000 B | 1/6 | **6/6** |
| POST body 8000 B | 2/6 | **6/6** |
| stalled socket | `ESTAB`, Send-Q holding 1562 B unacked, `mss:1378 pmtu:1500` | no stalled socket; `mss:1378` remains and is expected |
| `curl -4` same URLs | 10/10, 26–50 ms | unchanged |

A/B on the rule shape, six k3s nodes: the destination-side rule alone gives 10/10; adding the
source-side rule changed nothing (a SYN-ACK's MSS is the sender's own, and pod-to-pod legs match
on the destination too), so only the destination rule ships.

Not evidence, do not cite: TLS to `[big]:6443`, `[pite]:6443`, `[office]:6443` fails 0/5, but only
arch, closet and nas run an API server, so that failure is "connection refused", not MTU.

## 4. Why now

Household IPv6 requests reaching Traefik went 5/h at 12-12T21 → 365/h at 12-12T22 → 930/h at
12-13T02, i.e. with the NAT66 / v6-hairpin removal of 2026-12-12. Before that, LAN clients reached
those names over IPv4 and never met the tunnel.

## 5. Fix

Three layers, all in [dotfiles#164](https://github.com/John2143/dotfiles/pull/164):

1. **Nodes (the fix that matters).** `nixos/modules/ipv6-pmtu-guard.nix`, imported for every
   `mkHost` host at `flake.nix:136`:

   ```
   ip6tables -w -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN \
     -d fd42:42:42::/56 -j TCPMSS --set-mss 1360
   ```

   plus `net.ipv4.tcp_mtu_probing = 1`. kube-proxy DNATs a VIP to a pod address in PREROUTING, so
   the client's SYN reaches FORWARD already addressed to the pod and this rewrite caps what the
   pod may send. 1360 + 60 B = 1420 B inner, 1490 B on the wire.

   Scoped to the pod /56, not to every forwarded packet: local traffic never enters FORWARD, so a
   workstation's own connections are untouched, and nothing else the host forwards loses 80 B of
   MSS for a cluster problem.

2. **Router.** `/ipv6 firewall mangle` — two `change-mss new-mss=1360` rules, one per direction,
   scoped to a new `cluster-vip6` address list (`2600:4040:25fc:8df1::/64`, `fd00:6::/64`). These
   cover internet clients, whose flows do cross the router.

   They cannot fix LAN clients, which was the original plan's assumption and is false: the VIP,
   the pod and the client share one L2 segment, so the SYN-ACK is delivered without crossing the
   router. On the router those flows read `orig-packets>0, repl-packets=0`. Applying the router
   clamp alone left arch at 1–3/10.

3. **Docs.** `docs/network-mtu.md` (dotfiles), a troubleshooting row in
   [public-edge.md](public-edge.md), and an MTU section in the `network-engineer` skill
   (`k8s-networking.md`).

Why not lower the pod MTU: no flannel MTU knob exists in k3s 1.36.7, and rewriting
`/run/flannel/subnet.env` or the CNI conflist is per-node drift that k3s regenerates.

## 6. Rollback

- **One node:** `ssh john@<ip> 'sudo -n nixos-rebuild switch --rollback'`
  (`dotfiles/docs/fleet-patching.md:146-148`).
- **All nodes:** `git revert` the module commit in dotfiles and rollout again.
- **Router:**
  ```
  mikrotik-connect r '/ipv6 firewall mangle remove [find comment~"v6: clamp MSS"]'
  mikrotik-connect r '/ipv6 firewall address-list remove [find list=cluster-vip6]'
  ```
  then refresh `network-configs/router.rsc` in the same commit as the doc correction.

Roll back only if a v6 TCP path *regresses*. A rule that matches nothing means the wrong address
scope, not a wrong approach — check the counters first.

## 7. Watch items

- **The fleet rollout is done.** Every k3s node runs a system whose generated `firewall-start`
  contains the `-d fd42:42:42::/56` clamp, re-verified 2026-12-14: arch (12-13 05:48), pite (05:56),
  closet (05:58), nas (06:02), office (06:05), big (12-14 16:05). The hand-applied runtime rules
  from the investigation were superseded by the switches.
- **`office` is reachable again as `ssh office`** (2026-12-14). On 12-13 the name resolved to an
  address whose port 22 was filtered, so its clamp was installed over tailscale
  (`100.64.0.3`); what made the port reachable again was not determined.
- **The clamp is TCP-only.** A future UDP listener on IPv6 (HTTP/3, QUIC) would still black-hole
  on the 20 B gap; the fix for that is the pod MTU, not this rule.
- **Big transfers were not benchmarked.** The clamp costs 80 B of MSS ceiling on cluster IPv6
  traffic only; a throughput comparison on a 10 GB copy is still owed.
- **Not this fault:** the unrelated no-backend `503`s seen in the same hour — 489 `aross.studio`,
  191 `net.john2143.com`, 61 `home.ts.2143.me`. Do not read them as an MTU symptom.
