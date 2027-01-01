# Minimal Viable Cloud — Design & Airgapped IaC Architecture

> New to this repository? Start with [README.md](README.md) and the onboarding guides under [docs/](docs/getting-started.md). This document covers the standalone IaC architecture, airgap bundle internals, host requirements, and end-to-end Proxmox + Ceph test design.

Standalone Infrastructure-as-Code (`iac/`) with **Istio** service mesh support and an independent, minimal **airgapped `pytest`** suite (`tests/`) that tests the IaC end-to-end on nested-KVM **Proxmox VE 8 + Ceph**.

## Architecture

### 1. Standalone IaC (`iac/`)
The IaC has zero pytest dependencies and uses a pluggable OS module design:

- **Fedora CoreOS (`k3s`)**: **Butane (YAML)** ([iac/butane/fedora-coreos.bu.tftpl](iac/butane/fedora-coreos.bu.tftpl)) → **Ignition (JSON)** ([iac/butane/butane_compile.py](iac/butane/butane_compile.py)) → **Terraform/OpenTofu Provisioning & Replacement** ([iac/terraform/modules/fedora_coreos/main.tf](iac/terraform/modules/fedora_coreos/main.tf)). Any change to the Butane template recompiles Ignition JSON and triggers immutable VM replacement via `lifecycle.replace_triggered_by` on Ceph RBD (`vm-pool`).
- **Ubuntu Core 26 (`microk8s` strict snap)**: NoCloud cloud-init (`adduser --extrausers`) → UEFI/OVMF Proxmox VM on Ceph RBD + strictly confined MicroK8s (`core22` + `microk8s` installed offline with signed assertions, [iac/terraform/modules/ubuntu_core/main.tf](iac/terraform/modules/ubuntu_core/main.tf)).
- **Pluggable OS contract (future NixOS option)**: [iac/terraform/main.tf](iac/terraform/main.tf) dispatches on `var.os_variant` (`fedora-coreos`, `ubuntu-core`) over a uniform module output contract:
  - `vm_id`, `vm_ip`, `ssh_user`, `kubectl_cmd`, `kubeconfig_cmd`, `k8s_api_port`, `config_sha256`, `k8s_ready_id`
  - Adding a future `modules/nixos` module exposing these exact outputs replaces CoreOS without touching the Kubernetes/Istio/Flux layers.
- **OS-agnostic Platform layer**: [iac/terraform/modules/k8s_platform/main.tf](iac/terraform/modules/k8s_platform/main.tf) installs only minimal **Flux CD** (`source-controller`, `kustomize-controller`) offline, applying CRDs first and waiting for `Established` before remaining resources. Flux then installs **Istio** from the `mvc-infra` artifact (Kustomizations `mvc-istio-crds` -> `mvc-istiod` -> `mvc-infra`, rendered by [infra_artifact.py](src/minimal_viable_cloud/infra_artifact.py); `STRICT` mTLS and OTel tracing to Tempo).
- **Gitless GitOps**: [iac/gitops/flux-infra.yaml.tftpl](iac/gitops/flux-infra.yaml.tftpl) (platform: Istio logging/metrics/tracing, Tempo/OTel, Prometheus, Grafana) and [flux-app.yaml.tftpl](iac/gitops/flux-app.yaml.tftpl) (test service, `dependsOn` infra) each use a Flux `OCIRepository` + `Kustomization` backed by an airgapped CNCF OCI Distribution v2 registry (`10.20.0.1:5000`, no Git server or repo required).

### 2. Single-Folder Airgap Bundle (`airgap-bundle/`)
Populate once while online:
```bash
nix develop --command python3 scripts/prepare_airgap_bundle.py
```
All binary requirements (~11 GB total) are placed under `airgap-bundle/` (`vm-images/`, `k3s/`, `snaps/`, `oci-images/`, `manifests/`, `bin/registry`, `terraform-plugins/`, `ssh/`, plus SHA-256 checksums in `bundle-manifest.json`). During `pytest`, QEMU enforces `-netdev user,restrict=on` (verified by `test_proxmox_airgap_enforced`) so Proxmox VE, Fedora CoreOS, and Ubuntu Core 26 run completely offline.

### 3. Minimal IaC Pytest (`tests/`)
- **Fast unit tests** (`pytest -m unit`): [tests/test_unit_helpers.py](tests/test_unit_helpers.py), [tests/test_compare_os_sloc.py](tests/test_compare_os_sloc.py) — no VM or network required.
- **End-to-end tests** (`pytest -m e2e`, sharing the session-scoped Proxmox VE + Ceph harness):
  - [tests/test_proxmox_harness.py](tests/test_proxmox_harness.py) — verifies `0600` random password file, PVE API node health, Ceph RBD `vm-pool` storage, and airgap egress blocking.
  - [tests/test_iac_fedora_coreos.py](tests/test_iac_fedora_coreos.py) — independent Fedora CoreOS (`k3s`) test.
  - [tests/test_iac_ubuntu_core.py](tests/test_iac_ubuntu_core.py) — independent Ubuntu Core 26 (`microk8s` strict) test.

Each OS test executes 5 minimal steps outside `iac/`:
1. **Bring up IaC**: `tofu init -plugin-dir=...` + `tofu apply`
2. **Generate gitless GitOps manifest**: `kubectl kustomize` + `flux push artifact --insecure-registry` + apply `OCIRepository`/`Kustomization`
3. **Reconcile Flux**: `flux reconcile source oci` + `flux reconcile kustomization --with-source`
4. **Call service**: synchronous Connect RPC `TimeIntervalService/GetInterval` → `TimeService/GetTime` over Istio `STRICT` mTLS (`time-interval-client --once`)
5. **Verify exact OTel trace & screenshot Grafana**: fetches the exact `trace_id` from step 4 in Tempo, asserts all 3 Connect RPC services and the per-hop Istio waypoint spans (`client → interval-server` and `interval-server → time-server`, one span each from the ambient waypoint `waypoint.mvc`), and captures `output/grafana-fedora-coreos.png` and `output/grafana-ubuntu-core.png`.

## Host Requirements & Configuration

- **Hardware**: Linux x86_64 with `/dev/kvm` and nested virtualization enabled (`/sys/module/kvm_intel/parameters/nested == Y` or `kvm_amd`).
- **Memory**: ≥ 24 GiB host RAM recommended (default 16 GiB for Proxmox VE + Ceph, hosting one 4.5 GiB guest VM at a time).
- **Disk**: ~11 GB for `airgap-bundle/` plus ~4–6 GB temporary overlay space under `output/session/` (cleaned automatically on teardown).
- **Runtime**: ~13–14 minutes for the full end-to-end suite (after `airgap-bundle/` is prepared).

### Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `MVC_BUNDLE_DIR` | `./airgap-bundle` | Single folder holding all airgap binaries/images |
| `MVC_CACHE_DIR` | `./.cache` | Build cache used only during `prepare_airgap_bundle.py` |
| `MVC_OUTPUT_DIR` | `./output` | Test outputs (`proxmox_password.txt`, `grafana-*.png`, `session/`) |
| `MVC_AIRGAP_RESTRICT` | `1` | Set `0` to disable QEMU `restrict=on` network isolation |
| `MVC_PVE_RAM_MB` | `16384` | RAM (MiB) allocated to the Proxmox VE VM |
| `MVC_PVE_CPUS` | `8` | vCPUs allocated to the Proxmox VE VM |
| `MVC_K3S_VERSION` | *(latest)* | Optional pinned k3s release tag for `prepare_airgap_bundle.py` |
| `MVC_NETWORK_CONFIG` | `harness/network.toml` | Bridge subnet, DHCP pool and guest IP/MAC address plan |

### Session TLS
Each test session creates a throwaway CA ([harness/tls.py](harness/tls.py)) and issues two server
certificates from it: one for the airgap artifact server on the Proxmox bridge
([harness/airgap_http_server.py](harness/airgap_http_server.py), HTTPS on port 8090) and one for the
Proxmox VE API (installed as `pveproxy-ssl.pem`). The harness verifies the API against that CA, and
Fedora CoreOS receives the CA through Ignition (`/etc/mvc/airgap-ca.pem`) and downloads k3s and the OCI
images with `curl --cacert`. `openssl` from the dev shell is required.

## Running

```bash
# Fast unit tests & linters (no KVM required)
nix develop --command pytest -m unit --cov=scripts.compare_os_sloc --cov=harness.airgap_http_server --cov=harness.tls

# Fuzz targets, 60 s each (setup in fuzz/README.md)
PYTHONPATH=. .venv-fuzz/bin/python fuzz/fuzz_sloc.py /tmp/corpus-sloc -max_total_time=60

# Full airgapped end-to-end suite (Proxmox + Ceph + Fedora CoreOS + Ubuntu Core 26)
nix develop --command pytest

# Run either OS independently
nix develop --command pytest tests/test_iac_fedora_coreos.py
nix develop --command pytest tests/test_iac_ubuntu_core.py

# Compare SLOC across Fedora CoreOS, Ubuntu Core, and NixOS
python3 scripts/compare_os_sloc.py
```

## Cleanup & Recovery After a Failed Run

- Normal teardown automatically destroys guest VMs via `tofu destroy`, shuts down Proxmox VE, and deletes `output/session/*.qcow2`.
- QEMU is spawned with `PR_SET_PDEATHSIG(SIGTERM)` and an `atexit` handler to prevent orphaned VMs. If a run is interrupted externally, clean leftover files with:
  ```bash
  rm -rf output/session
  ```
