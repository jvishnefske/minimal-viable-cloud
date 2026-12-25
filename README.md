# Minimal Viable Cloud — Airgapped IaC (Butane → Ignition → Terraform + Istio + Gitless Flux) & Pytest Suite

Standalone Infrastructure-as-Code (`iac/`) with **Istio** service mesh support and an independent, minimal **airgapped `pytest`** suite (`tests/`) that tests the IaC end-to-end on nested-KVM **Proxmox VE 8 + Ceph**.

## Architecture

### 1. Standalone IaC (`iac/`)
The IaC has zero pytest dependencies and follows a pluggable OS module design:

- **Fedora CoreOS pipeline**: **Butane (YAML)** ([iac/butane/fedora-coreos.bu.tftpl](iac/butane/fedora-coreos.bu.tftpl)) → **Ignition (JSON)** ([iac/butane/butane_compile.py](iac/butane/butane_compile.py)) → **Terraform/OpenTofu Provisioning & Replacement** ([iac/terraform/modules/fedora_coreos/main.tf](iac/terraform/modules/fedora_coreos/main.tf)). Any change to the Butane template recompiles Ignition JSON and triggers immutable VM replacement via `lifecycle.replace_triggered_by` on Ceph RBD (`vm-pool`).
- **Ubuntu Core 24 pipeline**: NoCloud cloud-init (`adduser --extrausers`) → UEFI/OVMF Proxmox VM on Ceph RBD + strictly confined MicroK8s ([iac/terraform/modules/ubuntu_core/main.tf](iac/terraform/modules/ubuntu_core/main.tf)).
- **Pluggable OS interface (future NixOS option)**: [iac/terraform/main.tf](iac/terraform/main.tf) dispatches on `var.os_variant` (`fedora-coreos`, `ubuntu-core`) over a uniform module output contract (`vm_id`, `vm_ip`, `ssh_user`, `kubectl_cmd`, `kubeconfig_cmd`, `k8s_api_port`, `config_sha256`), allowing a future `modules/nixos` module to replace CoreOS without touching the Kubernetes/Istio/Flux layers.
- **OS-agnostic Platform layer**: [iac/terraform/modules/k8s_platform/main.tf](iac/terraform/modules/k8s_platform/main.tf) installs **Istio** (`enable_istio = true`, with `STRICT` mTLS and OTel tracing to Tempo) and minimal **Flux CD** (`source-controller`, `kustomize-controller`) offline.
- **Gitless GitOps**: [iac/gitops/flux-ocirepo.yaml.tftpl](iac/gitops/flux-ocirepo.yaml.tftpl) uses Flux `OCIRepository` + `Kustomization` backed by an airgapped OCI Distribution v2 registry (no Git server or repo required).

### 2. Single-Folder Airgap Bundle (`airgap-bundle/`)
Populate once while online:
```bash
nix develop --command python3 scripts/prepare_airgap_bundle.py
```
All binary requirements are staged under `airgap-bundle/` (`vm-images/`, `k3s/`, `snaps/`, `oci-images/`, `manifests/`, `bin/registry`, `terraform-plugins/`, `ssh/`). During `pytest`, QEMU enforces `-netdev user,restrict=on` so Proxmox VE, Fedora CoreOS, and Ubuntu Core run completely offline.

### 3. Minimal IaC Pytest (`tests/`)
Two separate independent test cases reusing the session-scoped Proxmox VE + Ceph harness (random root password saved to `output/proxmox_password.txt`):
- `tests/test_iac_fedora_coreos.py`
- `tests/test_iac_ubuntu_core.py`

Each test executes only minimal commands outside `iac/`:
1. **Bring up IaC**: `tofu init -plugin-dir=...` + `tofu apply`
2. **Generate gitless GitOps manifest**: `kubectl kustomize` + `flux push artifact --insecure-registry` + apply `OCIRepository`/`Kustomization`
3. **Reconcile Flux**: `flux reconcile source oci` + `flux reconcile kustomization --with-source`
4. **Call service**: synchronous Connect RPC `TimeIntervalService/GetInterval` → `TimeService/GetTime` over Istio `STRICT` mTLS (`time-interval-client --once`)
5. **Screenshot OTel Grafana**: assert distributed Connect RPC + Istio Envoy spans in Tempo and save `output/grafana-fedora-coreos.png` and `output/grafana-ubuntu-core.png`

## Running

```bash
# Run both independent IaC test cases sharing the Proxmox + Ceph harness
nix develop --command pytest

# Or run either OS independently
nix develop --command pytest tests/test_iac_fedora_coreos.py
nix develop --command pytest tests/test_iac_ubuntu_core.py
```
