"""Minimal command runner for end-to-end IaC tests (outside of iac/)."""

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
from harness.observability import capture_grafana_trace_screenshot, wait_for_otel_trace
from harness.proxmox import ProxmoxHarness

log = logging.getLogger(__name__)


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
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout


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
      5. Screenshot OTel trace in Grafana (`output/grafana-<distro>.png`)
    """
    distro = str(guest_cfg["distro"])
    vmid = int(guest_cfg["vmid"])
    tf_state = work_dir / "terraform.tfstate"
    tf_vars = work_dir / "vars.tfvars.json"
    tf_data_dir = work_dir / ".terraform"

    tf_vars.write_text(
        json.dumps(
            {
                "os_variant": distro,
                "enable_istio": True,
                "proxmox_endpoint": pve.api_base,
                "proxmox_password_file": str(pve.password_file),
                "proxmox_node": PVE_HOSTNAME,
                "proxmox_ssh_host": "127.0.0.1",
                "proxmox_ssh_port": pve.ssh_port,
                "ceph_storage_id": CEPH_STORAGE_ID,
                "vm_id": vmid,
                "vm_name": str(guest_cfg["name"]),
                "vm_ip": str(guest_cfg["ip"]),
                "vm_mac": str(guest_cfg["mac"]),
                "vm_memory_mb": int(guest_cfg["ram_mb"]),
                "vm_cpus": int(guest_cfg["cpus"]),
                "ssh_private_key_path": str(BUNDLE_SSH_DIR / "id_ed25519"),
                "ssh_public_key_path": str(BUNDLE_SSH_DIR / "id_ed25519.pub"),
                "airgap_http_base": pve.airgap_http_base,
                "oci_images": pve.bundle_manifest["oci_images"],
                "snap_install_order": pve.bundle_manifest["snap_install_order"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    tf_env = os.environ.copy()
    tf_env["TF_DATA_DIR"] = str(tf_data_dir)
    tf_env["TF_IN_AUTOMATION"] = "1"

    api_fwd = None
    reg_fwd = None
    tempo_fwd = None
    grafana_fwd = None

    try:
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
        assert outputs["istio_enabled"]["value"] is True
        assert len(str(outputs["config_sha256"]["value"])) == 64

        # Verify VM disk is backed by Proxmox Ceph RBD storage
        vm_cfg = pve.pve_ssh(f"qm config {vmid}").stdout
        assert f"{CEPH_STORAGE_ID}:" in vm_cfg, f"Expected Ceph RBD disk in VM config:\n{vm_cfg}"

        # Extract kubeconfig over SSH tunnel to cluster API
        raw_kc = pve.guest_ssh(vm_ip, ssh_user, kubeconfig_cmd, timeout=60).stdout
        local_api_port, api_fwd = pve.start_port_forward(vm_ip, k8s_api_port)
        kubeconfig = work_dir / f"kubeconfig-{distro}.yaml"
        kubeconfig.write_text(
            "\n".join(
                (f"{line[:len(line)-len(line.lstrip())]}server: https://127.0.0.1:{local_api_port}")
                if line.strip().startswith("server: https://")
                else line
                for line in raw_kc.splitlines()
            )
            + "\n",
            encoding="utf-8",
        )
        k8s_env = os.environ.copy()
        k8s_env["KUBECONFIG"] = str(kubeconfig)

        # 2. Generate gitless GitOps manifest & push OCI artifact (no Git repo!)
        manifest_dir = work_dir / "gitless-manifests"
        manifest_dir.mkdir(parents=True, exist_ok=True)
        rendered = _run(["kubectl", "kustomize", str(MANIFESTS_DIR / "overlays" / distro)], env=k8s_env, timeout=60)
        (manifest_dir / "all.yaml").write_text(rendered, encoding="utf-8")

        local_reg_port, reg_fwd = pve.start_port_forward(PVE_BRIDGE_IP, PVE_OCI_REGISTRY_PORT)
        _run(
            [
                "flux",
                "push",
                "artifact",
                f"oci://127.0.0.1:{local_reg_port}/mvc-manifests:{distro}",
                f"--path={manifest_dir}",
                "--source=gitless://minimal-viable-cloud",
                f"--revision={distro}@sha1:0000000000000000000000000000000000000001",
                "--insecure-registry",
            ],
            env=k8s_env,
            timeout=120,
        )

        # Apply gitless Flux OCIRepository + Kustomization
        ocirepo_yaml = (
            (IAC_DIR / "gitops" / "flux-ocirepo.yaml.tftpl")
            .read_text(encoding="utf-8")
            .replace("${oci_registry}", pve.oci_registry_addr)
            .replace("${oci_repo}", "mvc-manifests")
            .replace("${oci_tag}", distro)
        )
        _run(["kubectl", "apply", "-f", "-"], env=k8s_env, input_text=ocirepo_yaml, timeout=60)

        # 3. Reconcile Flux
        _run(["flux", "reconcile", "source", "oci", "mvc-manifests", "--timeout=3m"], env=k8s_env, timeout=210)
        _run(
            ["flux", "reconcile", "kustomization", "mvc-app", "--with-source", "--timeout=5m"],
            env=k8s_env,
            timeout=330,
        )

        # Confirm all 3 Connect RPC services have Istio sidecars (2/2) + STRICT mTLS
        pods = json.loads(_run(["kubectl", "-n", "mvc", "get", "pods", "-o", "json"], env=k8s_env, timeout=30))["items"]
        for app in ("time-server", "time-interval-server", "time-interval-client"):
            pod = next(p for p in pods if p.get("metadata", {}).get("labels", {}).get("app") == app)
            statuses = pod.get("status", {}).get("containerStatuses", [])
            assert "istio-proxy" in {s["name"] for s in statuses}, f"Missing istio-proxy on {app}"
            assert len(statuses) >= 2 and all(s.get("ready") for s in statuses), f"Containers not ready on {app}"
        mtls_mode = _run(
            ["kubectl", "-n", "mvc", "get", "peerauthentication", "mvc-strict-mtls", "-o", "jsonpath={.spec.mtls.mode}"],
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
        assert int(rpc_result["duration_ms"]) >= 50
        assert rpc_result.get("trace_id")

        # 5. Assert OTel trace in Tempo & capture Grafana screenshot
        tempo_port, tempo_fwd = pve.start_port_forward(vm_ip, 30320)
        grafana_port, grafana_fwd = pve.start_port_forward(vm_ip, 30300)
        trace_id, _ = wait_for_otel_trace(tempo_port, distro, timeout_s=180)
        screenshot_path = capture_grafana_trace_screenshot(grafana_port, trace_id, distro)
        return trace_id, screenshot_path
    finally:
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
