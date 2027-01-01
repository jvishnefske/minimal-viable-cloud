# AGENTS.md — Creating & Operating Minimal Viable Cloud Clusters

Instructions for coding agents and automation creating a **new** Minimal Viable Cloud (MVC) cluster with the `mvc` CLI (`minimal-viable-cloud`). Follow steps in order. Commands not executed against a live VM/cluster in CI are explicitly labeled **(untested)**.

## 1. Topology Decision Table

| `--servers` | Control Plane / Workers | Etcd Quorum | Overlay / Terraform Variant | Guidance |
|---|---|---|---|---|
| `1` | 1 CP, 0 workers | 1/1 (no HA) | `manifests/overlays/<os>` / `<os>` | Dev, lab, edge, first deploy (`nixos`, `fedora-coreos`, `ubuntu-core`). |
| `2` | 1 CP + 1 worker (warn) | **NO QUORUM** | `manifests/overlays/<os>` / `<os>` | **Do NOT claim HA.** 2-node etcd requires 2/2; losing either host halts writes. Warn user and recommend `1` or `3`. |
| `3` | 3 CP, 0 workers | 2/3 (true HA) | `manifests/overlays/fedora-coreos-ha` / `fedora-coreos`, `node_count = 3` | Production on-prem HA baseline. (`nixos`/`ubuntu-core` currently use single-node Terraform modules; see `docs/topologies.md`). |
| `N` (`>=4`) | 3 CP, `N-3` workers | 2/3 (true HA) | `manifests/overlays/fedora-coreos-ha` (for `fedora-coreos`) | Keep etcd at 3 servers; join `N-3` workers as `k3s agent` (worker Terraform module is on `docs/roadmap.md`). |

## 2. Hard Guardrails (NEVER Violate)

- **NEVER** commit, print, or log secrets: `*.tfvars.json`, `proxmox_password.txt`, SSH private keys, `cluster_token`, kubeconfigs, or cloud tokens.
- **NEVER** pass `--yes` to `mvc bootstrap`, run `tofu apply`, or provision cloud/hybrid resources (`[aws]`, `[gcp]`, `[azure]`) that incur spend without explicit human approval.
- **NEVER** force push, push directly to `main`, or merge PRs without passing checks.
- **NEVER** modify, replace, or rotate PKI root CAs or Istio `cacerts` trust anchors without human sign-off.
- **NEVER** silence linters/analyzers (`noqa`, `NOSONAR`) or skip/loosen tests to make checks pass.

## 3. Preflight Checks (Verified Locally)

Run `mvc doctor` first (on-prem teams do **not** need cloud extras; only install `[aws]`/`[gcp]`/`[azure]` when explicitly deploying hybrid cloud):

```bash
# Installed from PyPI (replace --from with dist/*.whl or git+https://... before release)
uvx --from "minimal-viable-cloud==0.1.0" mvc doctor --json
# From a git tag (untested against remote tag until tagged):
uvx --from "git+https://github.com/jvishnefske/minimal-viable-cloud@v0.1.0" mvc doctor --json
```

- **Expected exit code:** `0` (all required checks `python`, `tofu`, `kubectl`, `flux`, `ssh`, `git-free` report `"status": "OK"`, `"ok": true`). `istioctl` and uninstalled cloud extras report `"SKIP"`.
- **On exit code `1`:** Read each `"FAIL"` check's `"hint"` field and stop until prerequisites are installed (or enter `nix develop`).

## 4. Create a New Cluster End-to-End

### Step 1: Scaffold the cluster workspace (Verified Locally)

```bash
uvx --from "minimal-viable-cloud==0.1.0" mvc init ./my-cluster --servers 3 --os fedora-coreos
# Other valid OS choices: --os nixos | --os ubuntu-core
```

- **Expected exit code:** `0`. Refuses to overwrite non-empty targets (exit `1`).
- **Expected output:** Prints `Initialized cluster 'my-cluster'`, selected `os_variant`, `overlay`, `cluster.yaml`, and `terraform.tfvars.example.json`. For `--servers 2`, emits `WARNING: 2-server topology has NO etcd quorum...` to stderr.

### Step 2: Validate IaC & manifests offline (Verified Locally)

```bash
tofu -chdir=./my-cluster/iac/terraform init -backend=false -input=false
tofu -chdir=./my-cluster/iac/terraform validate
# Expected: "Success! The configuration is valid." (exit 0)

kubectl kustomize ./my-cluster/manifests/infra > /tmp/mvc-infra.yaml
kubectl kustomize ./my-cluster/manifests/overlays/fedora-coreos-ha > /tmp/mvc-app.yaml
istioctl analyze --use-kube=false --all-namespaces /tmp/mvc-infra.yaml /tmp/mvc-app.yaml
# Expected: "No validation issues found" (exit 0)
```

### Step 3: Populate vars & dry-run plan/bootstrap (Dry-Run Verified Locally)

Copy `./my-cluster/terraform.tfvars.example.json` to `./my-cluster/terraform.tfvars.json` (gitignored; keep outside commits) and fill in Proxmox host, SSH key paths, airgap HTTPS URL, and CA PEM. Then inspect commands without mutating anything:

```bash
uvx --from "minimal-viable-cloud==0.1.0" mvc plan ./my-cluster --dry-run
uvx --from "minimal-viable-cloud==0.1.0" mvc bootstrap ./my-cluster --dry-run --insecure-registry
# Expected exit code: 0; prints exact tofu, kustomize, flux push, kubectl apply, and flux reconcile commands.
```

### Step 4: Plan & apply after explicit human approval (untested)

```bash
# Dry plan against Proxmox (untested without live Proxmox VE):
uvx --from "minimal-viable-cloud==0.1.0" mvc plan ./my-cluster --plugin-dir ./airgap-bundle/terraform-plugins

# Apply + push gitless OCI artifacts + reconcile Flux (REQUIRES human approval + --yes; untested):
uvx --from "minimal-viable-cloud==0.1.0" mvc bootstrap ./my-cluster --yes \
  --plugin-dir ./airgap-bundle/terraform-plugins --insecure-registry
```

- Calling `mvc bootstrap` without `--yes` (and without `--dry-run`) exits with code `2` and executes nothing.

## 5. Post-Bootstrap Verification Gates (untested)

Every gate below must pass before reporting a live cluster healthy:

1. **Flux Ready (`mvc-infra` then `mvc-app`):**
   ```bash
   kubectl -n flux-system get ocirepository,kustomization
   ```
   Expected: `READY=True` on `ocirepository/mvc-infra`, `kustomization/mvc-infra`, `ocirepository/mvc-app`, `kustomization/mvc-app` (exit `0`).
2. **Envoy sidecar injection (`2/2`) & `STRICT` mTLS:**
   ```bash
   kubectl -n mvc get pods -o wide
   kubectl -n istio-system get peerauthentication mvc-strict-mtls -o jsonpath='{.spec.mtls.mode}{"\n"}'
   ```
   Expected: every workload pod reports `2/2 Running`; PeerAuthentication prints `STRICT`.
3. **Live Istio mesh analysis:**
   ```bash
   istioctl analyze -n mvc
   ```
   Expected: `No validation issues found` (exit `0`).
4. **End-to-end Connect RPC probe through mTLS:**
   ```bash
   kubectl -n mvc exec deployment/time-interval-client -c time-interval-client -- \
     /usr/local/bin/time-interval-client --once
   ```
   Expected: exit `0` returning a timestamp interval response.
5. **Prometheus L7 mesh `rate()` query** (from `manifests/infra/dashboards/istio-mesh.json`):
   ```promql
   sum by (destination_workload) (rate(istio_requests_total{reporter="destination"}[1m]))
   ```
   Confirm mTLS traffic share with:
   ```promql
   sum by (connection_security_policy) (rate(istio_requests_total{reporter="destination"}[1m]))
   ```
   Expected: non-zero rate for `time-server` and `time-interval-server`, with `connection_security_policy="mutual_tls"`.

## 6. Rollback (untested)

- **App / platform manifest rollback (preferred):** Re-tag or update `spec.ref.tag` in `<cluster-dir>/gitops/flux-app.yaml` (or `flux-infra.yaml`) to the last known-good OCI tag, then re-apply and reconcile:
  ```bash
  kubectl apply -f ./my-cluster/gitops/flux-app.yaml
  flux reconcile source oci mvc-app --timeout=3m
  flux reconcile kustomization mvc-app --with-source --timeout=5m
  ```
- **Infrastructure teardown (requires explicit human approval):**
  ```bash
  tofu -chdir=./my-cluster/iac/terraform destroy -input=false -var-file=./my-cluster/terraform.tfvars.json
  ```

## 7. Where State Lives

- `<cluster-dir>/cluster.yaml`: Validated cluster topology & overlay config (safe to commit).
- `<cluster-dir>/terraform.tfvars.json`: Environment secrets/paths (**NEVER commit**).
- `<cluster-dir>/iac/terraform/terraform.tfstate`: OpenTofu infrastructure state (**NEVER commit**).
- `<cluster-dir>/.rendered/`: Ephemeral kustomize outputs pushed to OCI by `mvc bootstrap`.
- `flux-system` namespace: Live `OCIRepository` and `Kustomization` reconciliation state.
- Repo workspace only: `airgap-bundle/` (~11 GB offline artifacts, gitignored) and `output/session/` (e2e scratch, gitignored).

## 8. Running This Repository's Own Checks (Verified Locally)

```bash
export PATH=/run/current-system/sw/bin:$HOME/.nix-profile/bin:$PATH
nix develop -c bash -c 'ruff check . && ruff format --check . && pytest -m unit -q'
```

Expected: exit `0`, zero Ruff violations, all unit tests passing with coverage >= 80% repo floor (>= 90% on `src/minimal_viable_cloud`).
