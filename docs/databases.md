# Databases on MVC: CloudNativePG (PostgreSQL)

MVC ships one worked database example: an HA PostgreSQL cluster run by the
[CloudNativePG](https://cloudnative-pg.io) (CNPG) operator, in
[manifests/examples/cnpg-postgres/](../manifests/examples/cnpg-postgres/). It is **not** part of
`mvc-infra` / `mvc-app`; copy it into your own overlay when a service needs a database.

## Why CNPG

- Purpose-built for PostgreSQL on Kubernetes: streaming replication, automated failover and
  primary promotion, rolling minor/major updates, backup and point-in-time recovery (PITR).
- Works with plain ReadWriteOnce block volumes (cloud disks, local-path): each instance owns its
  own PVC, so there is no shared-storage failure domain and no fragile primary/replica chart.
- Stable Services: `<cluster>-rw` (primary), `<cluster>-ro` (replicas), `<cluster>-r` (any).
- **Credentials generated at provisioning:** with `bootstrap.initdb` and no `secret:`, the operator
  creates a random password once and stores it in Secret `<cluster>-app` (`username`, `password`,
  `host`, `port`, `dbname`, `uri`, `jdbc-uri`, `pgpass`). It is never regenerated on reconcile, and
  nothing sensitive lives in git. This is the standard fix for apps (MediaWiki, Talk, ...) that
  otherwise need a hand-made DB-password Secret.

## Layout

| Path | Purpose |
|---|---|
| `flux/` | Flux objects: `cnpg-operator` pulls the unmodified upstream release manifest `cnpg-1.31.0.yaml` (CRDs, RBAC, webhooks, `cnpg-controller-manager`) as an OCI artifact pinned by digest and runs the controller image by digest; `example-db` (`cluster/`, cosign-verified) `dependsOn` it. No operator manifest is committed: `ci/manifests.lock` pins the release asset by sha256 and its artifact by digest |
| `cluster/` | `example-db` namespace, 3-instance `Cluster` (`example-pg`), and a `psql` smoke Job reading the generated Secret |
| `backup/` | Kustomize overlay on `cluster/` adding S3 `barmanObjectStore` WAL archiving (30-day retention) and a daily `ScheduledBackup` |
| `restore/` | Standalone DR / Point-in-Time Recovery (PITR) bundle bootstrapping `example-pg-restored` from S3 + a `psql` verification Job |

## Deploy

CRDs are larger than the 256 KiB client-side-apply annotation limit, so the operator needs
**server-side apply** (Flux does this by default), and the `Cluster` CRD must exist before the
cluster manifests. [flux/](../manifests/examples/cnpg-postgres/flux/) handles both: Flux pulls the
operator by digest, waits for it, then applies the database, the same way `mvc-app` depends on
`mvc-infra`. Mirroring the operator artifact, signing the database artifact and the airgap steps are
in [flux-oci-examples.md](flux-oci-examples.md):

```bash
kubectl apply -k manifests/examples/cnpg-postgres/flux
flux reconcile kustomization example-db --with-source --timeout=16m
kubectl -n example-db logs job/example-pg-smoke
```

Without Flux, fetch the same pinned release manifest and apply in two steps. The fetch refuses a
download whose sha256 differs from the lock and leaves nothing behind; offline it copies from the
airgap bundle (`airgap-bundle/upstream-manifests/`, or `MVC_BUNDLE_DIR`) with `--offline`. This
path runs the controller image by the release's tag, not by digest:

```bash
python -m harness.upstream_manifests fetch   # pinned CNPG release manifest, sha256-verified
kubectl apply --server-side -f manifests/examples/cnpg-postgres/upstream/cnpg-1.31.0.yaml
kubectl -n cnpg-system rollout status deploy/cnpg-controller-manager
kubectl apply -k manifests/examples/cnpg-postgres/cluster
kubectl -n example-db wait --for=condition=Ready cluster/example-pg --timeout=10m
kubectl -n example-db logs job/example-pg-smoke
```

## High availability notes

- `instances: 3` = 1 primary + 2 replicas with `postgresql.synchronous` (`any 1`): a commit waits
  for one replica, so a failover loses no acknowledged writes. The operator creates the
  PodDisruptionBudgets.
- Pod anti-affinity is `preferred` on `kubernetes.io/hostname` so the example still schedules on a
  single-node dev cluster. On a real multi-node / multi-AZ cluster switch to `required` and use
  `topology.kubernetes.io/zone`.
- Set `storage.storageClassName` to your cloud block-storage class (RWO). Pair with
  `volumeBindingMode: WaitForFirstConsumer` so each volume lands in its pod's zone.

## Istio

The `example-db` namespace is labelled `istio-injection: disabled`: the operator talks to each
instance's status port directly and replication is raw TCP, which a STRICT-mTLS sidecar breaks.
Application namespaces stay injected and connect to `example-pg-rw.example-db.svc`; if their
egress policy requires mTLS, add a `PERMISSIVE` `PeerAuthentication` scoped to `example-db` (or use
TLS to PostgreSQL itself, which CNPG enables by default with an operator-managed CA).

## Backups and PITR

Not enabled in the bare `cluster/` base (it requires an S3-compatible object store). Use the
`backup/` overlay (`barmanObjectStore` + `ScheduledBackup`) and `restore/` PITR bundle documented in
[docs/backup-recovery.md](backup-recovery.md). Without it, losing all PVCs loses the data: treat the
bare `cluster/` example as non-durable until `backup/` is configured.

## Upgrading the operator

```bash
v=1.31.1
curl -fsSL -o /tmp/cnpg-$v.yaml \
  https://github.com/cloudnative-pg/cloudnative-pg/releases/download/v$v/cnpg-$v.yaml
sha256sum /tmp/cnpg-$v.yaml
```

Then set `tag`, `asset` and `sha256` of `[manifests.cnpg_operator]` in `ci/manifests.lock`, run
`python -m harness.upstream_manifests mirror --registry <registry>` (it reports the new artifact
digest in its mismatch error), and put that digest in the lock's `oci_digest` and in
`flux/cnpg-operator.yaml` (`spec.ref.digest`) together with the controller `newTag` and image
`digest`. Update the version assertions in `tests/test_unit_cnpg_example.py` and
`tests/test_unit_upstream_manifests.py`; `tests/test_unit_cnpg_flux.py` checks that the lock, the
Flux objects and the release manifest's controller image agree.
