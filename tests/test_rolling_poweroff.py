"""5-Step Rolling Host Power-Off Test Procedure (per ../rolling.md).

Tests a 3-node HA embedded-etcd Fedora CoreOS cluster on Proxmox VE + Ceph with Istio STRICT mTLS
and gitless Flux OCIRepository under active continuous Connect RPC load:
  1. Establish baseline load, latency percentiles, 3/3 Ready nodes, and 3/3 healthy etcd.
  2. Hard power-off Host 1 under active load; verify LB failover to remaining 2 hosts.
  3. Restore Host 1; verify 3/3 Ready nodes and 3/3 stable etcd quorum.
  4. Power off 2 hosts so cluster is down to 1 surviving host; verify single-host serving
     continues while etcd (1/3) loses write quorum.
  5. Restore powered-off hosts, confirm 3/3 Ready + etcd quorum restored, and audit failure window.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import pytest
import requests

from harness.config import (
    BUNDLE_TF_PLUGINS_DIR,
    GUEST_FEDORA_HA,
    IAC_TF_DIR,
    OUTPUT_DIR,
    PVE_BRIDGE_IP,
    PVE_HA_LB_PORT,
)
from harness.proxmox import ProxmoxHarness
from harness.rolling import (
    ContinuousLoadTester,
    build_rolling_audit,
    format_audit_markdown,
    query_etcd_member_health,
    save_rolling_audit,
    summarize_samples,
    wait_for_etcd_quorum_and_stability,
)
from harness.waiting import wait_for_process_condition, wait_for_stream_condition
from tests.iac_helpers import _run, build_tf_vars, deploy_gitops, rewrite_kubeconfig_server

log = logging.getLogger(__name__)


def _wait_k8s_nodes_ready(k8s_env: dict[str, str], expected_count: int, timeout_s: int = 300) -> None:
    node_states: dict[str, str] = {}

    def _on_node_line(line: str) -> dict[str, str] | None:
        parts = line.split()
        if len(parts) < 2:
            return None
        node_states[parts[0]] = parts[1]
        ready = sum(1 for status in node_states.values() if "Ready" in status.split(","))
        if ready >= expected_count:
            return dict(node_states)
        return None

    ready_map = wait_for_process_condition(
        ["kubectl", "get", "nodes", "--watch", "--no-headers"],
        _on_node_line,
        timeout_s,
        env=k8s_env,
        description=f"{expected_count} Ready Kubernetes nodes",
    )
    log.info("All %d/%d Kubernetes nodes Ready: %s", len(ready_map), expected_count, ready_map)


_CLUSTER_DIAG_CMDS: tuple[list[str], ...] = (
    ["kubectl", "get", "nodes", "-o", "wide"],
    ["kubectl", "-n", "flux-system", "get", "kustomization", "-o", "yaml"],
    ["kubectl", "-n", "mvc", "get", "pods", "-o", "wide"],
    ["kubectl", "-n", "mvc", "get", "events", "--sort-by=.lastTimestamp"],
    ["kubectl", "-n", "istio-system", "get", "pods", "-o", "wide"],
)

_INGRESS_DIAG_CMDS: tuple[list[str], ...] = (
    ["kubectl", "-n", "mvc", "get", "daemonset,deployment,svc", "-o", "wide"],
    ["kubectl", "-n", "mvc", "get", "endpointslices", "-o", "yaml"],
    ["kubectl", "-n", "mvc", "describe", "pods", "-l", "istio=ingressgateway"],
)


def _log_cluster_diag(k8s_env: dict[str, str], cmds: tuple[list[str], ...] = _CLUSTER_DIAG_CMDS) -> None:
    for diag_cmd in cmds:
        try:
            out = _run(diag_cmd, env=k8s_env, timeout=30)
            log.error("DIAG (%s):\n%s", " ".join(diag_cmd), out[-3000:])
        except Exception as diag_exc:
            log.error("DIAG (%s) failed: %s", " ".join(diag_cmd), diag_exc)


def _log_ingress_diag(pve: ProxmoxHarness, k8s_env: dict[str, str], node_ips: list[str]) -> None:
    """Why a node fails the LB health check: gateway placement, endpoints, and each node's :30021 from PVE."""
    _log_cluster_diag(k8s_env, _CLUSTER_DIAG_CMDS + _INGRESS_DIAG_CMDS)
    probes = " ; ".join(
        f"echo {ip} $(curl -s -m 3 -o /dev/null -w '%{{http_code}}' http://{ip}:30021/healthz/ready)" for ip in node_ips
    )
    try:
        res = pve.pve_ssh(
            f"{probes} ; curl -s -m 3 http://{PVE_BRIDGE_IP}:{PVE_HA_LB_PORT}/_lb/status", check=False, timeout=60
        )
        log.error("DIAG (node :30021 probes + LB status from PVE):\n%s%s", res.stdout[-3000:], res.stderr[-1000:])
    except Exception as diag_exc:
        log.error("DIAG (node :30021 probes) failed: %s", diag_exc)


def _wait_lb_backend_states(
    lb_port: int,
    expected_healthy: set[str],
    expected_unhealthy: set[str],
    *,
    timeout_s: int = 60,
) -> dict:
    def _matches(line: str) -> dict | None:
        if not line.strip():
            return None
        status = json.loads(line)
        backends = status.get("backends", {})
        healthy_now = {ip for ip, st in backends.items() if st.get("healthy")}
        unhealthy_now = {ip for ip, st in backends.items() if not st.get("healthy")}
        if expected_healthy.issubset(healthy_now) and expected_unhealthy.issubset(unhealthy_now):
            return status
        return None

    with requests.get(f"http://127.0.0.1:{lb_port}/_lb/events", stream=True, timeout=(5, timeout_s)) as resp:
        resp.raise_for_status()
        return wait_for_stream_condition(
            resp.iter_lines(decode_unicode=True),
            _matches,
            timeout_s,
            description=f"LB backend state healthy={expected_healthy}, unhealthy={expected_unhealthy}",
        )


@pytest.mark.rolling
@pytest.mark.e2e
def test_rolling_host_poweroff_procedure(
    proxmox_harness: ProxmoxHarness,
    tmp_path: Path,
) -> None:
    nodes_cfg = list(GUEST_FEDORA_HA["nodes"])
    host1, host2, host3 = nodes_cfg[0], nodes_cfg[1], nodes_cfg[2]
    all_ips = [str(n["ip"]) for n in nodes_cfg]
    ssh_user = str(GUEST_FEDORA_HA["user"])

    tf_state = tmp_path / "terraform.tfstate"
    tf_vars = tmp_path / "vars.tfvars.json"
    tf_data_dir = tmp_path / ".terraform"

    # Same payload builder as the single-node tests; GUEST_FEDORA_HA["nodes"] makes it node_count = 3.
    vars_payload = build_tf_vars(
        api_base=proxmox_harness.api_base,
        password_file=proxmox_harness.password_file,
        pve_ssh_port=proxmox_harness.ssh_port,
        airgap_http_base=proxmox_harness.airgap_http_base,
        airgap_ca_pem=proxmox_harness.airgap_ca_pem,
        oci_images=proxmox_harness.bundle_manifest["oci_images"],
        snap_install_order=proxmox_harness.bundle_manifest["snap_install_order"],
        guest_cfg=GUEST_FEDORA_HA,
        work_dir=tmp_path,
    )
    tf_vars.write_text(json.dumps(vars_payload, indent=2), encoding="utf-8")

    tf_env = os.environ.copy()
    tf_env["TF_DATA_DIR"] = str(tf_data_dir)
    tf_env["TF_IN_AUTOMATION"] = "1"

    api_fwd = None
    reg_fwd = None
    lb_fwd = None
    load_tester: ContinuousLoadTester | None = None

    try:
        # Stream compressed Fedora CoreOS .raw.zst once into Ceph RBD template for 3 instant CoW clones
        proxmox_harness.ensure_guest_template_in_ceph("fedora-coreos-ha")

        # Bring up 3-node HA Fedora CoreOS cluster via IaC (Butane -> Ignition -> Terraform + Istio + Flux)
        _run(
            ["tofu", f"-chdir={IAC_TF_DIR}", "init", "-input=false", f"-plugin-dir={BUNDLE_TF_PLUGINS_DIR}"],
            env=tf_env,
            timeout=120,
        )
        _run(
            [
                "tofu",
                f"-chdir={IAC_TF_DIR}",
                "apply",
                "-input=false",
                "-auto-approve",
                f"-state={tf_state}",
                f"-var-file={tf_vars}",
            ],
            env=tf_env,
            timeout=1200,
        )

        # Point kubeconfig at Host 3 (the surviving host across power-off steps)
        survivor_ip = str(host3["ip"])
        raw_kc = proxmox_harness.guest_ssh(
            survivor_ip, ssh_user, "sudo cat /etc/rancher/k3s/k3s.yaml", timeout=60
        ).stdout
        local_api_port, api_fwd = proxmox_harness.start_port_forward(survivor_ip, 6443)
        kubeconfig = tmp_path / "kubeconfig-ha.yaml"
        kubeconfig.write_text(rewrite_kubeconfig_server(raw_kc, local_api_port), encoding="utf-8")
        k8s_env = os.environ.copy()
        k8s_env["KUBECONFIG"] = str(kubeconfig)

        # Push gitless artifacts: mvc-infra (Istio logging/metrics, OTel, Grafana) + mvc-app (HA overlay)
        try:
            deploy_gitops(proxmox_harness, k8s_env, tmp_path, "fedora-coreos-ha", "fedora-coreos-ha", app_timeout_s=390)
        except RuntimeError:
            _log_cluster_diag(k8s_env)
            raise

        # Start active-health-checking Load Balancer on Proxmox fronting all 3 Istio IngressGateways
        proxmox_harness.start_ha_load_balancer(all_ips, app_port=30080, health_port=30021, lb_port=PVE_HA_LB_PORT)
        local_lb_port, lb_fwd = proxmox_harness.start_port_forward(PVE_BRIDGE_IP, PVE_HA_LB_PORT)
        try:
            _wait_lb_backend_states(local_lb_port, set(all_ips), set(), timeout_s=90)
        except Exception:
            _log_ingress_diag(proxmox_harness, k8s_env, all_ips)
            raise

        # =========================================================================
        # STEP 1: Establish Baseline Load and Health Metrics (rolling.md Step 1)
        # =========================================================================
        _wait_k8s_nodes_ready(k8s_env, expected_count=3, timeout_s=120)
        etcd_baseline = wait_for_etcd_quorum_and_stability(proxmox_harness, all_ips, ssh_user=ssh_user, k8s_env=k8s_env)
        assert etcd_baseline["healthy_count"] == 3

        lb_endpoint = f"http://127.0.0.1:{local_lb_port}/interval.v1.TimeIntervalService/GetInterval"
        load_tester = ContinuousLoadTester(lb_endpoint, concurrency=4, request_timeout_s=3.0, delay_ms=25)
        load_tester.start()
        load_tester.set_phase("step1_baseline", "3/3 nodes Ready, 3/3 etcd healthy, establishing baseline load")
        load_tester.wait_for_samples("step1_baseline", min_total=60, min_backends=3, timeout_s=60)

        step1_stats = summarize_samples(load_tester.phase_samples("step1_baseline"))
        log.info("Step 1 baseline stats: %s", step1_stats)
        assert step1_stats["total"] >= 20, f"Expected continuous baseline traffic: {step1_stats}"
        assert step1_stats["error_rate"] < 0.05, f"Baseline error rate too high: {step1_stats}"
        assert len(step1_stats["backends"]) == 3, f"Expected all 3 hosts serving in baseline: {step1_stats}"
        # Pod placement before the power-offs: which node-local dependencies each step takes away.
        for placement_cmd in (
            ["kubectl", "get", "pods", "-A", "-o", "wide", "--no-headers"],
            ["kubectl", "get", "endpointslices", "-A", "-o", "wide"],
        ):
            log.info(
                "Baseline placement (%s):\n%s", " ".join(placement_cmd), _run(placement_cmd, env=k8s_env, timeout=30)
            )

        # =========================================================================
        # STEP 2: Power Off Host 1 Under Active Load (rolling.md Step 2)
        # =========================================================================
        load_tester.set_phase("step2_host1_off", f"Hard powering off {host1['name']} (vmid={host1['vm_id']})")
        proxmox_harness.power_off_vm(int(host1["vm_id"]))

        # Verify LB marks Host 1 unhealthy quickly while Hosts 2 & 3 remain healthy
        _wait_lb_backend_states(
            local_lb_port,
            expected_healthy={str(host2["ip"]), str(host3["ip"])},
            expected_unhealthy={str(host1["ip"])},
            timeout_s=20,
        )
        load_tester.record_event("lb_marked_host1_unhealthy", f"{host1['ip']} marked DOWN by active health check")
        load_tester.wait_for_samples("step2_host1_off", min_ok=100, min_backends=1, timeout_s=60)

        step2_stats = summarize_samples(load_tester.phase_samples("step2_host1_off"))
        log.info("Step 2 (Host 1 off) stats: %s", step2_stats)
        assert step2_stats["ok"] >= 20, f"Expected sustained 200 OK traffic on remaining 2 hosts: {step2_stats}"
        assert step2_stats["error_rate"] < 0.15, f"Too many errors during Host 1 power-off: {step2_stats}"
        assert str(host2["ip"]) in step2_stats["backends"] or str(host3["ip"]) in step2_stats["backends"]

        # Confirm etcd still has 2/3 quorum while Host 1 is down
        etcd_2of3 = query_etcd_member_health(proxmox_harness, all_ips, ssh_user=ssh_user)
        assert etcd_2of3["healthy_count"] == 2, f"Expected 2/3 etcd quorum: {etcd_2of3}"
        assert etcd_2of3["leader"], f"Expected an etcd leader with 2/3 quorum: {etcd_2of3}"

        # =========================================================================
        # STEP 3: Restore Host 1 & Wait for Full etcd + Node Readiness (rolling.md Step 3)
        # =========================================================================
        load_tester.set_phase("step3_host1_restore", f"Restoring power to {host1['name']} (vmid={host1['vm_id']})")
        proxmox_harness.power_on_vm(int(host1["vm_id"]))

        _wait_k8s_nodes_ready(k8s_env, expected_count=3, timeout_s=300)
        etcd_restored = wait_for_etcd_quorum_and_stability(proxmox_harness, all_ips, ssh_user=ssh_user, k8s_env=k8s_env)
        assert etcd_restored["healthy_count"] == 3
        _wait_lb_backend_states(local_lb_port, set(all_ips), set(), timeout_s=120)
        load_tester.record_event("host1_fully_restored", "3/3 nodes Ready, 3/3 etcd stable, 3/3 LB backends UP")
        load_tester.wait_for_samples("step3_host1_restore", min_ok=40, min_backends=3, timeout_s=60)

        # =========================================================================
        # STEP 4: Power Off Host 2 (+ Host 1) -> Single Surviving Host Serving & etcd Quorum Loss (rolling.md Step 4)
        # =========================================================================
        load_tester.set_phase(
            "step4_single_host_serving",
            f"Hard powering off {host2['name']} and {host1['name']} -> single surviving host {host3['name']}",
        )
        proxmox_harness.power_off_vm(int(host2["vm_id"]))
        proxmox_harness.power_off_vm(int(host1["vm_id"]))

        _wait_lb_backend_states(
            local_lb_port,
            expected_healthy={survivor_ip},
            expected_unhealthy={str(host1["ip"]), str(host2["ip"])},
            timeout_s=25,
        )
        load_tester.record_event("lb_single_survivor_active", f"Only {survivor_ip} marked UP")
        load_tester.wait_for_samples(
            "step4_single_host_serving", min_ok=100, required_backends={survivor_ip}, timeout_s=60
        )

        # Verify etcd at 1/3 has lost write quorum (control-plane write fails/times out)
        etcd_1of3 = query_etcd_member_health(proxmox_harness, all_ips, ssh_user=ssh_user)
        assert etcd_1of3["healthy_count"] <= 1, f"Expected etcd quorum loss (<=1 healthy), got: {etcd_1of3}"
        quorum_write = subprocess.run(
            [
                "kubectl",
                "-n",
                "mvc",
                "create",
                "configmap",
                "quorum-loss-probe",
                "--from-literal=state=no-quorum",
                "--request-timeout=6s",
            ],
            env=k8s_env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert quorum_write.returncode != 0, (
            f"Expected control-plane write to fail without etcd quorum (1/3), but succeeded: {quorum_write.stdout}"
        )
        load_tester.record_event(
            "etcd_write_quorum_lost_verified", f"kubectl write rejected rc={quorum_write.returncode}"
        )

        # Verify single surviving host continued serving Connect RPC 200 OK traffic cleanly
        step4_stats = summarize_samples(load_tester.phase_samples("step4_single_host_serving"))
        log.info("Step 4 (Single host serving) stats: %s", step4_stats)
        assert step4_stats["ok"] >= 20, f"Expected single surviving host to keep serving 200 OK: {step4_stats}"
        assert survivor_ip in step4_stats["backends"], f"Expected survivor {survivor_ip} serving: {step4_stats}"

        # =========================================================================
        # STEP 5: Restore Hosts, Verify Full Quorum Recovery & Audit Failure Window (rolling.md Step 5)
        # =========================================================================
        load_tester.set_phase(
            "step5_full_restore",
            f"Restoring power to {host1['name']} and {host2['name']}",
        )
        proxmox_harness.power_on_vm(int(host1["vm_id"]))
        proxmox_harness.power_on_vm(int(host2["vm_id"]))

        _wait_k8s_nodes_ready(k8s_env, expected_count=3, timeout_s=360)
        etcd_final = wait_for_etcd_quorum_and_stability(proxmox_harness, all_ips, ssh_user=ssh_user, k8s_env=k8s_env)
        assert etcd_final["healthy_count"] == 3
        _wait_lb_backend_states(local_lb_port, set(all_ips), set(), timeout_s=120)

        # Confirm control-plane write quorum is restored
        _run(
            ["kubectl", "-n", "mvc", "create", "configmap", "quorum-restored-probe", "--from-literal=ok=true"],
            env=k8s_env,
            timeout=30,
        )
        _run(["kubectl", "-n", "mvc", "delete", "configmap", "quorum-restored-probe"], env=k8s_env, timeout=30)
        load_tester.record_event("etcd_write_quorum_restored", "3/3 nodes Ready, 3/3 etcd healthy, write probe OK")
        load_tester.wait_for_samples("step5_full_restore", min_ok=40, min_backends=3, timeout_s=60)

        # Stop load test and audit failure window
        load_tester.stop()
        samples, events = load_tester.snapshot()
        audit = build_rolling_audit(samples, events)
        json_path, md_path = save_rolling_audit(audit, OUTPUT_DIR)
        log.info("Rolling failure audit saved to %s and %s:\n%s", json_path, md_path, format_audit_markdown(audit))

        assert json_path.exists()
        assert md_path.exists()
        assert audit["overall"]["ok"] >= 100
        assert audit["overall"]["error_rate"] < 0.15, f"Overall error rate exceeded SLO: {audit['overall']}"
    finally:
        if load_tester is not None:
            load_tester.stop()
        proxmox_harness.stop_ha_load_balancer()
        for fwd in (lb_fwd, reg_fwd, api_fwd):
            if fwd is not None:
                proxmox_harness.stop_port_forward(fwd)
        # Ensure all VMs are powered on or destroyed cleanly
        if tf_state.exists():
            try:
                _run(
                    [
                        "tofu",
                        f"-chdir={IAC_TF_DIR}",
                        "destroy",
                        "-input=false",
                        "-auto-approve",
                        f"-state={tf_state}",
                        f"-var-file={tf_vars}",
                    ],
                    env=tf_env,
                    timeout=360,
                )
            except Exception as exc:
                log.warning("Terraform destroy fallback cleanup for HA VMs: %s", exc)
                for n in nodes_cfg:
                    proxmox_harness.destroy_vm(int(n["vm_id"]))
        else:
            for n in nodes_cfg:
                proxmox_harness.destroy_vm(int(n["vm_id"]))
