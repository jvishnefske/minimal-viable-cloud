"""Shared pytest fixtures: reusable session-scoped Proxmox VE + Ceph harness."""

from __future__ import annotations

from collections.abc import Generator

import pytest

from harness.config import OUTPUT_DIR
from harness.proxmox import ProxmoxHarness


@pytest.fixture(scope="session")
def proxmox_harness() -> Generator[ProxmoxHarness, None, None]:
    """Boot Proxmox PVE with a random password saved to file and configure Ceph RBD storage.

    Reused across independent Fedora CoreOS and Ubuntu Core test cases.
    """
    session_dir = OUTPUT_DIR / "session"
    harness = ProxmoxHarness(session_dir=session_dir)
    try:
        harness.start()
        yield harness
    finally:
        harness.stop()
