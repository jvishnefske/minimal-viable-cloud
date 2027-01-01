# Test Suite (`tests/`)

Pytest suite split into fast offline unit tests (run in CI with no VM) and airgapped end-to-end Proxmox VE + Ceph tests.

## Test Tiers

- **Unit (`pytest -m unit`)** — No VM or network required:
  - [test_unit_manifests.py](test_unit_manifests.py) — Kustomize render checks for `infra` vs `overlays/*`, `STRICT` mTLS, HTTP service ports, and scheme-free `*_ADDR` env vars.
  - [test_unit_docs_links.py](test_unit_docs_links.py) — Verifies all relative Markdown links and anchors across `README.md`, `DESIGN.md`, `docs/*.md`, and directory READMEs.
  - [test_unit_helpers.py](test_unit_helpers.py), [test_unit_airgap_bundle.py](test_unit_airgap_bundle.py), [test_unit_pins_and_etcd.py](test_unit_pins_and_etcd.py), [test_unit_rolling.py](test_unit_rolling.py), [test_security_helpers.py](test_security_helpers.py), [test_compare_os_sloc.py](test_compare_os_sloc.py).
- **End-to-End (`pytest -m e2e`)** — Requires nested KVM and a prepared `airgap-bundle/` (untested in no-VM environments):
  - [test_proxmox_harness.py](test_proxmox_harness.py) — Proxmox API health, Ceph `vm-pool`, and airgap egress blocking.
  - [test_iac_fedora_coreos.py](test_iac_fedora_coreos.py), [test_iac_ubuntu_core.py](test_iac_ubuntu_core.py), [test_iac_nixos.py](test_iac_nixos.py) — 1-server IaC + Istio + gitless Flux + OTel trace + Grafana checks.
- **Rolling HA (`pytest -m rolling`)** — [test_rolling_poweroff.py](test_rolling_poweroff.py): 5-step hard power-off resilience test on 3-node Fedora CoreOS (`node_count = 3`, HA overlay `fedora-coreos-ha`).

## Run Locally

```bash
# Fast unit tests (verified without VM)
nix develop --command pytest -m unit -q

# Full airgapped e2e suite (requires KVM + airgap-bundle/; untested in no-VM CI)
nix develop --command pytest
```

See [DESIGN.md](../DESIGN.md) for host requirements and cleanup steps.
