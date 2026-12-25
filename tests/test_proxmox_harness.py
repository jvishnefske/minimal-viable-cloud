"""Smoke tests for the shared Proxmox VE + Ceph + Airgap harness."""

from __future__ import annotations

import stat

import pytest

from harness.config import AIRGAP_RESTRICT_NET, CEPH_STORAGE_ID, PVE_HOSTNAME
from harness.proxmox import ProxmoxHarness


@pytest.mark.e2e
def test_proxmox_random_password_and_ceph_rbd(proxmox_harness: ProxmoxHarness) -> None:
    """Verify Proxmox random password file (0600), API node health, and Ceph RBD pool."""
    assert proxmox_harness.password_file.exists(), "Proxmox random password file was not created"
    mode = stat.S_IMODE(proxmox_harness.password_file.stat().st_mode)
    assert mode == 0o600, f"Expected password file mode 0600, got {oct(mode)}"

    saved_pw = proxmox_harness.password_file.read_text(encoding="utf-8").strip()
    assert len(saved_pw) >= 20, "Proxmox random password is unexpectedly short"
    assert saved_pw == proxmox_harness.password

    nodes = proxmox_harness.api_get("/nodes")
    assert any(n.get("node") == PVE_HOSTNAME and n.get("status") == "online" for n in nodes), (
        f"Proxmox node {PVE_HOSTNAME} not online: {nodes}"
    )

    storages = proxmox_harness.api_get(f"/nodes/{PVE_HOSTNAME}/storage")
    assert any(
        s.get("storage") == CEPH_STORAGE_ID and s.get("type") == "rbd" and s.get("active") == 1 for s in storages
    ), f"Ceph RBD storage {CEPH_STORAGE_ID} not active: {storages}"


@pytest.mark.e2e
def test_proxmox_airgap_enforced(proxmox_harness: ProxmoxHarness) -> None:
    """Verify QEMU restrict=on physically prevents outbound internet egress from Proxmox VE."""
    if not AIRGAP_RESTRICT_NET:
        pytest.skip("MVC_AIRGAP_RESTRICT=0 disabled QEMU network restriction")

    res = proxmox_harness.pve_ssh("curl -fsS -m 5 https://1.1.1.1", check=False, timeout=15)
    assert res.returncode != 0, (
        f"Expected airgapped Proxmox VE to block external egress, but curl succeeded: {res.stdout[:200]}"
    )
