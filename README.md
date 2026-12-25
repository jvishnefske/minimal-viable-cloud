# Minimal Viable Cloud — Airgapped Proxmox VE + Ceph + Istio + Flux + Fedora CoreOS & Ubuntu Core Pytest Suite

End-to-end **airgapped** `pytest` suite that:
1. Packages **all binary requirements into a single folder** (`airgap-bundle/`, configurable via `MVC_BUNDLE_DIR`) via `scripts/prepare_airgap_bundle.py`, so `pytest` runs completely offline (enforced at the hypervisor level with QEMU `-netdev user,restrict=on`).
2. Boots a nested-KVM **Proxmox VE 8** hypervisor with a fresh random root password saved to `output/proxmox_password.txt` (verified via Proxmox VE HTTPS API).
3. Initializes **Ceph** (`pveceph init`, MON, MGR, OSD on an attached virtual disk, and RBD storage pool `vm-pool`).
4. Runs **two independent test cases** reusing the session-scoped Proxmox + Ceph harness:
   - `tests/test_fedora_coreos.py`: Provisions **Fedora CoreOS** on Proxmox Ceph RBD via Ignition (`fw_cfg`), installs airgapped `k3s`, **Istio**, and minimal **Flux CD**, reconciles the **Istio-meshed** (`STRICT` mTLS + OTel tracing) Connect RPC `time-server`, `time-interval-server`, `time-interval-client`, Grafana Tempo, and Grafana, verifies distributed OpenTelemetry spans, and saves `output/grafana-fedora-coreos.png`.
   - `tests/test_ubuntu_core.py`: Provisions **Ubuntu Core 24** on Proxmox Ceph RBD (UEFI/OVMF + NoCloud `cidata`), installs airgapped strictly confined **MicroK8s**, **Istio**, and minimal **Flux CD**, reconciles the **Istio-meshed** Connect RPC `time-server`, `time-interval-server`, `time-interval-client`, Grafana Tempo, and Grafana, verifies distributed OpenTelemetry spans, and saves `output/grafana-ubuntu-core.png`.

## Usage

### 1. Populate the single airgap bundle folder (once, while online)
```bash
nix develop --command python3 scripts/prepare_airgap_bundle.py
```

All binary requirements are placed under `airgap-bundle/`:
- `airgap-bundle/vm-images/` — `pve-base.qcow2`, `fedora-coreos-qemu.qcow2`, `ubuntu-core-24-amd64.img`
- `airgap-bundle/k3s/` — `k3s`, `k3s-install.sh`, `k3s-airgap-images-amd64.tar.zst`
- `airgap-bundle/snaps/` — `microk8s.snap` + signed `.assert` (and base snap if required)
- `airgap-bundle/oci-images/` — OCI tarballs for Connect RPC services, Istio (`pilot`, `proxyv2`), Flux (`source-controller`, `kustomize-controller`), Tempo, Grafana, and MicroK8s system images
- `airgap-bundle/manifests/` — offline `istio-install.yaml` and `flux-install.yaml`
- `airgap-bundle/ssh/` — harness SSH keypair

### 2. Run pytest completely airgapped
```bash
# Run both independent test cases sharing the Proxmox + Ceph harness
nix develop --command pytest

# Or run either test case independently
nix develop --command pytest tests/test_fedora_coreos.py
nix develop --command pytest tests/test_ubuntu_core.py
```

### Outputs
- `output/proxmox_password.txt` — Random Proxmox VE `root@pam` password generated for the test session.
- `output/grafana-fedora-coreos.png` — Grafana Explore screenshot showing the Istio + Connect RPC OpenTelemetry spans for Fedora CoreOS.
- `output/grafana-ubuntu-core.png` — Grafana Explore screenshot showing the Istio + Connect RPC OpenTelemetry spans for Ubuntu Core.
