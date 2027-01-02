"""Shared pytest fixtures: pinned upstream manifests and the session-scoped Proxmox VE + Ceph harness."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest

from harness.config import OUTPUT_DIR
from harness.proxmox import ProxmoxHarness
from harness.upstream_manifests import ensure_all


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


@pytest.fixture(scope="session")
def pinned_upstream_manifests() -> list[Path]:
    """The release manifests pinned in ci/manifests.lock, present and sha256-verified.

    CI fetches them before pytest, so this only checks them there; in a fresh local checkout it
    downloads them once (and refuses any that do not match the pinned sha256).
    """
    return ensure_all()
