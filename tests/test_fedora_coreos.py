"""Independent end-to-end test for Fedora CoreOS on Proxmox VE + Ceph."""

from __future__ import annotations

from pathlib import Path

from harness.config import CEPH_STORAGE_ID, GUEST_FEDORA
from harness.flux import deploy_via_flux
from harness.guest import GuestCluster, provision_fedora_coreos
from harness.observability import verify_and_screenshot_cluster
from harness.proxmox import ProxmoxHarness


def test_fedora_coreos_flux_connect_rpc_otel_grafana(
    proxmox_harness: ProxmoxHarness,
    tmp_path: Path,
) -> None:
    """Deploy Fedora CoreOS on Proxmox Ceph RBD, bootstrap k3s + Flux, deploy Connect RPC
    time/interval services + client, verify OTel spans, and capture Grafana screenshot.
    """
    cluster: GuestCluster | None = None
    try:
        cluster = provision_fedora_coreos(proxmox_harness, tmp_path)

        # Verify the VM disk is backed by Proxmox Ceph RBD storage
        vm_cfg = proxmox_harness.pve_ssh(f"qm config {cluster.vmid}").stdout
        assert f"{CEPH_STORAGE_ID}:" in vm_cfg, f"Expected Ceph RBD disk in VM config:\n{vm_cfg}"

        # Deploy Tempo, Grafana, Connect RPC time-server, time-interval-server, and client via Flux
        deploy_via_flux(proxmox_harness, cluster)

        # Verify Connect RPC + OTel trace spans and capture Grafana screenshot
        trace_id, screenshot = verify_and_screenshot_cluster(proxmox_harness, cluster)
        assert trace_id, "Expected non-empty OpenTelemetry trace ID"
        assert screenshot.exists() and screenshot.name == f"grafana-{GUEST_FEDORA['distro']}.png"
    finally:
        if cluster is not None:
            proxmox_harness.stop_port_forward(cluster.api_forward_proc)
        proxmox_harness.destroy_vm(int(GUEST_FEDORA["vmid"]))
