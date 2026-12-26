"""Independent IaC test case: Fedora CoreOS (Butane -> Ignition -> Terraform) + Istio + Gitless Flux."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.config import GUEST_FEDORA
from harness.proxmox import ProxmoxHarness
from tests.iac_helpers import run_iac_e2e_test


@pytest.mark.e2e
def test_iac_fedora_coreos_istio_gitless_flux(
    proxmox_harness: ProxmoxHarness,
    tmp_path: Path,
) -> None:
    trace_id, screenshot = run_iac_e2e_test(proxmox_harness, GUEST_FEDORA, tmp_path)
    assert trace_id
    assert screenshot.exists()
    assert screenshot.name == f"grafana-{GUEST_FEDORA['distro']}.png"
