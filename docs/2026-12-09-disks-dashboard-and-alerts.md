# Disks dashboard and disk alerts

Date: 2026-12-09
Commits: `2383b6bd` (dashboard and alerts — [PR #267](https://github.com/2143-Labs/argo/pull/267)),
`cdd0942` (secu and github SMART scrape targets — [dotfiles#120](https://github.com/John2143/dotfiles/pull/120)).

Every filesystem on every host, every ZFS dataset, SMART health and wear, disk I/O and Longhorn
capacity in one dashboard (uid `disks`, 22 panels), plus seven alert rules. Nothing here
introduced a new exporter: it exposes data the estate already collected, plus two scrape targets
that already had exporters.

## What exists

| Piece | Where | Note |
|---|---|---|
| `Disks` dashboard, 22 panels, uid `disks` | `workloads/observability/grafana-dashboards/disks.yaml` | ConfigMap `disks-dashboard`, label `grafana_dashboard: "1"` |
| Seven disk rules, folder `Alerts`, group `disks` | `workloads/observability/grafana-dashboards/disk-alerts.yaml` | ConfigMap `disks-alerts`, label `grafana_alert: "1"` |
| Live URL | `https://grafana.ts.2143.me/d/disks` | SSO |
| SMART targets for secu and github | `John2143/dotfiles` `nixos/pite-canary.nix`, `job_name = "smartctl"` | Pite's Prometheus; active since the 2026-12-09 rebuild |

The dashboard has one `instance` variable (`label_values(node_filesystem_size_bytes, instance)`).
Every panel except the Longhorn row filters on it.

## Coverage, measured 2026-12-09 after the pite rebuild

- **Filesystems**: 16 node_exporter instances, 73 series after hiding `/nix/store`; max usage
  82.3% (office `/`), then closet `/` 81%, mirror `/boot/firmware` 78% (vfat).
- **ZFS**: 21 `/tank` datasets, max 16.2%; fragmentation 17%; no data or device errors.
- **SMART**: 7 hosts / 17 disks of 60 GB or more — arch 3, nas 7, big 2, github 2, office 1,
  closet 1, secu 1. Every overall status is 1 (passed), media errors 0, highest wear 38%.
- **Hosts with no SMART**: mirror, vpin and pite expose zero `smartctl_device` series (mirror has
  only `mmcblk0` and zram), and the DigitalOcean droplets have no SMART at all. No exporter was
  added to them.
- **Longhorn**: 6 data-path disks (closet, arch, nas ×2, big; plus closet's `test-longhorn`).

## Decisions

- **Physical-disk floor of 60 GB.** SMART panels and rules keep `smartctl_device_capacity_bytes >
  60e9`. The smallest real disk in the fleet is github `sda` at 107 GB and secu's SSD is 120 GB;
  big's 39 LXD pseudo-devices stop at 53.7 GB. The floor appears as
  `and on(instance, device) (smartctl_device_capacity_bytes > 60e9)` in every SMART expression.
  Lower it if a real disk under 60 GB is ever added.
- **Thresholds 85% warning / 92% critical**, chosen from today's maxima so no rule fired at
  merge. Office `/` and closet `/` will warn within days; that is the intended signal.
- **vfat is included** in filesystem rules, so mirror `/boot/firmware` (78%) will also warn.
- **cifs is included by request.** The arch/office `/mnt/nas/*` mounts report nas's free space,
  so a nas dataset crossing a threshold fires both its own alert and each cifs mount's. Accepted
  in exchange for seeing a share go unavailable or full.
- **fuseblk is excluded from alerts** (`arch /mnt/d`, 70% used): a local disk image with no SMART.
- **secu is scraped by its tailnet name**, `secu.ts.2143.me:9633` (100.64.0.25): `secu.local`
  stopped resolving via mDNS. github (`github.local:9633`) was simply missing from the job.
- **`/nix/store` is hidden everywhere**: it is a bind mount of `/` on every host and would
  duplicate the root row. Loop, dm, ram, sr and zram devices are hidden from I/O panels.

## Alerts

| Rule | Condition | For | Severity |
|---|---|---|---|
| `disk-filesystem-warning` | filesystem > 85% used | 15m | warning |
| `disk-filesystem-critical` | filesystem > 92% used | 5m | critical |
| `disk-smart-failing` | SMART overall status < 1 | 5m | critical |
| `disk-media-errors` | media errors increased in 1h | 0s | warning |
| `disk-wear` | NVMe wear > 90% | 1h | warning |
| `disk-zfs-errors` | ZFS data or device errors > 0 | 0s | critical |
| `disk-readonly` | filesystem mounted read-only | 5m | warning |

Rules use `noDataState: OK` and `execErrState: Error`, and route by their `severity` label to the
existing contact point. `zfs_pool_device_errors` has no series in this exporter build; the alert
stays silent rather than erroring, and the dashboard's stat shows 0.

## Traps

- **The write counter is `node_disk_written_bytes_total`.** `node_disk_write_bytes_total` does not
  exist in this node_exporter and silently returns nothing.
- **Temperature has one series per sensor.** `smartctl_device_temperature` carries
  `temperature_type` (`current`, `critical_limit_max`, `op_limit_max`, `drive_trip`); filter
  `temperature_type="current"` or the panel shows NVMe limit values (up to 90 °C) as drive
  temperature.
- **`count()` of an empty vector is empty, not 0.** Stat panels that expect zero use
  `... or vector(0)`; without it Grafana renders "No data", not 0.
- **Removed targets linger five minutes.** After the pite rebuild, `up{instance="secu.local:9633"}`
  still reported 0 for a few cycles — Mimir's instant-query lookback, not a duplicate scrape
  config. It ages out on its own.
- **big's two physical disks report capacity but no `smartctl_device_smart_status`** (LXD
  passthrough). They appear in the capacity table but not the status table; 12 status rows for 14
  disks is correct.
- **One disk reports no `current` temperature**, so 16 temperature series back 17 disks.

## Verification

- ConfigMaps exist in `observability`, labelled for the sidecars; `grafana-sc-dashboard` logged
  `Writing /tmp/dashboards/disks.json`, `grafana-sc-alerts` logged
  `Writing /etc/grafana/provisioning/alerting/disk-alerts.yaml`, and Grafana logged both
  provisioning passes finishing without error.
- Every panel expression and all seven alert expressions were run against Mimir before merging;
  all returned data and none crossed its threshold.
- After the pite rebuild: `up{job="smartctl"}` is 1 for all seven targets,
  `count(count by (instance, device)(smartctl_device_capacity_bytes > 60e9))` is 17 on 7 hosts,
  and the failing-drive and media-error stats are 0.
- Not verified here: the signed-in browser render (the Grafana API rejects anonymous calls).
  Sidecar writes plus clean provisioning logs prove the data path; the visual check is manual.

## How to extend

- A new host with disks: run `smartctl_exporter` on it, open 9633, add its name to pite's
  `smartctl` job, rebuild pite. No dashboard or alert change is needed.
- A new filesystem type: add it to the `FS` list in the panels and to `AF` in the filesystem
  rules; keep the two in step.
- A new ZFS pool: the pool rules are pinned to `zpool="tank"`; add a matcher or drop it to cover
  every pool.
