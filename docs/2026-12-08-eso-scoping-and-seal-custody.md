# Secrets trust: per-namespace ESO identity, narrowed Secret readers, and seal-key custody

**Date:** 2026-12-07 (implemented), 2026-12-08 (legacy identity retired)
**Status:** implemented and verified. Card #165 closed.
**Scope:** the home k3s cluster (`closet`/`arch`/`nas` servers, `big` agent), OpenBao, External
Secrets Operator, the Traefik edge only where it concerns reader scope, and the four nodes that
hold the static seal key.

## 1. What changed

Before, one `ClusterSecretStore` authenticated ESO as the controller's own ServiceAccount with
the policy `eso-read` = `read consumers/data/*`, and its Kubernetes-auth role
(`external-secrets`) was cluster-wide. Any `ExternalSecret` in any namespace could read any
namespace's paths. Roughly ten cluster-wide Secret readers could also read the OpenBao static
seal key (a Kubernetes Secret) and the snapshot bucket credentials.

Now:

- **Per-namespace identity.** `ClusterSecretStore/openbao` uses referent Kubernetes auth: role
  `eso-namespaced` bound to ServiceAccount **`eso-reader` in the ExternalSecret's own
  namespace**. The policy `eso-ns` is templated on the login's ServiceAccount namespace and
  grants only `john2143-com/<ns>/*` and `edge/turn/<ns>`.
- **Shared domains**, each its own store, policy and role: `db-backup-home`, `db-backup-biz`,
  `mail`, `ntfy`, `registry`, `rots-preview`, `timestone`. A namespace may read domain `<d>`
  **iff** it contains ServiceAccount `eso-shared-<d>`.
- **Legacy identity retired.** Role `external-secrets` and policy `eso-read` are deleted; the
  old copies of moved secrets are gone from the vault.
- **Readers narrowed.** Grafana, Loki's rules sidecar, kube-state-metrics, KEDA and
  Longhorn-CSI lost their cluster-wide Secret access (see §5).
- **Seal key out of Kubernetes.** It lives only as agenix-encrypted files on closet, nas, big
  and arch, decrypted to `/run/openbao-seal/seal-v2`, mounted into the pods by `hostPath`.
  Secret `openbao-seal` and the `seal-v1` age file are deleted.

## 2. Why the shape is what it is

- **Key + snapshot = everything.** Raft snapshots are barrier-encrypted; anyone holding the
  static seal key *and* a snapshot can decrypt the vault offline. Keeping the key inside the
  cluster the vault protects, next to bucket credentials readable by ~10 cluster-wide Secret
  readers, made a compromised reader equivalent to a compromised vault.
- **Referent auth keeps one store.** Per-namespace `SecretStore` objects would mean ~60
  manifests to keep in step. Referent auth lets one ClusterSecretStore authenticate as an SA in
  the *consumer's* namespace, so the grant lives in Git as a ServiceAccount.
- **Domains, not wildcards.** Several workloads legitimately share one secret (database backup
  credentials, SMTP, ntfy, registry pull). Copying it per namespace invites drift; a shared
  domain with an explicit SA-shaped grant keeps one copy and a reviewable grant.

## 3. Identity model (source of truth: `scripts/bao-bootstrap.sh`)

Vault paths:

| prefix | read by |
|---|---|
| `consumers/data/john2143-com/<ns>/*` | `eso-ns` (login namespace `<ns>`) |
| `consumers/data/edge/turn/<ns>` | `eso-ns` (login namespace `<ns>`) |
| `consumers/data/shared/<d>/*` | `eso-shared-<d>` (holding SA `eso-shared-<d>`) |

Policies and roles written by the script:

- `eso-ns` — data read, metadata read+list, `sys/mounts` read+list, all templated on
  `identity.entity.aliases.<kubernetes-accessor>.metadata.service_account_namespace`.
- `eso-shared-<d>` — the same shape restricted to `shared/<d>/*`.
- `eso-namespaced` — `bound_service_account_names=eso-reader`,
  `bound_service_account_namespaces=*`, `token_ttl=1h`, `token_max_ttl=1h`.
- `eso-shared-<d>` — `bound_service_account_names=eso-shared-<d>`, namespaces `*`, ttl 1h.

**The ServiceAccount name *is* the credential.** A principal able to create `eso-reader` in
namespace X gains `john2143-com/X/*`; creating `eso-shared-<d>` gains that domain. Tenant
namespaces must deny ServiceAccount creation or reserve those names — tracked on #2004.

### Adding a namespace

1. Add `eso-reader` (and any domain SAs) to `workloads/secrets/eso-serviceaccounts.yaml`, or to
   the chart that owns the namespace (odoo and rots-web render their own).
2. Nothing else: the policy and role are already namespace-generic.

### Adding a domain

1. Add the name to `sharedDomains` in **both** `bootstrap/external-secrets/values-prod.yaml`
   and `values.yaml`.
2. Run `scripts/bao-bootstrap.sh` with an admin token (writes policy and role, reruns safely).
3. Put the ServiceAccount `eso-shared-<d>` in each namespace that may read it, via a reviewed
   manifest.
4. Point those ExternalSecrets at `ClusterSecretStore/openbao-shared-<d>` with key
   `shared/<d>/<path>`.

## 4. Operating the vault side

All three scripts read `sharedDomains` from `bootstrap/external-secrets/values-prod.yaml`.

- `scripts/bao-bootstrap.sh` — writes/reconciles `eso-ns`, `eso-shared-<d>` and the roles.
  `--retire-legacy` deletes role `external-secrets` and policy `eso-read`; it refuses while any
  ClusterSecretStore still logs in as that role.
- `scripts/bao-move-shared.sh` — copies the shared rows, refuses to overwrite a differing
  value, prints only hashes; `--delete-old [path…]` removes the old copy (for the ntfy row, just
  the moved field) after proving the new one matches.
- `scripts/verify-secrets.sh` — stores Ready, store/key scoping per ExternalSecret, SA presence
  per `(namespace, store)`, and the capability matrix (mints short-lived tokens and checks
  allow/deny).

An admin token is the OIDC `openbao-admin` login (`bao login -method=oidc`,
`BAO_ADDR=https://openbao.ts.2143.me`). Prefer a short TTL; `--retire-legacy` was run with a
30-minute scoped token.

## 5. Cluster-wide Secret readers

Narrowed: Grafana (`rbac.namespaced`, dashboards/alerts/contact point all in `observability`),
Loki (rules sidecar off; alert rules live in the Mimir ruler), kube-state-metrics
(`collectorsExclude: [secrets]`), KEDA (`permissions.operator.restrict.secret`),
Longhorn-CSI (`allowControllerSecretAccess: false`).

Kept, each for a stated reason: argocd controller/server/applicationset, cert-manager, ESO,
cnpg-operator, plugin-barman-cloud, reloader, twc, Longhorn manager, traefik, istiod,
istio-reader, and the cluster-admin bindings (`default/admin`, `kube-system/helm-traefik`,
`longhorn-system/longhorn-support-bundle`).

Known exception: **Alloy** retains the chart's cluster-wide Secret rule although no config uses
`remote.kubernetes.secret`. Follow-up card #740.

## 6. Seal-key custody

- Files: `~/dotfiles/secrets/home-openbao-seal-v2.age`, recipients limited to the four key-holder
  hosts (`~/.ssh/age` on each) — not the SSH host key, and not office.
- Module: `dotfiles/nixos/modules/home-openbao-seal.nix` decrypts to
  `/run/openbao-seal/seal-v2` (`0440 root:openbao-seal`, gid 64100 numerical).
- Pods: `apps/openbao.yaml` mounts `/run/openbao-seal` as `hostPath: {type: Directory}`, sets
  `supplementalGroups: [64100]`, and node-affinity restricts servers to arch/big/closet/nas.
- Live config names only `current_key_id = "seal-v2"`; `Sealed false`, seal type `static`.

**Rotation procedure** (static seal supports a pair): set `current_key_id/current_key` to the
new key and `previous_key_id/previous_key` to the current one, roll out, confirm every pod
unseals (OpenBao rewraps entry keys with the current key), then take a snapshot and remove the
`previous_*` lines in a second change, rolling out again. That second rollout is the proof the
rewrap happened — do not delete the old key until it passes.

**Retention:** `seal-v1` stays in the password manager until **2027-01-07**. Raft snapshots
taken before the rotation are wrapped by v1, and S3 expires them after 30 days.

Failure modes: a pod stuck `ContainerCreating` means the hostPath is missing on that node (the
module did not deploy); a pod `NotReady` with a missing-key error means the key file or id does
not match the config. The rolling update halts with 2/3 still serving, so revert the manifest
rather than hand-editing.

## 7. Verification

`scripts/verify-secrets.sh` passes `21 passed, 0 failed` with all stores `Ready=True`.

The isolation proof (rerun on request): a throwaway namespace holding `eso-reader` and an
ExternalSecret for `default/headscale-oidc` fails with 403; a shared-domain ExternalSecret with
no `eso-shared-<d>` SA fails on the missing ServiceAccount. Both leave no Secret behind.

## 8. Related

- Cards: #165 (this work, closed), #740 (Alloy reader), #168 (k3s secrets at rest), #2004
  (tenant ServiceAccount caveat).
- Moves table and providers: `docs/2026-09-13-secrets-inventory.md` (historical dates; the
  current truth is the scripts and the manifests).
- DOKS equivalent: `docs/2026-11-11-doks-openbao-auth.md`.
