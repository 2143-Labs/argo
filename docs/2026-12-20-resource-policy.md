# Resource policy: dynamic CPU, a memory limit on everything (2026-12-20)

**Status: IN FORCE.** Rolled out by #350, #351, #352, #355 and #356 on 2026-12-20, plus
`2143-Labs/status#32` for status-design. Closet's CPU requests had reached 10,956m of
11,000m (99%) while pods used ~1.2 cores; new pods could not schedule. This page records the
rules that replaced "static CPU shares for every pod", and why. Follow it when adding or
resizing a workload.

## The rules

| | CPU | Memory |
|---|---|---|
| General workloads (apps, games, platform charts) | request ≈ 1.25 × 7-day p95 use, **no limit** | **limit always set**; request may be lower |
| Stateful pods that must stay Guaranteed (CNPG Postgres, MariaDB, seaweedfs master/filer/volume, TeamSpeak, Home Assistant, redis-style caches) | request **=** limit, sized from the **30-day 1-minute peak**, not the 7-day p95 | request **=** limit |

- **Re-size a CPU request only when it is more than 2× off** its measured use; smaller
  drift is noise.
- **Memory limit for a container that had none:** `max(2 × 30-day RSS peak, peak + 64Mi)`.
  A container with no memory request gets one at its 7-day median RSS. A DaemonSet takes
  its quietest node's median, because one spec has to fit every node.

  > **Correction 2026-12-21.** RSS-based sizing was too low for one container.
  > longhorn-manager got 320Mi and was OOM-killed on closet (2026-12-20 08:07Z) with a
  > working set of 190–270Mi. It is now 640Mi limit / 256Mi request (#364). For a new
  > limit, also check the **working-set** peak (`container_memory_working_set_bytes`) and
  > keep the limit above it. A working set far above RSS is usually reclaimable page cache:
  > cert-manager's controller sits at 94% of its limit by working set but only 40Mi RSS,
  > and that is fine. A working set close to RSS is not.
  >
  > **Correction 2026-12-22.** longhorn-global-manager got 96Mi and all three replicas were
  > OOM-killed at 2026-12-21 07:17Z; working set runs 70–101Mi. It is now 256Mi limit /
  > 96Mi request (Forgejo argo #3). The CSI sidecars' 80Mi was also too tight (csi-provisioner
  > at 68Mi, csi-resizer at 62Mi) and is now 192Mi. Mimir has no container history for anything in
  > `longhorn-system`: Alloy drops that namespace from cAdvisor on purpose
  > (`workloads/alloy/values-prod.yaml`, the `longhorn-system` drop rule). Size Longhorn
  > containers from `kubectl top` sampled over time, and leave extra headroom.

- **Do not lower an existing memory limit** to meet this rule. #356 only added limits where
  there were none.

## Why CPU can float

Nothing evicts or kills a pod for using too much CPU. The kubelet has no CPU eviction signal,
and going over a CPU limit throttles instead of killing. Under contention a pod's share
follows its **request**, which is why requests must stay realistic and must not drop to ~0.
The kubepods cgroup itself has `cpu.max=max` on every node, so per-pod CPU limits never
protected the host. Measured weights: closet kubepods 430 vs system.slice 100;
arch kubepods 157 vs system.slice 400 and user.slice 1000.

What CPU starvation *can* still do:
- **Liveness probes** time out and the container restarts.
- **The node goes NotReady** and its pods are evicted after **40 s**
  (`default-not-ready-toleration-seconds=40`, `dotfiles/nixos/modules/k3s-net.nix`).

## Why memory is "limits only" and not request = limit everywhere

Request = limit at 1.2–1.5× the RSS peak did not fit: nas would have been at 117–188% of
allocatable and closet at 76–109%. John chose limits only on 2026-12-20. Memory requested
after #356: nas 93%, big 76%, closet 60%, arch 26%.

**Burstable with memory request = limit is not "evicted last" on this cluster.** k3s sets only
disk eviction thresholds (`imagefs.available<5%`, `nodefs.available<5%`). Because any explicit
threshold replaces the defaults, there is **no kubelet memory eviction at all**. Memory is
enforced only by the kernel:
- **A container goes over its own limit:** that container is OOM-killed, whatever its QoS class.
- **All pods on a node together reach node allocatable:** the kernel OOM killer picks by
  `oom_score_adj`. Guaranteed pods sit at −997, so they are effectively never picked.
  BestEffort pods sit at 1000, and Burstable pods at 873–999. A Burstable pod at its request
  scores about the same as a small BestEffort pod.

The node-wide case has never happened (closet kubepods peak 22.1 of 27.9 GiB,
`memory.events.local` oom 0). Once every container has a memory limit that fits, it cannot happen.
That is the protection, rather than any QoS class.

**No kubelet memory eviction threshold was added (decided 2026-12-20).** It would measure free
memory across the whole host, including the arch desktop (11.7 GiB in swap) and nas (lowest
free memory ~1.3 GiB). It would then evict pods because of host processes, and pods pinned to
that node would sit Pending. Revisit this only if a node-wide OOM ever occurs.

## Exceptions and gotchas

- **CNPG barman-cloud sidecar:** it keeps CPU request = limit, because otherwise the whole
  database pod drops out of Guaranteed. It shows heavy throttling (74–81%), but WAL archiving
  keeps up, so leave it.
- **Runtimes that size themselves from the CPU quota:** removing the limit can explode them.
  penpot-frontend's nginx started one worker per host CPU (64 on big) and OOM-looped at 512Mi
  until #352 pinned `PENPOT_HTTP_SERVER_WORKER_PROCESSES=1`. When you drop a CPU limit, check
  for nginx `worker_processes auto`, `GOMAXPROCS`, JVM `ActiveProcessorCount`, node/uvicorn
  worker counts and similar.
- **Frigate:** its `/dev/shm` (up to 2 Gi) is charged to the container's memory limit on top
  of process RSS. That is why the limit is 12Gi against an 8.6Gi RSS peak.
- **Argo CD:** its limits are hand edits in the vendored `bootstrap/argocd/install.yaml`.
  Re-apply them when re-vendoring (they are listed in that file's header).
- **Alloy:** the chart reads resources from `alloy.resources`. The old top-level block was
  ignored, and its 2Gi limit would have killed alloy (peak 2.2 GiB).
- **beyla on big:** a restart takes ~10 min, because the exiting process waits on the kernel
  to detach its uprobes. A Terminating beyla pod there is not stuck.
- **Excluded from these PRs:**
  - Agones game servers and batch Jobs;
  - Longhorn's `guaranteed-instance-manager-cpu` (12% per node);
  - k3s-bundled traefik (set in `dotfiles/nixos/closet-configuration.nix`), coredns,
    metrics-server and local-path;
  - Longhorn engine-image, driver-deployer and UI, which have no resources knob.

## Related changes the same day

- **Nonprod dropped (#345):** the 19 `*-nonprod` Applications and `argocd/nonprod` were deleted
  by hand. Leftovers outside this repo are tracked on board card "Nonprod drop: external
  leftovers".
- **Terraria stopped** at `replicas: 0` (#348); see `docs/terraria.md`.
- **Home Assistant** runs at 2Gi request = limit, Guaranteed (#344).
