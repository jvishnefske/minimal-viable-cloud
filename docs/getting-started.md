# Getting Started (One-Server First Deploy)

This guide walks you from zero to a verified local checkout and a single-server deployment on Proxmox VE + Ceph with Istio `STRICT` mTLS and gitless Flux OCI delivery.

> **Verification status:** Commands in **Part 1 (Offline Verification)** were executed and verified in this repository without a VM. Commands in **Part 2 (One-Server Deploy)** require nested-KVM Proxmox VE + Ceph or a live Kubernetes cluster and are marked **untested** in this docs pass.

## Prerequisites

- **For offline validation only (Part 1):** Linux x86_64 with [Nix](https://nixos.org/) (flakes enabled). The dev shell in [flake.nix](../flake.nix) ships `python3`, `ruff`, `pytest`, `tofu`, `kubectl`, `flux`, `istioctl`, `butane`, `go`, and `openssl`.
- **For a 1-server VM deploy (Part 2):**
  - Linux x86_64 host with `/dev/kvm` and nested virtualization enabled (`/sys/module/kvm_intel/parameters/nested == Y` or `kvm_amd`)
  - ≥ 24 GiB RAM (default 16 GiB for the Proxmox VE + Ceph VM hosting one 4.5 GiB guest VM)
  - ~17 GB free disk (~11 GB for `airgap-bundle/` + ~4–6 GB temporary overlays in `output/session/`)

---

## Part 1: Offline Verification (No VM Needed)

Run these commands first to confirm your toolchain, Go services, Terraform config, and Kubernetes/Istio manifests are healthy:

```bash
# 1. Lint, format check, and fast unit tests
nix develop --command bash -c 'ruff check . && ruff format --check . && pytest -m unit -q'

# 2. Validate Go example services
nix develop --command bash -c 'cd services && go vet ./... && go test ./... && go build ./...'

# 3. Validate OpenTofu modules offline (no backend)
nix develop --command bash -c '
  set -euo pipefail
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  cp -r iac "$tmp/iac"
  cd "$tmp/iac/terraform"
  tofu init -backend=false -input=false
  tofu validate
'

# 4. Render manifests and analyze Istio config offline
nix develop --command bash -c '
  set -euo pipefail
  tmp=$(mktemp -d) && trap "rm -rf $tmp" EXIT
  kubectl kustomize manifests/infra > "$tmp/infra.yaml"
  kubectl kustomize manifests/overlays/fedora-coreos > "$tmp/app.yaml"
  istioctl analyze --use-kube=false --all-namespaces "$tmp/infra.yaml" "$tmp/app.yaml"
'
```

> If you are not inside `nix develop`, you can also invoke `istioctl` on demand via `nix shell nixpkgs#istioctl -c istioctl analyze --use-kube=false --all-namespaces ...`.

---

## Part 2: One-Server First Deploy (Untested in This Pass)

> **Untested:** The commands below drive QEMU/Proxmox VMs and a live k3s/MicroK8s cluster and were not executed in the no-VM environment used to write this guide. They match the code in [tests/iac_helpers.py](../tests/iac_helpers.py), [iac/terraform/main.tf](../iac/terraform/main.tf), and [DESIGN.md](../DESIGN.md).

### Step 1: Populate the Airgap Bundle Once While Online (untested)

```bash
nix develop --command python3 scripts/prepare_airgap_bundle.py
```

This downloads VM images, k3s, MicroK8s snaps, container image tarballs, Istio/Flux manifests, the OCI registry binary, and OpenTofu providers into `airgap-bundle/` (~11 GB) with SHA-256 checksums in `airgap-bundle/bundle-manifest.json`.

### Step 2: Provision a 1-Server Cluster

Choose **either** the automated end-to-end harness test (fastest way to prove everything end-to-end) **or** direct OpenTofu provisioning against your own Proxmox VE node.

#### Option A: Automated Airgapped E2E Run (Fedora CoreOS + k3s) (untested)

```bash
nix develop --command pytest tests/test_iac_fedora_coreos.py
```

This brings up a nested Proxmox VE + Ceph instance (offline via QEMU `restrict=on`), provisions one Fedora CoreOS k3s VM (`os_variant = "fedora-coreos"`), installs Istio + Flux, pushes gitless OCI artifacts (`mvc-infra` and `mvc-app`), verifies a Connect RPC call over `STRICT` mTLS, checks the OTel trace in Tempo, captures Grafana screenshots under `output/`, and tears everything down cleanly.

You can swap in `tests/test_iac_ubuntu_core.py` (Ubuntu Core 26 + MicroK8s) or `tests/test_iac_nixos.py` (NixOS + k3s).

#### Option B: Direct OpenTofu Against Your Own Proxmox VE Server (untested)

1. Create a `vars.tfvars.json` outside the repo with placeholders replaced for your Proxmox host (never commit credentials):

   ```json
   {
     "os_variant": "fedora-coreos",
     "proxmox_endpoint": "https://<PVE_HOST>:8006/api2/json",
     "proxmox_password_file": "/path/to/proxmox_password.txt",
     "proxmox_node": "<PVE_NODE_NAME>",
     "proxmox_ssh_host": "<PVE_HOST>",
     "proxmox_ssh_port": 22,
     "ceph_storage_id": "vm-pool",
     "template_vm_id": 901,
     "vm_id": 201,
     "vm_name": "fcos-node",
     "vm_ip": "10.20.0.10",
     "vm_mac": "52:54:00:12:34:10",
     "vm_memory_mb": 4608,
     "vm_cpus": 4,
     "ssh_private_key_path": "/path/to/id_ed25519",
     "ssh_public_key_path": "/path/to/id_ed25519.pub",
     "airgap_http_base": "https://<AIRGAP_HOST>:8090/airgap",
     "airgap_ca_pem": "-----BEGIN CERTIFICATE-----\n<PEM>\n-----END CERTIFICATE-----\n",
     "airgap_dns_server": "10.20.0.1",
     "oci_images": ["mvc-time-services.tar"],
     "work_dir": "/tmp/mvc-work"
   }
   ```

2. Initialize and apply offline using the bundled OpenTofu providers:

   ```bash
   nix develop --command tofu -chdir=iac/terraform init -input=false -plugin-dir="$(pwd)/airgap-bundle/terraform-plugins"
   nix develop --command tofu -chdir=iac/terraform apply -input=false -var-file=/path/to/vars.tfvars.json
   ```

3. Fetch kubeconfig using the `kubeconfig_cmd` output from `tofu output`:

   ```bash
   nix develop --command tofu -chdir=iac/terraform output -json
   ```

### Step 3: Push Gitless OCI Artifacts & Reconcile Flux (untested)

Once `KUBECONFIG` points at your cluster and an OCI registry is reachable at `<REGISTRY_HOST>:5000`:

```bash
# Render infra and app manifests
mkdir -p /tmp/gitless-infra /tmp/gitless-app
# Istio CRDs + istiod (istioctl manifest generate) + platform: Flux installs Istio, not Terraform
python -m minimal_viable_cloud.infra_artifact manifests /tmp/gitless-infra
kubectl kustomize manifests/overlays/fedora-coreos > /tmp/gitless-app/all.yaml

# Push both OCI artifacts (omit --insecure-registry when using TLS)
flux push artifact oci://<REGISTRY_HOST>:5000/mvc-infra:v0.1.0 \
  --path=/tmp/gitless-infra \
  --source=gitless://minimal-viable-cloud \
  --revision=v0.1.0 \
  --insecure-registry

flux push artifact oci://<REGISTRY_HOST>:5000/mvc-app:v0.1.0 \
  --path=/tmp/gitless-app \
  --source=gitless://minimal-viable-cloud \
  --revision=v0.1.0 \
  --insecure-registry
```

Render [iac/gitops/flux-infra.yaml.tftpl](../iac/gitops/flux-infra.yaml.tftpl) and [iac/gitops/flux-app.yaml.tftpl](../iac/gitops/flux-app.yaml.tftpl) with your `<REGISTRY_HOST>:5000`, `mvc-infra`/`mvc-app`, and tag `v0.1.0`, then apply and reconcile:

```bash
kubectl apply -f flux-infra.yaml
kubectl apply -f flux-app.yaml
flux reconcile source oci mvc-infra --timeout=3m
flux reconcile kustomization mvc-istio-crds --timeout=5m
flux reconcile kustomization mvc-istiod --timeout=5m
flux reconcile kustomization mvc-infra --timeout=5m
flux reconcile source oci mvc-app --timeout=3m
flux reconcile kustomization mvc-app --with-source --timeout=5m
```

### Step 4: Verify Mesh, RPC, and Observability (untested)

```bash
# Ambient mesh: app pods run 1/1 (no sidecar) and carry ambient.istio.io/redirection=enabled;
# the namespace waypoint and the per-node ztunnel carry the mesh traffic
kubectl -n mvc get pods -o wide
kubectl -n mvc get pods -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.annotations.ambient\.istio\.io/redirection}{"\n"}{end}'
kubectl -n istio-system get daemonset ztunnel istio-cni-node

# Confirm STRICT mTLS is active
kubectl -n mvc get peerauthentication mvc-strict-mtls -o jsonpath='{.spec.mtls.mode}{"\n"}'

# Run one Connect RPC call through the mesh (client -> interval-server -> time-server)
kubectl -n mvc exec deployment/time-interval-client -c time-interval-client -- \
  /usr/local/bin/time-interval-client --once

# Run live Istio analysis against the namespace
istioctl analyze -n mvc
```

Grafana is exposed as a NodePort on `30300` (with Tempo on `30320` and Prometheus in-cluster). See [manifests/infra/grafana.yaml](../manifests/infra/grafana.yaml) for the provisioned `mvc-istio-mesh` dashboard.

### Cleanup After an Interrupted Local E2E Run

```bash
rm -rf output/session
```

## Next Steps

- Planning for 2, 3, or more servers? Read [topologies.md](topologies.md).
- New to Istio? Read [onboarding-istio.md](onboarding-istio.md).
- Ready to deploy your own service? Read [adding-a-service.md](adding-a-service.md).
- Need architectural internals or all `MVC_*` environment variables? Read [DESIGN.md](../DESIGN.md).
