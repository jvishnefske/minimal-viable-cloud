"""Airgapped Istio service mesh + minimal Flux CD bootstrap and GitOps reconciliation verification."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import textwrap
import time
from pathlib import Path

from harness.config import BUNDLE_MANIFESTS_DIR, MANIFESTS_DIR
from harness.guest import GuestCluster
from harness.proxmox import ProxmoxHarness

log = logging.getLogger(__name__)


def _kubectl_env(kubeconfig: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["KUBECONFIG"] = str(kubeconfig)
    return env


def _run_k8s(
    cmd: list[str],
    kubeconfig: Path,
    *,
    timeout: int = 300,
    input_text: str | None = None,
    check: bool = True,
) -> str:
    log.info("+ %s", " ".join(cmd))
    res = subprocess.run(
        cmd,
        env=_kubectl_env(kubeconfig),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout


def _install_istio_airgap(kc: Path, distro: str) -> None:
    istio_manifest = BUNDLE_MANIFESTS_DIR / "istio-install.yaml"
    log.info("Installing minimal Istio control plane offline on %s from %s ...", distro, istio_manifest)

    # Server-side apply handles large Istio CRDs cleanly; apply twice in case CRDs establish on first pass
    _run_k8s(
        ["kubectl", "apply", "--server-side", "--force-conflicts", "-f", str(istio_manifest)],
        kc,
        timeout=180,
        check=False,
    )
    time.sleep(3)
    _run_k8s(
        ["kubectl", "apply", "--server-side", "--force-conflicts", "-f", str(istio_manifest)],
        kc,
        timeout=180,
    )

    log.info("Waiting for Istio control plane (istiod) to become Available on %s ...", distro)
    _run_k8s(
        ["kubectl", "-n", "istio-system", "wait", "--for=condition=Available", "deployment/istiod", "--timeout=4m"],
        kc,
        timeout=260,
    )


def _install_flux_airgap(kc: Path, distro: str) -> None:
    flux_manifest = BUNDLE_MANIFESTS_DIR / "flux-install.yaml"
    log.info("Installing minimal Flux CD offline on %s from %s ...", distro, flux_manifest)

    _run_k8s(["kubectl", "apply", "-f", str(flux_manifest)], kc, timeout=120, check=False)
    time.sleep(3)
    _run_k8s(["kubectl", "apply", "-f", str(flux_manifest)], kc, timeout=120)

    for ctrl in ("source-controller", "kustomize-controller"):
        _run_k8s(
            ["kubectl", "-n", "flux-system", "wait", "--for=condition=Available", f"deployment/{ctrl}", "--timeout=4m"],
            kc,
            timeout=260,
        )


def _verify_istio_mesh_on_services(kc: Path, distro: str) -> None:
    """Assert that all 3 Connect RPC services run with Istio sidecar injection + STRICT mTLS."""
    raw = _run_k8s(["kubectl", "-n", "mvc", "get", "pods", "-o", "json"], kc, timeout=30)
    pods = json.loads(raw).get("items", [])

    for app in ("time-server", "time-interval-server", "time-interval-client"):
        matching = [p for p in pods if p.get("metadata", {}).get("labels", {}).get("app") == app]
        assert matching, f"No pod found for {app} in namespace mvc on {distro}"
        pod = matching[0]
        statuses = pod.get("status", {}).get("containerStatuses", [])
        names = {s["name"] for s in statuses}
        assert "istio-proxy" in names, f"Expected istio-proxy sidecar on {app} ({distro}), got containers: {names}"
        assert len(statuses) >= 2 and all(s.get("ready") for s in statuses), (
            f"Expected all containers (app + istio-proxy) ready on {app} ({distro}): {statuses}"
        )

    # Confirm Istio mesh CRDs were reconciled by Flux
    pa = _run_k8s(["kubectl", "-n", "mvc", "get", "peerauthentication", "mvc-strict-mtls", "-o", "jsonpath={.spec.mtls.mode}"], kc, timeout=30).strip()
    assert pa == "STRICT", f"Expected PeerAuthentication STRICT on {distro}, got: {pa}"
    log.info("Verified Istio sidecars (2/2) + STRICT mTLS on all 3 Connect RPC services (%s).", distro)


def deploy_via_flux(pve: ProxmoxHarness, cluster: GuestCluster) -> None:
    """Install Istio + Flux offline and reconcile the distro overlay from a real GitRepository."""
    kc = cluster.kubeconfig_path
    distro = cluster.distro

    nodes = _run_k8s(["kubectl", "get", "nodes", "-o", "wide"], kc, timeout=60)
    log.info("Cluster nodes (%s):\n%s", distro, nodes.strip())

    # 1. Install Istio control plane & Flux controllers completely offline
    _install_istio_airgap(kc, distro)
    _install_flux_airgap(kc, distro)

    # 2. Publish manifests/ as a real Git repository served by Proxmox over HTTP
    repo_url = pve.publish_git_repo(f"mvc-{distro}", MANIFESTS_DIR)

    flux_resources = textwrap.dedent(
        f"""\
        apiVersion: source.toolkit.fluxcd.io/v1
        kind: GitRepository
        metadata:
          name: mvc-repo
          namespace: flux-system
        spec:
          interval: 15s
          url: {repo_url}
          ref:
            branch: main
        ---
        apiVersion: kustomize.toolkit.fluxcd.io/v1
        kind: Kustomization
        metadata:
          name: mvc-app
          namespace: flux-system
        spec:
          interval: 15s
          path: ./overlays/{distro}
          prune: true
          wait: true
          timeout: 5m
          sourceRef:
            kind: GitRepository
            name: mvc-repo
        """
    )

    log.info("Applying Flux GitRepository and Kustomization for %s...", distro)
    _run_k8s(["kubectl", "apply", "-f", "-"], kc, input_text=flux_resources, timeout=60)

    log.info("Waiting for Flux GitRepository/mvc-repo to become Ready...")
    _run_k8s(
        ["kubectl", "-n", "flux-system", "wait", "--for=condition=Ready", "gitrepository/mvc-repo", "--timeout=3m"],
        kc,
        timeout=210,
    )

    log.info("Waiting for Flux Kustomization/mvc-app to reconcile and become Ready...")
    try:
        _run_k8s(
            ["kubectl", "-n", "flux-system", "wait", "--for=condition=Ready", "kustomization/mvc-app", "--timeout=6m"],
            kc,
            timeout=390,
        )
    except Exception:
        for diag_cmd in (
            ["kubectl", "-n", "flux-system", "get", "gitrepositories,kustomizations", "-o", "wide"],
            ["kubectl", "-n", "istio-system", "get", "pods", "-o", "wide"],
            ["kubectl", "-n", "mvc", "get", "pods,svc", "-o", "wide"],
            ["kubectl", "-n", "mvc", "describe", "pods"],
        ):
            try:
                log.error("DIAG %s:\n%s", " ".join(diag_cmd), _run_k8s(diag_cmd, kc, timeout=30, check=False))
            except Exception:
                pass
        raise

    for deploy in ("tempo", "grafana", "time-server", "time-interval-server", "time-interval-client"):
        _run_k8s(
            ["kubectl", "-n", "mvc", "wait", "--for=condition=Available", f"deployment/{deploy}", "--timeout=3m"],
            kc,
            timeout=200,
        )

    _verify_istio_mesh_on_services(kc, distro)

    pods = _run_k8s(["kubectl", "-n", "mvc", "get", "pods", "-o", "wide"], kc, timeout=30)
    log.info("Flux reconciled Istio-meshed workloads on %s:\n%s", distro, pods.strip())
    time.sleep(5)
