"""Minimal command runner and pure helpers for end-to-end IaC tests (outside of iac/)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from harness.config import (
    BUNDLE_SSH_DIR,
    BUNDLE_TF_PLUGINS_DIR,
    CEPH_STORAGE_ID,
    IAC_DIR,
    IAC_TF_DIR,
    MANIFESTS_DIR,
    PVE_BRIDGE_IP,
    PVE_HOSTNAME,
    PVE_OCI_REGISTRY_PORT,
)
from harness.images import pick_free_port
from harness.observability import (
    capture_grafana_dashboard_screenshot,
    capture_grafana_trace_screenshot,
    capture_logs_evidence_screenshot,
    capture_prometheus_query_screenshot,
    wait_for_istio_metrics,
    wait_for_otel_trace,
)
from harness.proxmox import ProxmoxHarness, _terminate_proc
from harness.waiting import drain_stream_async, wait_for_log
from minimal_viable_cloud.infra_artifact import INFRA_KUSTOMIZATIONS, render_infra_artifact

log = logging.getLogger(__name__)

# Matches INTERVAL_DELAY_MS configured on time-interval-client deployment
EXPECTED_INTERVAL_DELAY_MS = 75
MIN_OBSERVED_DURATION_MS = int(EXPECTED_INTERVAL_DELAY_MS * 0.65)
MESH_APPS = ("time-server", "time-interval-server", "time-interval-client")


def _run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: int = 900,
) -> str:
    log.info("+ %s", " ".join(cmd))
    res = subprocess.run(
        cmd,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout


def rewrite_kubeconfig_server(raw_kubeconfig: str, local_api_port: int) -> str:
    """Rewrite the cluster API server URL in a kubeconfig YAML to point at a local SSH tunnel port."""
    lines = []
    for line in raw_kubeconfig.splitlines():
        if line.strip().startswith("server: https://"):
            indent = line[: len(line) - len(line.lstrip())]
            lines.append(f"{indent}server: https://127.0.0.1:{local_api_port}")
        else:
            lines.append(line)
    return "\n".join(lines) + "\n"


def build_tf_vars(
    *,
    api_base: str,
    password_file: Path,
    pve_ssh_port: int,
    airgap_http_base: str,
    airgap_ca_pem: str,
    oci_images: list[str],
    snap_install_order: list[str],
    guest_cfg: dict[str, Any],
    work_dir: Path,
) -> dict[str, Any]:
    """Build the Terraform/OpenTofu variables payload for a guest OS test run.

    A guest config with ``nodes`` (HA) sets ``node_count``/``ha_nodes``; the last node is the
    single-node ``vm_*`` stand-in and the API endpoint the module reports.
    """
    nodes = list(guest_cfg.get("nodes", []))
    if nodes:
        last = nodes[-1]
        guest_cfg = {**guest_cfg, "vmid": last["vm_id"], "name": last["name"], "ip": last["ip"], "mac": last["mac"]}
    payload = {
        "os_variant": str(guest_cfg.get("os_variant", guest_cfg["distro"])),
        "proxmox_endpoint": api_base,
        "proxmox_password_file": str(password_file),
        "proxmox_node": PVE_HOSTNAME,
        "proxmox_ssh_host": "127.0.0.1",
        "proxmox_ssh_port": pve_ssh_port,
        "ceph_storage_id": CEPH_STORAGE_ID,
        "template_vm_id": int(guest_cfg.get("template_vmid", 901)),
        "vm_id": int(guest_cfg["vmid"]),
        "vm_name": str(guest_cfg["name"]),
        "vm_ip": str(guest_cfg["ip"]),
        "vm_mac": str(guest_cfg["mac"]),
        "vm_memory_mb": int(guest_cfg["ram_mb"]),
        "vm_cpus": int(guest_cfg["cpus"]),
        "ssh_private_key_path": str(BUNDLE_SSH_DIR / "id_ed25519"),
        "ssh_public_key_path": str(BUNDLE_SSH_DIR / "id_ed25519.pub"),
        "airgap_http_base": airgap_http_base,
        "airgap_ca_pem": airgap_ca_pem,
        "airgap_dns_server": PVE_BRIDGE_IP,
        "oci_images": list(oci_images),
        "snap_install_order": list(snap_install_order),
        "work_dir": str(work_dir),
    }
    if nodes:
        payload |= {"node_count": len(nodes), "ha_nodes": nodes}
    return payload


def assert_istio_sidecars_ready(pods: list[dict[str, Any]], apps: tuple[str, ...] = MESH_APPS) -> None:
    """Assert each active (non-terminating) app pod has a ready istio-proxy sidecar and ready app container."""
    for app in apps:
        matching = [
            p
            for p in pods
            if p.get("metadata", {}).get("labels", {}).get("app") == app
            and p.get("metadata", {}).get("deletionTimestamp") is None
        ]
        assert matching, f"No active (non-terminating) pod found with label app={app} in namespace mvc"
        pod = matching[0]
        app_statuses = pod.get("status", {}).get("containerStatuses", [])
        init_statuses = pod.get("status", {}).get("initContainerStatuses", [])
        all_statuses = app_statuses + init_statuses
        proxy_status = next((s for s in all_statuses if s.get("name") == "istio-proxy"), None)
        assert proxy_status is not None, f"Missing istio-proxy on {app}; statuses={all_statuses}"
        assert proxy_status.get("ready") is True, f"istio-proxy not ready on {app}: {proxy_status}"
        assert app_statuses and all(s.get("ready") for s in app_statuses), (
            f"App container not ready on {app}: {app_statuses}"
        )


def deploy_gitops(
    pve: ProxmoxHarness,
    k8s_env: dict[str, str],
    work_dir: Path,
    app_overlay: str,
    tag: str,
    app_timeout_s: int = 330,
) -> None:
    """Publish the two gitless OCI artifacts and reconcile them in order.

    - ``mvc-infra``: Istio CRDs, istiod, then ``manifests/infra`` (namespace, Istio logging/metrics/tracing,
      Tempo, Prometheus, Grafana) as three Kustomizations chained by dependsOn (Flux installs Istio)
    - ``mvc-app``: ``manifests/overlays/<app_overlay>`` (test service); its Kustomization dependsOn mvc-infra
    """
    local_reg_port, reg_fwd = pve.start_port_forward(PVE_BRIDGE_IP, PVE_OCI_REGISTRY_PORT)
    try:
        for name in ("infra", "app"):
            out_dir = work_dir / f"gitless-{name}"
            out_dir.mkdir(parents=True, exist_ok=True)
            if name == "infra":
                render_infra_artifact(MANIFESTS_DIR, out_dir, env=k8s_env)
            else:
                src = MANIFESTS_DIR / "overlays" / app_overlay
                (out_dir / "all.yaml").write_text(
                    _run(["kubectl", "kustomize", str(src)], env=k8s_env, timeout=60), encoding="utf-8"
                )
            _run(
                [
                    "flux",
                    "push",
                    "artifact",
                    f"oci://127.0.0.1:{local_reg_port}/mvc-{name}:{tag}",
                    f"--path={out_dir}",
                    "--source=gitless://minimal-viable-cloud",
                    f"--revision={tag}@sha1:0000000000000000000000000000000000000001",
                    "--insecure-registry",
                ],
                env=k8s_env,
                timeout=120,
            )
            tpl = (IAC_DIR / "gitops" / f"flux-{name}.yaml.tftpl").read_text(encoding="utf-8")
            rendered = (
                tpl.replace("${oci_registry}", pve.oci_registry_addr)
                .replace("${oci_repo}", f"mvc-{name}")
                .replace("${oci_tag}", tag)
            )
            _run(["kubectl", "apply", "-f", "-"], env=k8s_env, input_text=rendered, timeout=60)
    finally:
        pve.stop_port_forward(reg_fwd)
    # Reconcile each Kustomization in dependsOn order: Istio CRDs, istiod, platform, then the app.
    steps = [*((ks, 330) for ks in INFRA_KUSTOMIZATIONS), ("mvc-app", app_timeout_s)]
    try:
        for source in ("mvc-infra", "mvc-app"):
            _run(["flux", "reconcile", "source", "oci", source, "--timeout=3m"], env=k8s_env, timeout=210)
        for ks, timeout_s in steps:
            _run(
                ["flux", "reconcile", "kustomization", ks, f"--timeout={timeout_s // 60}m"],
                env=k8s_env,
                timeout=timeout_s + 60,
            )
    except RuntimeError:
        _log_flux_diagnostics(k8s_env)
        raise


def _log_flux_diagnostics(k8s_env: dict[str, str]) -> None:
    """Log cluster state that explains a Flux reconcile failure (best effort)."""
    for cmd in (
        ["kubectl", "-n", "flux-system", "get", "kustomization", "-o", "yaml"],
        ["kubectl", "-n", "mvc", "get", "pods", "-o", "wide"],
        ["kubectl", "-n", "mvc", "get", "events", "--sort-by=.lastTimestamp"],
        ["kubectl", "-n", "mvc", "describe", "pods"],
        ["kubectl", "-n", "istio-system", "get", "pods", "-o", "wide"],
    ):
        try:
            log.error("DIAG (%s):\n%s", " ".join(cmd), _run(cmd, env=k8s_env, timeout=30)[-4000:])
        except Exception as exc:
            log.error("DIAG (%s) failed: %s", " ".join(cmd), exc)


def run_iac_e2e_test(
    pve: ProxmoxHarness,
    guest_cfg: dict[str, Any],
    work_dir: Path,
) -> tuple[str, Path]:
    """Execute the 5 minimal end-to-end steps against standalone IaC:
    1. Bring up IaC (`tofu init` + `tofu apply`: Butane -> Ignition -> Terraform + Istio + Flux)
    2. Generate gitless GitOps manifest & push OCI artifact (`kubectl kustomize` + `flux push artifact`)
    3. Reconcile Flux (`flux reconcile source oci` + `flux reconcile kustomization`)
    4. Call Connect RPC service over Istio STRICT mTLS (`time-interval-client --once`)
    5. Assert exact RPC trace + per-hop Istio Envoy spans in Tempo & screenshot Grafana
    """
    distro = str(guest_cfg["distro"])
    vmid = int(guest_cfg["vmid"])
    tf_state = work_dir / "terraform.tfstate"
    tf_vars = work_dir / "vars.tfvars.json"
    tf_data_dir = work_dir / ".terraform"

    vars_payload = build_tf_vars(
        api_base=pve.api_base,
        password_file=pve.password_file,
        pve_ssh_port=pve.ssh_port,
        airgap_http_base=pve.airgap_http_base,
        airgap_ca_pem=pve.airgap_ca_pem,
        oci_images=pve.bundle_manifest["oci_images"],
        snap_install_order=pve.bundle_manifest["snap_install_order"],
        guest_cfg=guest_cfg,
        work_dir=work_dir,
    )
    tf_vars.write_text(json.dumps(vars_payload, indent=2), encoding="utf-8")

    tf_env = os.environ.copy()
    tf_env["TF_DATA_DIR"] = str(tf_data_dir)
    tf_env["TF_IN_AUTOMATION"] = "1"

    api_fwd = None
    reg_fwd = None
    tempo_fwd = None
    grafana_fwd = None
    prom_pf: subprocess.Popen[bytes] | None = None

    try:
        # Stream compressed .raw.zst directly over SSH into Ceph RBD template (zero SCP / PVE disk copy)
        pve.ensure_guest_template_in_ceph(distro)

        # 1. Bring up IaC (Butane YAML -> Ignition JSON -> Terraform Provisioning + Istio + Flux)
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
            timeout=900,
        )

        outputs = json.loads(
            _run(
                ["tofu", f"-chdir={IAC_TF_DIR}", "output", f"-state={tf_state}", "-json"],
                env=tf_env,
                timeout=30,
            )
        )
        vm_ip = str(outputs["vm_ip"]["value"])
        ssh_user = str(outputs["ssh_user"]["value"])
        k8s_api_port = int(outputs["k8s_api_port"]["value"])
        kubeconfig_cmd = str(outputs["kubeconfig_cmd"]["value"])
        assert len(str(outputs["config_sha256"]["value"])) == 64

        vm_cfg = pve.pve_ssh(f"qm config {vmid}").stdout
        assert f"{CEPH_STORAGE_ID}:" in vm_cfg, f"Expected Ceph RBD disk in VM config:\n{vm_cfg}"

        raw_kc = pve.guest_ssh(vm_ip, ssh_user, kubeconfig_cmd, timeout=60).stdout
        local_api_port, api_fwd = pve.start_port_forward(vm_ip, k8s_api_port)
        kubeconfig = work_dir / f"kubeconfig-{distro}.yaml"
        kubeconfig.write_text(rewrite_kubeconfig_server(raw_kc, local_api_port), encoding="utf-8")
        k8s_env = os.environ.copy()
        k8s_env["KUBECONFIG"] = str(kubeconfig)

        # 2+3. Push gitless OCI artifacts (infra, then test service) and reconcile Flux
        deploy_gitops(pve, k8s_env, work_dir, distro, distro)

        pods = json.loads(_run(["kubectl", "-n", "mvc", "get", "pods", "-o", "json"], env=k8s_env, timeout=30))["items"]
        assert_istio_sidecars_ready(pods)
        mtls_mode = _run(
            [
                "kubectl",
                "-n",
                "istio-system",
                "get",
                "peerauthentication",
                "mvc-strict-mtls",
                "-o",
                "jsonpath={.spec.mtls.mode}",
            ],
            env=k8s_env,
            timeout=30,
        ).strip()
        assert mtls_mode == "STRICT"

        # 4. Call Connect RPC service through Istio STRICT mTLS mesh
        call_stdout = _run(
            [
                "kubectl",
                "-n",
                "mvc",
                "exec",
                "deployment/time-interval-client",
                "-c",
                "time-interval-client",
                "--",
                "/usr/local/bin/time-interval-client",
                "--once",
            ],
            env=k8s_env,
            timeout=60,
        ).strip()
        rpc_result = json.loads(call_stdout.splitlines()[-1])
        log.info("Connect RPC call over Istio mTLS (%s): %s", distro, rpc_result)
        assert rpc_result["os_distro"] == distro
        assert int(rpc_result["duration_ms"]) >= MIN_OBSERVED_DURATION_MS, (
            f"Expected observed duration >= {MIN_OBSERVED_DURATION_MS}ms "
            f"(delay={EXPECTED_INTERVAL_DELAY_MS}ms), got {rpc_result}"
        )
        rpc_trace_id = str(rpc_result["trace_id"])
        assert len(rpc_trace_id) == 32, f"Invalid OTel trace_id from RPC call: {rpc_trace_id}"

        # 5. Verify the EXACT RPC trace ID (with all 3 services + per-hop Istio Envoy spans) in Tempo & screenshot Grafana
        tempo_port, tempo_fwd = pve.start_port_forward(vm_ip, 30320)
        grafana_port, grafana_fwd = pve.start_port_forward(vm_ip, 30300)
        trace_id, _ = wait_for_otel_trace(
            tempo_port,
            distro,
            trace_id=rpc_trace_id,
            timeout_s=180,
            k8s_env=k8s_env,
        )
        assert trace_id == rpc_trace_id
        screenshot_path = capture_grafana_trace_screenshot(grafana_port, trace_id, distro, k8s_env=k8s_env)

        # 6. Capture container + Envoy sidecar logs evidence screenshot
        logs_path = capture_logs_evidence_screenshot(k8s_env, distro, trace_id=trace_id)
        assert logs_path.exists()

        # 7. Istio metrics reach Prometheus; capture Prometheus query + provisioned Grafana dashboard screenshots
        observed_rate = wait_for_istio_metrics(
            grafana_port,
            generate_traffic=lambda: _run(
                [
                    "kubectl",
                    "-n",
                    "mvc",
                    "exec",
                    "deployment/time-interval-client",
                    "-c",
                    "time-interval-client",
                    "--",
                    "/usr/local/bin/time-interval-client",
                    "--once",
                ],
                env=k8s_env,
                timeout=60,
            ),
            k8s_env=k8s_env,
        )
        assert observed_rate > 0
        prom_port = pick_free_port()
        prom_pf = subprocess.Popen(
            ["kubectl", "-n", "mvc", "port-forward", "svc/prometheus", f"{prom_port}:9090"],
            env=k8s_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert prom_pf.stdout is not None
        wait_for_log(prom_pf.stdout, rf"Forwarding from 127\.0\.0\.1:{prom_port}", timeout_s=30)
        drain_stream_async(prom_pf.stdout)
        prom_path, prom_value = capture_prometheus_query_screenshot(
            grafana_port,
            distro,
            k8s_env=k8s_env,
            prometheus_port=prom_port,
        )
        assert prom_path.exists() and prom_value > 0
        dashboard_path = capture_grafana_dashboard_screenshot(grafana_port, distro, k8s_env=k8s_env)
        assert dashboard_path.exists()
        return trace_id, screenshot_path
    finally:
        _terminate_proc(prom_pf, timeout=5)
        for fwd in (grafana_fwd, tempo_fwd, reg_fwd, api_fwd):
            if fwd is not None:
                pve.stop_port_forward(fwd)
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
                    timeout=300,
                )
            except Exception as exc:
                log.warning("Terraform destroy fallback cleanup for VM %d: %s", vmid, exc)
                pve.destroy_vm(vmid)
        else:
            pve.destroy_vm(vmid)
