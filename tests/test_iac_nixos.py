"""Independent IaC test case: NixOS (SquashFS /nix/store + k3s server + Terraform) + Istio + Gitless Flux."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness.config import GUEST_NIXOS, OUTPUT_DIR
from harness.proxmox import ProxmoxHarness
from tests.iac_helpers import run_iac_e2e_test


@pytest.mark.e2e
def test_iac_nixos_istio_gitless_flux(
    proxmox_harness: ProxmoxHarness,
    tmp_path: Path,
) -> None:
    distro = str(GUEST_NIXOS["distro"])
    trace_id, screenshot = run_iac_e2e_test(proxmox_harness, GUEST_NIXOS, tmp_path)
    assert trace_id
    assert screenshot.exists()
    assert screenshot.name == f"grafana-{distro}.png"
    for evidence in (
        OUTPUT_DIR / f"evidence-logs-{distro}.png",
        OUTPUT_DIR / f"grafana-{distro}.png",
        OUTPUT_DIR / f"evidence-prometheus-{distro}.png",
    ):
        assert evidence.exists(), f"Missing evidence screenshot: {evidence}"
        assert evidence.stat().st_size > 20_000, f"Evidence screenshot too small: {evidence}"
