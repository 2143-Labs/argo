# Documentation

## Guides

Current instructions. They must always be correct: fix them in the same commit as the change that makes them wrong.

- [Adding a New Workload](adding-a-workload.md)
- [Adding a Secret](adding-a-secret.md)
- [Deploying a private-repo game (private images and binaries)](deploying-a-private-repo-game.md)
- [Adding a CNPG Database](adding-a-cnpg-database.md)
- [Offsite Database Backups](db-backups.md)
- [Odoo: o.aross.studio and o.2143.me](odoo.md)
- [Penpot: penpot.john2143.com (SSO, S3 assets, MCP)](penpot.md)
- [Forgejo: git.2143.me (Pocket ID SSO, CNPG, SSH VIP)](forgejo.md)
- [FreePBX: the business phone line (VoIP.ms)](freepbx.md)
- [LAN and cluster DNS (lan-dns)](lan-dns.md)
- [Internet edge: Verizon → MikroTik → MetalLB (port forwards, router recovery)](network-edge.md)
- [Network inventory: every subnet and host, with diagrams](network-inventory.html)
- [Expanded port-level diagram (Graphviz source)](network-diagram.dot) · [rendered](network-diagram.svg)
- [App telemetry: OTLP traces and Prometheus scrapes](app-telemetry.md)
- [Node maintenance: drain, return, add, remove](node-maintenance.md)
- [Public edge: gating public routes](public-edge.md)
- [CI validations: what each check protects, and how to add one](ci-validations.md)
- [Exposing an Unauthenticated App (humans + federated machines)](exposing-an-unauthenticated-app.md)
- [Longhorn iSCSI Recovery](longhorn-iscsi-recovery.md)
- [Longhorn: a manual volume snapshot before a change](longhorn-volume-snapshots.md)
- [Matter server: fabric, restore and the start-up guard](matter-server.md)
- [Music Assistant: deployment, hostNetwork and dedicated-Pi migration](music-assistant.md)
- [k3s store paths: why GC must not break a node](k3s-store-paths.md)
- [iPhone apps: from a new app to TestFlight](new-iphone-app.md)
- [Games tracker: ArgoCD status scrape, tracker label, PR token](games-tracker.md)
- [Terraria (tModLoader) server: mods, version bumps, console, backups](terraria.md)

## Plans

Proposals, not instructions. They record a design, its evidence and its open questions; a guide is where current behaviour lives, and a plan graduates into one when it lands.

- [Steam QA delivery plan](steam_game_plan.md) — beta-branch builds for testers on Linux, Windows and macOS
- [iOS delivery plan](ios_game_plan.md) — TestFlight and App Store from a self-hosted Mac
- [Release pipeline plan](release_pipeline_plan.md) — one build promoted across web, Steam and iOS

## Records

Files named `YYYY-MM-DD-*.md`, plus `worker-deployment-handoff.md` and `business_plan.md`, record what was done, why, and how it was verified. Do not rewrite them. When one goes stale, add one line directly under its title:

- `> **Superseded <date>.** <what replaced it>. See [guide](guide.md).`
- `> **Correction <date>:** <the corrected fact>.`

Notable: [2026-12-19-multi-cluster-nonprod.md](2026-12-19-multi-cluster-nonprod.md), the retired bigp nonprod cluster and the ApplicationSet cutover.

## Facts that change

Versions, IP addresses, middleware values and route lists belong in the manifests (or the one guide that owns them). A doc names the file to read instead of copying the value.
