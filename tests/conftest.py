"""Shared pytest fixtures: reusable session-scoped Proxmox VE + Ceph harness."""

from __future__ import annotations

import logging
from collections.abc import Generator

import pytest

from harness.config import CEPH_STORAGE_ID, PVE_HOSTNAME
from harness.proxmox import ProxmoxHarness

log = logging.getLogger(__name__)


@pytest.fixture(scope="session")
def proxmox_harness(tmp_path_factory: pytest.TempPathFactory) -> Generator[ProxmoxHarness, None, None]:
    """Boot Proxmox PVE with a random password saved to file and configure Ceph RBD storage.

    Reused across independent Fedora CoreOS and Ubuntu Core test cases.
    """
    session_dir = tmp_path_factory.mktemp("proxmox_pve_session")
    harness = ProxmoxHarness(session_dir=session_dir)
    try:
        harness.start()

        # Verify random password file was written and matches live API auth
        assert harness.password_file.exists(), "Proxmox random password file was not created"
        saved_pw = harness.password_file.read_text(encoding="utf-8").strip()
        assert len(saved_pw) >= 20, "Proxmox random password is unexpectedly short"
        assert saved_pw == harness.password

        # Verify Proxmox VE node & Ceph RBD storage are active via authenticated API
        nodes = harness.api_get("/nodes")
        assert any(n.get("node") == PVE_HOSTNAME and n.get("status") == "online" for n in nodes), (
            f"Proxmox node {PVE_HOSTNAME} not online: {nodes}"
        )
        storages = harness.api_get(f"/nodes/{PVE_HOSTNAME}/storage")
        assert any(
            s.get("storage") == CEPH_STORAGE_ID and s.get("type") == "rbd" and s.get("active") == 1
            for s in storages
        ), f"Ceph RBD storage {CEPH_STORAGE_ID} not active: {storages}"

        yield harness
    finally:
        harness.stop()
