# ROTS replays for game admins: the reviewer's group and the in-game list

**Date:** 2027-01-01
**Scope:** Pocket ID client `ROTS Replay Viewer`, `workloads/oauth2-proxy-rots-replays`,
`workloads/rots-web/templates/{authserver,replays}.yaml`. Companion change in rots4
(`authserver/src/admin.rs`, `client/src/demo/remote.rs`).

## What it is

The game's admin role and the replay reviewer used different au.2143.me (Pocket ID) groups: the
game's `gm` role is granted by `rots-admins` (`ROTS_ROLE_GROUPS` default
`gm=rots-admins,super_gm=rots-super-gm,support=rots-support,beta=rots-beta`), while the reviewer
at `https://rots-replays.ts.2143.me` was open only to Pocket ID group `admin` (one member). A game
admin therefore could not open the reviewer with the same account.

This change makes the game admins the reviewer's admins and brings the stored recordings into the
game client's admin-only Demos page:

- **Pocket ID** (not in git): the OIDC client `ROTS Replay Viewer`
  (`c3ce3fcf-4689-4080-8bca-3bfd03aec3b7`, callback
  `https://rots-replays.ts.2143.me/oauth2/callback`, `isGroupRestricted: true`) now lists both
  `admin` (`0a9fd1ec-ba15-45c9-9ab8-7236ec65dc28`) and `rots-admins`
  (`2afbdf19-e172-44c2-91af-92c68755855a`) as allowed user groups. Applied 2027-01-01 through
  `PUT /api/oidc/clients/{id}/allowed-user-groups`; `admin` was kept. `rots-admins` already had
  eight members.
- **oauth2-proxy:** a second `--allowed-group=rots-admins` beside the existing
  `--allowed-group=admin`, so a login in either group passes the proxy. The flag is a list in
  oauth2-proxy v7 (`--allowed-group`, string | list).
- **authserver:** `ROTS_SYNC_URL=http://rots-sync.<ns>.svc:8002` in managed mode, set from the
  chart's `$managed` (`gameserver.provisioner: kubernetes`). It is the base URL of the admin
  recordings routes (`server/src/admin.rs` in rots4), which list `social.instance_recordings` and
  proxy one recording's bytes from rots-sync's bearer route. Static mode has no rots-sync, so
  those routes answer `503 recordings_unavailable`.
- **In game:** the Demos page (`client/src/ui/demos_menu.rs`, `client/src/demo/remote.rs`) lists
  the stored recordings for an admin (`gm` only), downloads one into the local library and plays
  it with the existing demo viewer, and links to the reviewer (index and per-recording page) for
  verify and render-video, which stay web-side. The in-game routes are gated by the session's
  `is_admin` on the server, not just the UI.

A recording carries the world seed (prediction material) and the players' session ids, so both the
bucket and the new authserver routes are admin-only; the game's Demos page is still only a UI gate
for local files.

## Verified

- Pocket ID: `GET /api/oidc/clients/c3ce3fcf-4689-4080-8bca-3bfd03aec3b7` shows
  `isGroupRestricted: true` with allowed user groups `admin` and `rots-admins`.
- After the argo change syncs: `kubectl -n default get deploy oauth2-proxy-rots-replays -o yaml`
  shows both `--allowed-group` flags, and a `rots-admins` member who is not in `admin` can sign in
  at `https://rots-replays.ts.2143.me/`.
- In game: a `gm` account sees the stored replays section on Demos; a non-admin session gets
  `403 admin_required` from `/api/v1/admin/recordings` and `/api/v1/admin/recordings/{slot}/{generation}/{boot_id}`.

## Rollback

Remove the `--allowed-group=rots-admins` line (and revert the comment) and sync; remove
`rots-admins` from the Pocket ID client's allowed user groups with the same `PUT`. The authserver
`ROTS_SYNC_URL` and the rots4 routes can stay; an unset variable turns them into 503s.
