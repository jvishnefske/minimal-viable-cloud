# Backup & Disaster Recovery on MVC

Because MVC uses **gitless GitOps** (Flux pulling versioned OCI artifacts), your cluster configuration, Kubernetes manifests, and container images are already recoverable from Git and your OCI registry.

What you **do** lose if every node or PVC dies are four things:

| Layer | What lives here | How MVC backs it up | Typical RPO |
|---|---|---|---|
| **1. Cluster state (etcd)** | Generated Secrets (e.g. CNPG `*-app` passwords), CR status, leases | k3s built-in S3 etcd snapshots (`mvc.k3s.etcdBackup`) | 6 hours (configurable) |
| **2. RDBMS (PostgreSQL)** | Application database rows, schema, WAL | CloudNativePG `barmanObjectStore` + `ScheduledBackup` + PITR | Seconds–minutes (continuous WAL) |
| **3. File PVCs** | Uploads, media, non-DB volumes (e.g. MediaWiki `images/`) | VolSync (`ReplicationSource` via Restic/Kopia to S3) | 1–24 hours |
| **4. Break-glass secrets** | S3 backup keys, SOPS/age key, DNS API token, offline root CA | Stored outside the cluster (password manager / encrypted USB) | Static (rotate on compromise) |

> **Verification rule:** An untested backup is not a backup. Run the [Restore Drill](#5-quarterly-restore-drill) against a throwaway cluster before trusting any production bucket.

---

## 1. The Break-Glass Kit (Store Outside the Cluster)

Any operator — including a backup volunteer when the primary maintainer is away — must be able to rebuild from zero using only Git + this kit (kept in a shared password manager or offline encrypted USB):

1. **S3 backup credentials** (read/write key for active cluster, or separate read-only key for DR drills) + bucket name, endpoint URL, and region.
2. **k3s cluster token** (and etcd encryption config if Secrets encryption at rest is enabled).
3. **Out-of-band secrets** that cannot be generated in-cluster (e.g. Cloudflare API token, SOPS/age decryption key, SMTP credentials).
4. **Offline Root CA** (if using three-layer PKI; see [hybrid-cloud.md](hybrid-cloud.md)).

Nothing in the break-glass kit is ever committed to Git or placed in `/nix/store`.

---

## 2. Layer 1: k3s Embedded-etcd Snapshots to S3

The NixOS control-plane module ([iac/nixos/k3s-server.nix](../iac/nixos/k3s-server.nix)) exposes optional `mvc.k3s.etcdBackup` settings that wire k3s's built-in S3 snapshotter.

### Enable

1. Provision a root-only runtime credentials file on each control-plane node (e.g. `/run/secrets/k3s-etcd-s3.env`, mode `0600`, **never** inside `/nix/store`):

```ini
AWS_ACCESS_KEY_ID=<key-id>
AWS_SECRET_ACCESS_KEY=<secret-key>
```

2. Enable the module options on your NixOS control-plane nodes:

```nix
mvc.k3s.etcdBackup = {
  enable = true;
  scheduleCron = "0 */6 * * *"; # every 6h UTC
  retention = 28;               # 7 days
  s3Endpoint = "nyc3.digitaloceanspaces.com"; # or <acct>.r2.cloudflarestorage.com
  s3Region = "nyc3";            # "auto" for Cloudflare R2
  s3Bucket = "mvc-cluster-backups";
  s3Folder = "k3s-etcd";
  s3CredentialsFile = /run/secrets/k3s-etcd-s3.env;
};
```

Take an on-demand snapshot and verify it lands in S3:

```bash
sudo k3s etcd-snapshot save --name manual-pre-upgrade
sudo k3s etcd-snapshot ls
```

### Restore etcd from S3

Use this when quorum is permanently lost or you are rebuilding on fresh control-plane nodes:

1. Stop k3s on all control-plane servers (`sudo systemctl stop k3s`).
2. On the **init** server only, restore the chosen snapshot from S3:

```bash
sudo k3s server \
  --cluster-reset \
  --etcd-s3 \
  --etcd-s3-endpoint=nyc3.digitaloceanspaces.com \
  --etcd-s3-region=nyc3 \
  --etcd-s3-bucket=mvc-cluster-backups \
  --etcd-s3-folder=k3s-etcd \
  --cluster-reset-restore-path=<snapshot-name-from-ls>
```

3. Start k3s normally on the init server (`sudo systemctl start k3s`), confirm `kubectl get nodes` is Ready, then wipe `/var/lib/rancher/k3s/server/db` on the remaining 2 control-plane servers and start k3s so they rejoin the restored etcd cluster.

---

## 3. Layer 2: RDBMS Backup & Point-in-Time Recovery (CloudNativePG)

etcd snapshots do **not** capture PostgreSQL data. MVC ships ready-to-use Kustomize overlays alongside the CloudNativePG example ([docs/databases.md](databases.md)):

- [manifests/examples/cnpg-postgres/backup/](../manifests/examples/cnpg-postgres/backup/) — overlays `barmanObjectStore` (continuous WAL archiving + 30-day retention) and a daily `ScheduledBackup` (`example-pg-daily`, 03:00 UTC) onto `example-pg`.
- [manifests/examples/cnpg-postgres/restore/](../manifests/examples/cnpg-postgres/restore/) — bootstraps a fresh 3-instance cluster (`example-pg-restored`) from that S3 archive (latest WAL or exact PITR timestamp) and runs a post-restore `psql` verification Job.

### Enable RDBMS Backups

1. Create the S3 credentials Secret out of band (never in Git):

```bash
kubectl -n example-db create secret generic example-pg-backup-s3 \
  --from-literal=ACCESS_KEY_ID='<key-id>' \
  --from-literal=ACCESS_SECRET_KEY='<secret-key>'
```

2. Patch `destinationPath` and `endpointURL` in your site overlay for your S3 provider (DigitalOcean Spaces, Cloudflare R2, Backblaze B2, AWS S3, or MinIO), then apply:

```bash
kubectl apply -k manifests/examples/cnpg-postgres/backup
kubectl -n example-db get scheduledbackup,backup
```

Trigger a manual base backup at any time (for example, before a schema migration):

```bash
kubectl cnpg backup example-pg -n example-db
```

### Restore & Point-in-Time Recovery (PITR)

To recover after total PVC loss — or to rewind to the exact second before an accidental `DROP TABLE` / bad migration:

1. Ensure the CNPG operator is running and Secret `example-pg-backup-s3` exists in `example-db` with read access to the bucket. To deploy the operator with Flux, apply [flux/cnpg-operator.yaml](../manifests/examples/cnpg-postgres/flux/cnpg-operator.yaml) (release manifest pulled by digest). Without Flux, fetch the pinned release manifest with `python -m harness.upstream_manifests fetch` (from GitHub, or from the airgap bundle with `--offline`), then `kubectl apply --server-side -f manifests/examples/cnpg-postgres/upstream/cnpg-1.31.0.yaml` (see [databases.md](databases.md#deploy)).
2. For **latest state**, apply `restore/` directly. For **PITR**, uncomment `spec.bootstrap.recovery.recoveryTarget.targetTime` in [cluster-restore.yaml](../manifests/examples/cnpg-postgres/restore/cluster-restore.yaml) (UTC timestamp, `exclusive: true`).
3. Apply and wait for the restored cluster + verification Job:

```bash
kubectl apply -k manifests/examples/cnpg-postgres/restore
kubectl -n example-db wait --for=condition=Ready cluster/example-pg-restored --timeout=15m
kubectl -n example-db logs job/example-pg-restore-verify
```

4. Once verified, point your application at `example-pg-restored-rw` (and `example-pg-restored-app` Secret, or restore the original `example-pg-app` password into the cluster) and retire the damaged cluster.
5. Re-enable `spec.backup` on the restored cluster so WAL archiving resumes immediately (use a fresh `serverName` or path so it does not collide with the old timeline).

### Logical Backup / Restore Fallback (`pg_dump` / `pg_restore`)

Physical S3/WAL backups are tied to the PostgreSQL major version. Keep logical dumps for cross-major-version upgrades or migrating off/onto managed databases (e.g. DigitalOcean Managed Postgres):

```bash
# Dump from the read-only replica Service (avoids primary load)
kubectl -n example-db exec deploy/your-app -- \
  pg_dump --format=custom --no-owner --no-acl "$DATABASE_URI" > app.dump

# Restore into a target database
pg_restore --clean --if-exists --no-owner --no-acl --dbname="$TARGET_URI" app.dump
```

---

## 4. Layer 3: File PVCs (Non-Database State)

For non-database ReadWriteOnce volumes (such as MediaWiki `images/` uploads):

- **Preferred (GitOps-native): [VolSync](https://volsync.readthedocs.io/)** with Restic or Kopia to the same S3 bucket. Declare one `ReplicationSource` per PVC and restore with a `ReplicationDestination` — Flux already owns all the Kubernetes manifests, so you only back up the volume bytes.
- **Alternative: [Velero](https://velero.io/)** if you want single-tool namespace + PVC snapshots. Heavier than VolSync and overlaps with GitOps for stateless resources.

---

## 5. Quarterly Restore Drill

Run this against a throwaway cluster (or a separate namespace) at least once per quarter and whenever you change S3 providers or PostgreSQL major versions:

1. Verify `k3s etcd-snapshot ls` shows snapshots newer than 6 hours in S3.
2. Verify `kubectl -n example-db get backup` shows a `completed` CNPG base backup within the last 24 hours and `ContinuousArchiving` is `True` on `cluster/example-pg`.
3. Apply `manifests/examples/cnpg-postgres/restore` into a clean cluster/namespace using **only** the break-glass kit credentials.
4. Confirm `job/example-pg-restore-verify` succeeds (`pg_is_in_recovery() = false`) and expected row counts match production.
5. Record the measured RTO (wall-clock time from start to verified query) and clean up the drill cluster.
