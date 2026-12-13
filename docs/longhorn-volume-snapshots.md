# Longhorn: a manual volume snapshot before a change

Longhorn snapshots are copy-on-write, so one costs a few MB and seconds even on a
40 GB volume. Take one before anything you cannot undo from git: a stateful image
bump (Home Assistant's recorder DB migrates on start and a downgrade will not run
it backwards), a chart that rewrites its data directory, a hand edit under a PVC.

## You usually already have a restore point

Every volume in the `default` recurring-job group (`recurring-job-group.longhorn.io/default:
enabled`) is backed up nightly by the `nightly-backup` job — `0 3 * * *`, count-based
retention of 30 — and PVCs annotated `offsite.backup/enabled: "true"` are mirrored to
B2 weekly by `offsite-volumes` on the NAS (see [offsite-data.md](offsite-data.md)).
A manual snapshot buys you the writes since 03:00, nothing more.

## Create one

Longhorn v1.13 exposes the snapshot actions over its manager API, which listens on the
manager pod's IP only:

```bash
V=pvc-374214a1-74f2-4143-8c88-3bedafa66f0b          # the volume name, not the PVC name
POD=$(kubectl -n longhorn-system get pods -l app=longhorn-manager \
        --field-selector spec.nodeName=closet -o jsonpath='{.items[0].metadata.name}')
IP=$(kubectl -n longhorn-system get pod "$POD" -o jsonpath='{.status.podIP}')

kubectl -n longhorn-system exec "$POD" -- curl -s -XPOST \
  "http://$IP:9500/v1/volumes/$V?action=snapshotCreate" \
  -H 'Content-Type: application/json' \
  -d '{"name":"pre-ha-2026-12-2","labels":{"purpose":"pre-upgrade"}}'
```

The response is the snapshot object; `"parent"` names the snapshot it was taken
against and `"size"` is the increment.

Verify it before you proceed with the change:

```bash
kubectl -n longhorn-system get snapshots.longhorn.io pre-ha-2026-12-2 \
  -o jsonpath='{.status.readyToUse}{"\n"}'          # true
```

The volume's `actions` map also carries `snapshotDelete` for removing it once the
change has settled; otherwise leave it for Longhorn's snapshot count to absorb.

## Pitfalls

- **The action is `snapshotCreate` in v1.13, not `snapshot`.** `?action=snapshot` returns the
  volume JSON (the unknown query is ignored) and a PUT returns `404 page not found`. To
  discover what is actually available, `GET /v1/volumes/$V` and read the `actions` map.
- **`kubectl port-forward svc/longhorn-backend 9500:9500` does not work** — port-forward
  dials `127.0.0.1:9500` inside the pod netns and the manager does not bind there. Run
  `curl` inside the manager pod against its pod IP, or from any pod in the cluster against
  `http://longhorn-backend.longhorn-system:9500`. `svc/longhorn-frontend:80` proxies the UI
  only and 404s on `/v1/`.
- **Do not hand-create a `snapshot.longhorn.io` CR.** The CR is a record of a snapshot on the
  engine, not a request: nothing is created, and the manager deletes the orphan CR within
  seconds, which looks exactly like a snapshot that silently failed.

## Restoring

The volume's actions map carries `snapshotRevert`. Reverting is destructive and was not
exercised while writing this guide — drive it from the Longhorn UI with the workload
stopped rather than from muscle memory, and for a container that migrates its own data
(the HA recorder DB, a Postgres data directory) restoring the volume is the only way
back, since the newer image version refuses or misreads the old format only after the
migration has run.
