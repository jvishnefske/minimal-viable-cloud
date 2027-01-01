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
| `operator/` | Kustomization over the unmodified upstream release manifest `cnpg-1.31.0.yaml` (CRDs, RBAC, webhooks, `cnpg-controller-manager`), controller image pinned by digest. The manifest is not committed: `ci/manifests.lock` pins it by sha256 and `python -m harness.upstream_manifests fetch` downloads and verifies it |
| `cluster/` | `example-db` namespace, 3-instance `Cluster` (`example-pg`), and a `psql` smoke Job reading the generated Secret |
| `backup/` | Kustomize overlay on `cluster/` adding S3 `barmanObjectStore` WAL archiving (30-day retention) and a daily `ScheduledBackup` |
| `restore/` | Standalone DR / Point-in-Time Recovery (PITR) bundle bootstrapping `example-pg-restored` from S3 + a `psql` verification Job |

## Deploy

The fetch refuses a download whose sha256 differs from the lock and leaves nothing behind. Offline,
restore it from the airgap bundle instead (`scripts/prepare_airgap_bundle.py` stores it in
`airgap-bundle/upstream-manifests/`): `python -m harness.upstream_manifests fetch --offline`
(set `MVC_BUNDLE_DIR` when the bundle is not at `airgap-bundle/`).

CRDs are larger than the 256 KiB client-side-apply annotation limit, so the operator needs
**server-side apply** (Flux does this by default). The `Cluster` CRD must exist before the cluster
manifests, so apply (or Flux-order) them in two steps:

```bash
python -m harness.upstream_manifests fetch   # pinned CNPG release manifest, sha256-verified
kubectl apply --server-side -k manifests/examples/cnpg-postgres/operator
kubectl -n cnpg-system rollout status deploy/cnpg-controller-manager
kubectl apply -k manifests/examples/cnpg-postgres/cluster
kubectl -n example-db wait --for=condition=Ready cluster/example-pg --timeout=10m
kubectl -n example-db logs job/example-pg-smoke
```

With Flux, make the database a separate `Kustomization` with `dependsOn` the operator one, the same
way `mvc-app` depends on `mvc-infra`. [manifests/examples/flux-oci-cnpg/](../manifests/examples/flux-oci-cnpg/)
does exactly that with two cosign-verified OCI artifacts; see [flux-oci-examples.md](flux-oci-examples.md).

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

Then set `tag`, `asset` and `sha256` of `[manifests.cnpg_operator]` in `ci/manifests.lock`, update
`operator/kustomization.yaml` (resource file name, `newTag`, and `digest`) and the
`tests/test_unit_cnpg_example.py` version assertion, and run `python -m harness.upstream_manifests
fetch`. `tests/test_unit_upstream_manifests.py` checks that the lock, the kustomization and the
controller tag agree.
