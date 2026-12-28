# Adding a Secret

Application secrets live in OpenBao and are rendered into ordinary Kubernetes
`Secret`s by External Secrets Operator (ESO). Workloads reference the rendered
`Secret` by name, exactly as before — nothing in a Deployment, StatefulSet or
chart needs to change. Adding a secret is three steps: seed it, declare an
`ExternalSecret`, verify.

## 1. Where secrets live

KV v2 mount **`consumers`**. Keys are namespaced by the consuming cluster and
then mirror the Kubernetes identity, so the vault path and the cluster object
correlate trivially:

```
consumers/data/john2143-com/<namespace>/<secret-name>
```

For the home cluster the scope segment is `john2143-com`, so
`default/frigate-creds` lives at `consumers/data/john2143-com/default/frigate-creds`.

**The path is only readable by that namespace.** ESO logs in as ServiceAccount
`eso-reader` *in the ExternalSecret's namespace*, and the policy allows
`john2143-com/<that namespace>/*` plus `edge/turn/<that namespace>`. A namespace
without `eso-reader` cannot read its own paths; see §3.

A secret several namespaces legitimately share does **not** belong under a
namespace. It belongs to a **domain** at `consumers/data/shared/<domain>/<name>`,
read through `ClusterSecretStore/openbao-shared-<domain>` by any namespace that
holds ServiceAccount `eso-shared-<domain>`. The domains are listed in
`bootstrap/external-secrets/values-prod.yaml`, and
`2026-12-08-eso-scoping-and-seal-custody.md` has the full model and the procedure
for adding one.


The mount's other scope is `hero-rehab`, consumed by an out-of-repo sync in the
**timestone** cluster. That scope has a different shape — `hero-rehab/<name>`,
with no namespace segment — because it mirrors that deployment's own identities
rather than this cluster's. Do not invent a namespace segment there.

## 2. Seed the value

Never commit a value, never pass one as a CLI argument (it lands in shell
history), and never echo one to a terminal.

The file passed to `@` must be **JSON** — `@` is parsed as JSON, not as
`key=value` lines, and a plain `KEY=value` file fails with
`Failed to parse K=V data: invalid character 'A' looking for beginning of value`.
Build the JSON in a file on tmpfs so the value never reaches the repo, and shred
it afterwards:

```fish
set -l f (mktemp /dev/shm/seed-XXXXXX)
printf '{"KEY":"value"}' > $f        # or edit $f directly, so the value stays out of argv
bao kv put -mount=consumers john2143-com/<ns>/<name> @$f
shred -u $f
```

JSON also handles values that a `key=value` file could not carry — newlines and
non-UTF8 bytes go in as `\n` and `\uXXXX` escapes:

```fish
printf '{"CERT":"-----BEGIN CERTIFICATE-----\\nMIIB...\\n-----END CERTIFICATE-----\\n"}' > $f
```

If the value already exists as a Kubernetes `Secret`, re-encode it instead of
retyping it — this is how the original migration seeded all 26:

```fish
kubectl get secret -n <ns> <name> -o json | jq '.data | map_values(@base64d)' > $f
bao kv put -mount=consumers john2143-com/<ns>/<name> @$f
shred -u $f
```

**The `-mount=` form is not optional decoration.** The `kv` CLI appends `data/`
itself, so `bao kv put consumers/data/<key>` writes one level too deep to
`consumers/data/data/<key>` — where ESO will never read it and where the value
silently becomes a dead copy.

### Adding a key to a secret that already exists

`bao kv put` **replaces the whole entry**. Putting only the new key drops every
other key at that path, and because ESO extracts the entry whole with
`creationPolicy: Owner`, that loss reaches the rendered `Secret`. Use
`bao kv patch`, which merges:

```fish
set -l f (mktemp /dev/shm/seed-XXXXXX)
printf '{"NEW_KEY":"value"}' > $f
bao kv patch -mount=consumers john2143-com/<ns>/<name> @$f
shred -u $f
```

A token without the `patch` capability still works — the CLI warns
`we recommend that you add the "patch" capability` and falls back to a
read/local update/write. That merges correctly but is not atomic against a
concurrent writer, so grant `patch` on the path when convenient. Adding the
`SONOFF_DINING_ROOM_WINDOW_*` camera keys to `frigate-creds` on 2026-12-10 went
this way; verify the result with §4.

## 3. Declare the ExternalSecret

Add one file per secret at `workloads/secrets/<ns>-<name>.yaml`. Its namespace must
already contain ServiceAccount `eso-reader` — add it to
`workloads/secrets/eso-serviceaccounts.yaml`, or use the chart that owns the
namespace (odoo and rots-web render their own). For a shared secret, use
`name: openbao-shared-<domain>`, key `shared/<domain>/<name>`, and make sure the
namespace holds `eso-shared-<domain>`.

```yaml
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: <name>
  namespace: <ns>
spec:
  refreshInterval: 10m
  secretStoreRef:
    name: openbao
    kind: ClusterSecretStore
  target:
    name: <name>
    creationPolicy: Owner
  dataFrom:
    - extract:
        key: john2143-com/<ns>/<name>
```

`target.name` **must** equal the Secret name the workload already consumes —
that is what keeps the migration invisible to the workload. The `secrets`
Application (`apps/secrets.yaml`) owns the whole `workloads/secrets/` directory
as a single app; that is deliberate, because some secret names exist in more
than one namespace and per-workload apps would let one app's prune delete a
Secret a neighbour still reads.

## 4. Verify before trusting it

**`creationPolicy: Owner` makes ESO replace the target Secret**, so a partial or
empty KV entry silently destroys keys the workload still needs. Compare the key
sets before trusting the rendered `Secret`:

```fish
kubectl get secret -n <ns> <name> -o json | jq -r '.data|keys[]' | sort
bao kv get -mount=consumers -format=json john2143-com/<ns>/<name> | jq -r '.data.data|keys[]' | sort
```

The two lists must be identical. Check key sets only — **do not** print values.
The `kv` CLI appends `data/` itself, so the key here carries no `data/` prefix;
`-mount=consumers data/<key>` reads `consumers/data/data/<key>` and reports
`No value found`.

## 5. Make rotation reach the pod

Add the Reloader annotation to the **pod template** of every consumer:

```yaml
spec:
  template:
    metadata:
      annotations:
        reloader.stakater.com/auto: "true"
```

`spec.template.metadata.annotations` — *not* the workload's top-level
`metadata.annotations`, which is inert and was a live bug in `listen-brick`. For
a Helm-managed consumer, set it through the chart's `podAnnotations` value
rather than editing a rendered file.

A workload that starts referencing a **new** key before ESO's next refresh fails
to start: the key is not in the rendered `Secret` yet, so the pod sits in
`CreateContainerConfigError` until the refresh lands (up to `refreshInterval`).
Forcing the refresh is one annotation, not a ten-minute wait:

```fish
kubectl annotate externalsecret -n <ns> <name> force-sync=(date +%s) --overwrite
```

Rotating an existing value is not the same job as adding one: the credential has
to be valid in both places during the changeover. `2026-11-09-seaweedfs-s3-credential-rotation.md`
works through that pattern (issue alongside the old value, move the consumers,
verify, then retire) and documents `scripts/seaweedfs-rotate.py`, which automates
it for the SeaweedFS identities.

### Rotating the CrowdSec registration token

`crowdsec/crowdsec-lapi-secrets` holds `csLapiSecret` and `registrationToken`. Agents
use the token only to register, so it can be replaced without an overlap. Traefik
fails open while CrowdSec restarts. Patch only the token:

```fish
openssl rand -hex 24 | jq -Rc '{registrationToken: .}' | bao kv patch -mount=consumers -method=rw john2143-com/crowdsec/crowdsec-lapi-secrets - >/dev/null
kubectl annotate externalsecret -n crowdsec crowdsec-lapi-secrets force-sync=(date +%s) --overwrite
# wait until `kubectl -n crowdsec get pods` shows a new LAPI pod, then:
kubectl -n crowdsec rollout status deploy/crowdsec-lapi
```

Reloader restarts LAPI, AppSec and the agents together. A pod that registers while the
old LAPI still answers is refused and stays stuck: once LAPI is ready, delete any agent
or AppSec pod that is not `Ready`. Then `cscli machines list` in the LAPI pod must show
a fresh heartbeat for every agent. Undo with `bao kv rollback -mount=consumers -version=<n>`
and the same `force-sync`.

## 6. Rules

- Never commit a secret value. This repository is **public**.
- Never pass a value as a CLI argument or echo one to the terminal.
- Always use the `-mount=` form of `bao kv put` and `bao kv patch`; to add a key
  to an existing entry, `patch` — never `put`.
- Always verify key parity before trusting a rendered Secret, and always put the
  Reloader annotation on the pod template.

See `2026-12-08-eso-scoping-and-seal-custody.md` for the current design record (identity
model, domains, seal-key custody). `2026-09-13-secrets-inventory.md` §6 is the
historical record of the migration: the store and policy as first built, what is
deliberately *not* in OpenBao (CNPG credentials, cert-manager TLS, OpenBao's own
bootstrap secrets), and the known gaps — including that `refreshInterval: 10m` means a changed value reaches the rendered
Secret within about ten minutes and the workload on the next Pod restart, and
that every rotation currently rolls a workload twice.
