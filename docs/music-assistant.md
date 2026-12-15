# Music Assistant

Music Assistant server for the Sendspin speaker (`Speaker Test 1`,
`Amped-ESP32-S3-Plus-SP 572424`) runs in namespace `default` via the
`music-assistant` Argo application.

## Deployment

- Manifests: `apps/music-assistant.yaml` and `workloads/music-assistant/`
- Image: `ghcr.io/music-assistant/server:2.10.16` (keep pinned: the image is
  referenced directly, never a mutable tag)
- Data: `music-assistant-data` PVC (10 GiB, Longhorn, mounted at `/data`)
- UI/API: `https://music.ts.2143.me` through the shared gateway; the
  `music.ts.2143.me` Headscale record points at the gateway (`192.168.6.6`)
- Service: v4-only `music-assistant:8095` ClusterIP; the HTTPRoute is in
  `workloads/music-assistant/ingress.yaml`

## Why hostNetwork

Music Assistant runs with `hostNetwork: true` on a `host-role=system` node.
That is needed for LAN presence:

- Spotify Connect (Soloist) advertises `Music Assistant Pairing` over mDNS
  (UDP 5353) and the phone Spotify app connects directly to the host's
  `51593/TCP` pairing port.
- AirPlay/Cast/DLNA discovery also uses LAN multicast and direct connections
  to the host's LAN IP.
- The MA webserver (`8095/TCP`), streamserver (`8097/TCP`) and Sendspin server
  (`8927/TCP`) listen on the host's LAN IP for players and the gateway route.

A pod-network MA instance has an isolated veth (`10.42.x.x`) with no LAN
multicast, so the Spotify app cannot discover it and a phone cannot connect to
the advertised pod IP. Sendspin alone connects outbound to the speaker's
WebSocket (`192.168.5.71:8928`, `_sendspin._tcp`), but Spotify Connect needs
host networking.

### Node selection and firewall

The `host-role=system` node label is set in dotfiles on the NixOS-managed
always-on servers (`closet`, `nas`, `big`, `pite`); user workstations (`arch`,
`office`) are deliberately unlabeled. The deployment requires that label and
prefers `closet`, then falls back to `nas`. `big` is eligible when it has pod
capacity and `pite` stays excluded by its `pi=true:NoSchedule` taint (do not
add that toleration for Music Assistant).

Every `host-role=system` host has these TCP ports opened in its NixOS firewall
configuration:

- `8095` — web/API (gateway + Home Assistant)
- `8097` — streamserver
- `8927` — Sendspin server
- `51593` — Spotify Connect pairing port

UDP `5353` is already accepted on the fleet by the Avahi firewall rule.
The VBAN Receiver plugin adds UDP `6980`/`6981` on the same system hosts,
restricted by source IP to the arch/office senders (see below); this is
implemented by `nixos/modules/music-assistant-vban-firewall.nix` in dotfiles.
If the pod reschedules to a different host, its LAN IP changes; Spotify
Connect pairing may need to be repeated, and the VBAN senders' destination IP
must be updated if MA leaves `closet`, while `music.ts.2143.me` keeps
working through the Service.

### VBAN live input (arch and office)

The desktops expose a PipeWire output sink **`Public (VBAN)`** via
`services.vbanSend` in dotfiles (`nixos/modules/vban-send.nix`). Selecting it
in pavucontrol or the desktop sound dialog streams that application's audio
(or the system) to Music Assistant as VBAN over UDP. This is the "aux input"
for PC audio; a small delay is expected and it is not for A/V-synced video.

| Sender | LAN IP | UDP port | VBAN stream name | Format |
|---|---|---|---|---|
| `arch` | `192.168.5.76` | `6980` | `arch` | S16LE, 44100 Hz, 2 channels |
| `office` | `192.168.5.209` | `6981` | `office` | S16LE, 44100 Hz, 2 channels |

The stream names are deliberately distinct: Music Assistant uses the stream
name both for the VBAN source title and as the provider instance postfix, so
identical names produce two indistinguishable entries in the UI.

Music Assistant's VBAN Receiver registers one sender IP per plugin instance,
so add two instances in MA via **Settings → Plugins → Add a plugin → VBAN
Receiver**:

- arch: **UDP Port** `6980`, **Sender: VBAN Stream Name** `arch`, **Sender:
  VBAN Sender hostname/IP** `192.168.5.76`, PCM format `S16LE`, sample rate
  `44100`, channels `2`
- office: **UDP Port** `6981`, **Sender: VBAN Stream Name** `office`, **Sender:
  VBAN Sender hostname/IP** `192.168.5.209`, PCM format `S16LE`, sample rate
  `44100`, channels `2`

Both senders use the default Music Assistant host `192.168.5.36` (closet).
Once both instances are loaded, select **Speaker Test 1** as the player, open
**Browse**, and play the desired live input from the VBAN Receiver source. VBAN
is unauthenticated and unencrypted; the host firewall therefore accepts UDP
`6980` only from `192.168.5.76` and UDP `6981` only from `192.168.5.209`.

## Configuration notes

- Set Music Assistant's **Webserver → Internal URL** (`base_url`) to
  `https://music.ts.2143.me` so Home Assistant OAuth redirects stay on the
  public LAN hostname.
- The speaker is added to the **Sendspin** player provider via the manual
  discovery IP `192.168.5.71`. On a dedicated LAN Pi this manual entry should
  be removed, because mDNS discovery will work.
- The Home Assistant **Music Assistant** integration uses
  `https://music.ts.2143.me`. The Home Assistant provider inside Music
  Assistant uses `https://home.ts.2143.me`.
- Spotify Connect uses Spotify Soloist; its binary is downloaded to
  `/data/soloist` on first setup and the pairing step only works while MA is
  reachable on the LAN.

## Moving to a dedicated Pi (removal checklist)

The hostNetwork setup is temporary; `hostNetwork: true`, the `host-role=system`
affinity and the firewall exceptions exist only until Music Assistant moves to
a dedicated Pi. When that migration happens:

1. **Remove the in-cluster workload** (if MA leaves the cluster): delete
   `apps/music-assistant.yaml` and `workloads/music-assistant/`; if MA remains
   in Kubernetes on a pod network, remove `hostNetwork: true`,
   `dnsPolicy: ClusterFirstWithHostNet`, the required `host-role=system`
   affinity and the preferred `closet` affinity.
2. **Migrate the data**: copy the `/data` contents from the
   `music-assistant-data` PVC to the Pi's data directory, then remove the PVC
   after the Pi is verified.
3. **Close the firewall ports**: remove TCP `8095`, `8097`, `8927` and
   `51593` from `nixos/closet-configuration.nix`,
   `nixos/nas-configuration.nix`, `nixos/big-configuration.nix` and
   `nixos/pite-canary.nix`; drop the
   `nixos/modules/music-assistant-vban-firewall.nix` import from those hosts
   and delete the module if the VBAN Receiver is not kept on the Pi. Leave UDP
   `5353` (Avahi) alone.
4. **Remove the node label** from `custom.k3sNet.nodeLabels` on those hosts
   if no other workload uses `host-role=system`.
5. **Repoint clients**: update the Home Assistant Music Assistant integration
   URL, the `music.ts.2143.me` HTTPRoute/Headscale record (or retire the route
   if the Pi uses its own LAN name), and any Music Assistant base URL.
6. **Finish the Pi setup**: enable mDNS/Avahi on its LAN interface, open only
   the ports it needs (or none, with host firewall rules), and remove the
   Sendspin manual discovery IP so the Pi discovers the speaker automatically.
   If the arch/office `Public (VBAN)` sinks are kept, update
   `services.vbanSend.destinationAddress` in dotfiles to the Pi's LAN IP and
   keep its VBAN Receiver UDP ports reachable on the Pi.
