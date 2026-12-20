# SeaweedFS filer: fsync metadata writes under `/buckets/`

**Date:** 2026-12-19
**Status:** recovery done. The fsync rule has been live since 2026-12-20 01:12:53Z; it was applied by
hand before the hook Job could run. The hook has worked since 2026-12-20 04:40Z (see [Prevention](#prevention)).
**Scope:** SeaweedFS filer (`workloads/seaweedfs/`), Loki index objects in bucket `loki-chunks`.

## What broke

The filer stores metadata in leveldb2 on a single-replica Longhorn PVC on `nas`. By default it
writes without fsync, so an acknowledged S3 delete or create can sit unsynced. When `nas` or
Longhorn goes down uncleanly, the most recent metadata writes are lost. The volume servers
already applied the matching needle deletes, so the result is filer entries that point at
deleted needles. Reads of those entries return 500, while the S3 API still lists them.

It happened twice:

- **2026-12-13 ~02:17Z**: the filer leveldb reopened at 02:20:45Z (`journal@drop … zero header`).
  Four Loki index objects in `index_20710`, `index_20799` and `index_20800` were left dangling.
  `loki-backend-1` crashlooped for six days on its table-cache sync. Compaction and retention
  for `index_20799`/`index_20800` failed on `loki-backend-0`.
- **2026-12-19 22:46Z**: the filer pods churned while Longhorn CSI was unregistered, and `nas`
  rebooted at about 23:03Z. The Loki compactor's 22:46:53Z delete of a compaction source in
  `index_20806/fake/` was lost, and so was the new output it had written.

`fs.verify /buckets/loki-chunks/index` detects these entries (`needle not found`).

## Recovery (2026-12-19)

The volumes had not been vacuumed yet, so the tombstoned needle bytes were still in each volume
`.dat`. For each of the 5 dangling objects:

1. Read the needle's offset from `loki-chunks_<vol>.idx`.
2. Copy the bytes out with `dd` (skip = offset × 8 + 20, count = filer `FileSize`).
3. Check the size and md5 against the filer metadata.
4. PUT the bytes back to the same path through the filer HTTP API, which overwrites the entry
   in place.

No backups were used. `fs.verify` then reported 0 errors. Loki's compactor processed every
affected table at the next run, with no errors.

Not recovered: the `index_20806` index for 2026-12-19 22:30–22:46Z, whose source files and
compactor output were both lost in the second event.

## Prevention

`filer-conf-job.yaml` is an Argo CD PostSync Job. It runs
`fs.configure -locationPrefix=/buckets/ -fsync=true -apply`. In SeaweedFS 4.54 the path rule's
fsync flag:

- marks the context of `Filer.CreateEntry`, `UpdateEntry`, `EnsureDirectoryEntry` and
  `DeleteEntryMetaAndData` as sync-write, which applies to S3/gRPC clients as well as HTTP, so
  leveldb2 writes with `Sync: true`;
- also adds `?fsync=true` to volume needle writes under `/buckets/`.

**Cost:** one fsync per metadata change on the Longhorn volume, plus a synchronous write on
the volume server's ZFS pool for each upload. Expect some extra write latency for
Loki/Mimir/Tempo uploads. The workloads are small batched objects, so this should be
noticeable but well within limits. Watch the filer's S3 PUT latency after the change.

**The hook only runs on a full sync.** Argo CD runs PostSync hooks during a sync operation, and
adding a hook-only resource does not make the app OutOfSync. Auto-sync therefore never started
an operation after the merge. Two manual sync attempts on 2026-12-20 were replaced by
self-heal syncs scoped to `Deployment/seaweedfs-master`, and those skip hooks. So the rule was
applied by hand at 2026-12-20 01:12:53Z, using the Job's exact command and checks. It lives in the
filer store (`/etc/seaweedfs/filer.conf`) and survived the filer restart at 01:13:17Z. The Job re-applies it on the next full
sync, which happens when a commit changes `workloads/seaweedfs/`.

**The hook needs the component NetworkPolicy.** The first real hook runs (from 04:17:55Z) all
failed with `cannot connect to master seaweedfs-master:9333 within 30s`. The Job pod had no
`app` label, and `workloads/network-policies/seaweedfs.yaml` only admits SeaweedFS components to
the master and the filer's gRPC port. The failing hook left the `seaweedfs` app stuck in a
Running sync operation that retried the same revision. #353 labels the pod
`app: seaweedfs-filer-conf` and adds it to the component allowlist. The stuck operation had to
be ended (`argocd app terminate-op seaweedfs`) before auto-sync picked up the fix. The hook then
succeeded at 04:40Z. Any new pod that runs `weed shell` needs the same label treatment.

Check that the rule is present:
`printf 'fs.configure\n' | kubectl -n default exec -i deploy/seaweedfs-filer -- weed shell -master=seaweedfs-master:9333`
must list `"locationPrefix": "/buckets/"` with `"fsync": true`.

**Rollback:** remove the Job, then run
`printf 'fs.configure -locationPrefix=/buckets/ -delete -apply\n' | kubectl -n default exec -i deploy/seaweedfs-filer -- weed shell -master=seaweedfs-master:9333`.

## If it happens again

1. Run `fs.verify /buckets/<bucket>/<prefix>` in `weed shell` and list the `failed verify` paths.
2. For each path, find the live needle offset in `/data/<collection>_<vol>.idx`. The idx is a
   series of 16-byte records: key u64, offset u32 in 8-byte units, size u32; size `0xffffffff`
   marks a tombstone. Extract the bytes with `dd` and confirm the md5 matches the filer
   `?metadata=true` `Md5`.
3. Do this before any `volume.vacuum`, which destroys tombstoned bytes.
4. PUT the bytes back with `curl -X PUT --data-binary @file http://localhost:8888/buckets/...`.
5. Only if the bytes are gone: `fs.verify -pruneEntries <path>`, which removes the metadata and
   loses the object.
