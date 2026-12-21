# Terraria (tModLoader) server

A tModLoader dedicated server, deployed by `apps/terraria.yaml` from `workloads/terraria/`.

## What runs

- **Image:** built from `workloads/terraria/image/Dockerfile` by `.github/workflows/terraria-image.yml` and pushed to zot as `registry.ts.2143.me/2143-labs/tmodloader:sha-<commit>` (the pod pulls it with Secret `registry-pull`; the Forgejo runners build it with podman, hence the committed `steamcmd.sh` in place of upstream's heredoc). The Dockerfile is the official tModLoader `DedicatedServerUtils` Dockerfile at a pinned upstream commit; its header and its `LOCAL` comments list every change from upstream. The tModLoader version is its `ARG TMLVERSION`.
- **Console:** the image runs the official management script inside tmux (`workloads/terraria/image/entrypoint.sh`). On SIGTERM it types `exit` into the console, which saves the world before the server quits.
- **Placement:** `workloads/terraria/deployment.yaml` hard-pins the pod to `closet` (required node affinity, like minecraft). A busy or rebooting `closet` leaves it Pending.
- **Storage:** `workloads/terraria/pvc.yaml` (`longhorn-2`, Retain) holds the world, the mods SteamCMD downloads, and the server config.
- **Address:** the LoadBalancer IP and port are in `workloads/terraria/service.yaml`; the public port forward is in [network-edge.md](network-edge.md).
- **Server settings:** world name, seed, size, difficulty and player limit are `serverconfig.txt` in `workloads/terraria/configmap.yaml`. The `seed-config` init container copies it onto the PVC on every start. World creation settings only apply when the world file does not exist yet.

## Change mods

1. In the tModLoader client, enable the mods you want, then Workshop → Mod Packs → Save Enabled as New Mod Pack → Open Mod Pack Folder.
2. Copy the pack's `install.txt` and `enabled.json` contents into `workloads/terraria/configmap.yaml` as keys of the same names, next to `serverconfig.txt`. Merge.
3. Reloader restarts the pod. On start, SteamCMD downloads every workshop item in `install.txt` (the log shows `Installing workshop mods` and `Installed N mods`).

Removing a key from the ConfigMap deletes that file from the PVC on the next start, which disables those mods.

Mods that generate terrain (Calamity's biomes, for example) only do so when a world is created. When adding one, also point `world=` in `serverconfig.txt` at a new file name: the server creates that world on the next start, and the old world file stays on the PVC.

- Each restart pulls the **newest** workshop version of every listed mod; workshop items cannot be version-pinned.
- A restart disconnects everyone. Merge mod changes when no one is playing.

## Bump tModLoader

The tModLoader client updates monthly on Steam, and the server must run exactly the same version.

1. Find the new stable tag at https://github.com/tModLoader/tModLoader/releases (the one marked Latest, not a pre-release, matches Steam's default branch).
2. Set `ARG TMLVERSION` in `workloads/terraria/image/Dockerfile` to it and push.
3. Wait for `.github/workflows/terraria-image.yml` to finish, then set the image in `workloads/terraria/deployment.yaml` to that commit's `sha-<full commit SHA>` tag.
4. Merge only once every mod in the pack supports the new version.

## Console

```bash
kubectl exec -n default deploy/terraria -c tmodloader -- console save
kubectl exec -n default deploy/terraria -c tmodloader -- console say hi
kubectl exec -n default deploy/terraria -c tmodloader -- console kick <name>
```

`console` types one line into the server console. The server's reply shows in `kubectl logs -n default deploy/terraria -c tmodloader`.

## Stop, start, back up

- **Stop:** set `replicas: 0` in `workloads/terraria/deployment.yaml`. The pod gets SIGTERM, the server saves and exits. **Never** delete `apps/terraria.yaml` or `workloads/terraria/pvc.yaml` to stop it: the Application finalizer prunes the PVC. The PV is Retain, but rebinding it is manual.
- **World files:** `/tModLoader/Worlds/<world>.wld` and `.twld` (world path in `workloads/terraria/configmap.yaml`).
- **Backups:** the two `longhorn-2` replicas, plus the weekly offsite mirror enabled by the `offsite.backup/enabled` annotation on the PVC ([offsite-data.md](offsite-data.md)).
- **Copy out:** `kubectl cp default/<pod>:/tModLoader/Worlds/<world>.wld ./<world>.wld -c tmodloader`, and the same for `.twld`. Run `console save` first.

## Freed capacity on closet

`closet` cannot hold Terraria and Minecraft at once. To make room, Minecraft is idled (`replicas: 0` in `workloads/minecraft/deployment.yaml`) and pelican-db is hibernated (`cnpg.io/hibernation` in `workloads/pelican-db/cnpg-cluster.yaml`). Both kept their PVCs.

To run Minecraft again, set Terraria to `replicas: 0` and Minecraft to `replicas: 1` in the same commit.

Since 2026-12-19 Terraria is idled too (`replicas: 0`, no players in the previous 72h), so neither server runs. Its volume is detached, and Longhorn's `allow-recurring-job-while-volume-detached` is `false`, so nightly backups skip it until it runs again; the last one before the idle was 2026-12-19 08:08Z.
