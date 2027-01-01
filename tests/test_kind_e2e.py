"""Lightweight kind-based end-to-end test (Flux OCI on GHCR + Istio + OTel/Tempo + Prometheus).

Requires an already-bootstrapped kind cluster with Flux installed (see
.github/workflows/kind-e2e.yml); Flux installs Istio from the mvc-infra artifact. No Proxmox, no airgap bundle, and no nested KVM are used.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import requests

from harness.config import MANIFESTS_DIR
from harness.images import pick_free_port
from harness.kind_ci import (
    MESH_APPS,
    assert_istio_version_synced,
    assert_mesh_pods_injected_2_of_2,
    assert_proxies_synced,
    render_ghcr_flux_manifests,
)
from harness.observability import wait_for_istio_metrics, wait_for_otel_trace
from minimal_viable_cloud.infra_artifact import INFRA_KUSTOMIZATIONS, render_infra_artifact

log = logging.getLogger(__name__)

pytestmark = pytest.mark.kind

KIND_OVERLAY = "fedora-coreos"
EXPECTED_INTERVAL_DELAY_MS = 75
MIN_OBSERVED_DURATION_MS = int(EXPECTED_INTERVAL_DELAY_MS * 0.65)
OCI_SOURCE_URL = "https://github.com/jvishnefske/minimal-viable-cloud"
CONNECT_JSON_HEADERS = {"Content-Type": "application/json"}


def _run(cmd: list[str], *, input_text: str | None = None, timeout: int = 360) -> str:
    log.info("+ %s", " ".join(cmd))
    res = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout


@contextlib.contextmanager
def _port_forward(namespace: str, target: str, remote_port: int) -> Iterator[int]:
    local_port = pick_free_port()
    proc = subprocess.Popen(
        ["kubectl", "-n", namespace, "port-forward", target, f"{local_port}:{remote_port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                raise RuntimeError(f"port-forward {target}:{remote_port} exited early:\n{out}\n{err}")
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=1.0):
                    break
            except OSError:
                time.sleep(0.25)
        else:
            raise TimeoutError(f"Timed out waiting for port-forward {target}:{remote_port} on :{local_port}")
        yield local_port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _deploy_flux_oci_from_ghcr(work_dir: Path) -> None:
    registry = os.environ.get("MVC_KIND_GHCR_REGISTRY", "ghcr.io/jvishnefske").strip().rstrip("/")
    tag = os.environ.get("MVC_KIND_ARTIFACT_TAG", "kind-local").strip()
    revision = os.environ.get("MVC_KIND_GIT_REV", f"{tag}@sha1:0000000000000000000000000000000000000001").strip()
    secret_name = os.environ.get("MVC_KIND_FLUX_SECRET", "").strip() or None

    for name in ("infra", "app"):
        out_dir = work_dir / f"ghcr-{name}"
        out_dir.mkdir(parents=True, exist_ok=True)
        if name == "infra":
            # Same artifact as the MVC path: Flux installs Istio CRDs, then istiod, then the platform.
            render_infra_artifact(MANIFESTS_DIR, out_dir)
        else:
            rendered_kustomize = _run(
                ["kubectl", "kustomize", str(MANIFESTS_DIR / "overlays" / KIND_OVERLAY)], timeout=60
            )
            (out_dir / "all.yaml").write_text(rendered_kustomize, encoding="utf-8")

        repo = f"mvc-{name}"
        _run(
            [
                "flux",
                "push",
                "artifact",
                f"oci://{registry}/{repo}:{tag}",
                f"--path={out_dir}",
                f"--source={OCI_SOURCE_URL}",
                f"--revision={revision}",
                f"--annotations=org.opencontainers.image.source={OCI_SOURCE_URL}",
            ],
            timeout=120,
        )
        flux_yaml = render_ghcr_flux_manifests(
            name,
            registry=registry,
            repo=repo,
            tag=tag,
            secret_name=secret_name,
        )
        _run(["kubectl", "apply", "-f", "-"], input_text=flux_yaml, timeout=60)

    for name in ("infra", "app"):
        _run(["flux", "reconcile", "source", "oci", f"mvc-{name}", "--timeout=3m"], timeout=210)
    for ks in (*INFRA_KUSTOMIZATIONS, "mvc-app"):
        _run(["flux", "reconcile", "kustomization", ks, "--timeout=5m"], timeout=330)


def _wait_for_proxies_synced(timeout_s: float = 90.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err: AssertionError | None = None
    while time.monotonic() < deadline:
        raw_json = _run(["istioctl", "proxy-status", "-o", "json"], timeout=30)
        try:
            assert_proxies_synced(raw_json, namespace="mvc", expected_apps=MESH_APPS)
            return
        except AssertionError as exc:
            last_err = exc
            time.sleep(3.0)
    raise AssertionError(f"Istio proxies did not reach SYNCED within {timeout_s}s: {last_err}")


def _call_interval_client_once() -> dict[str, Any]:
    stdout = _run(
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
        timeout=60,
    ).strip()
    return dict(json.loads(stdout.splitlines()[-1]))


def _assert_port_forward_services() -> None:
    with _port_forward("mvc", "svc/time-server", 8080) as port:
        health = requests.get(f"http://127.0.0.1:{port}/healthz", timeout=10)
        assert health.status_code == 200
        assert health.text == "ok"
        resp = requests.post(
            f"http://127.0.0.1:{port}/time.v1.TimeService/GetTime",
            headers=CONNECT_JSON_HEADERS,
            json={},
            timeout=10,
        )
        assert resp.status_code == 200, f"GetTime failed: {resp.status_code} {resp.text}"
        body = resp.json()
        assert body.get("osDistro") == KIND_OVERLAY
        assert body.get("currentTime")
        assert body.get("hostname")

    with _port_forward("mvc", "svc/time-interval-server", 8081) as port:
        health = requests.get(f"http://127.0.0.1:{port}/healthz", timeout=10)
        assert health.status_code == 200
        assert health.text == "ok"
        resp = requests.post(
            f"http://127.0.0.1:{port}/interval.v1.TimeIntervalService/GetInterval",
            headers=CONNECT_JSON_HEADERS,
            json={"delayMs": EXPECTED_INTERVAL_DELAY_MS},
            timeout=15,
        )
        assert resp.status_code == 200, f"GetInterval failed: {resp.status_code} {resp.text}"
        body = resp.json()
        assert body.get("osDistro") == KIND_OVERLAY
        assert int(body.get("durationMs", 0)) >= MIN_OBSERVED_DURATION_MS
        assert body.get("timeServerHost")
        assert body.get("intervalServerHost")


def _assert_prometheus_mtls_requests(grafana_port: int) -> None:
    url = f"http://127.0.0.1:{grafana_port}/api/datasources/proxy/uid/prometheus/api/v1/query"
    query = (
        'sum(istio_requests_total{reporter="destination",'
        'destination_workload=~"time-.*",connection_security_policy="mutual_tls"})'
    )
    resp = requests.get(url, params={"query": query}, timeout=10)
    assert resp.status_code == 200, f"Prometheus mTLS query failed: {resp.status_code} {resp.text}"
    result = resp.json().get("data", {}).get("result", [])
    assert result, f"Expected mutual_tls Istio requests > 0, got empty result: {resp.text}"
    assert float(result[0]["value"][1]) > 0, f"Expected mutual_tls Istio requests > 0, got {result}"


def test_kind_flux_istio_observability_e2e(tmp_path: Path) -> None:
    """Deploy infra + app via Flux OCI on GHCR and verify Istio, services, Prometheus, and Tempo."""
    _deploy_flux_oci_from_ghcr(tmp_path)

    # 1. Sidecar injection (2/2 containers ready) and STRICT mTLS policy
    pods = json.loads(_run(["kubectl", "-n", "mvc", "get", "pods", "-o", "json"], timeout=30))["items"]
    assert_mesh_pods_injected_2_of_2(pods)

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
        timeout=30,
    ).strip()
    assert mtls_mode == "STRICT"

    # 2. Live istioctl validation (fail on any Warning or Error; install ran with --verify)
    version_json = _run(["istioctl", "version", "-o", "json"], timeout=60)
    istio_ver = assert_istio_version_synced(version_json, namespace="mvc", expected_apps=MESH_APPS)
    log.info("istioctl version verified control plane + data plane at %s", istio_ver)
    _run(["istioctl", "analyze", "-A", "--failure-threshold", "Warning"], timeout=60)
    proxy_table = _run(["istioctl", "proxy-status"], timeout=30)
    log.info("istioctl proxy-status:\n%s", proxy_table)
    _wait_for_proxies_synced()

    # 3. All three time services respond (port-forward + in-mesh client chain over STRICT mTLS)
    _assert_port_forward_services()
    rpc_result = _call_interval_client_once()
    log.info("time-interval-client --once result: %s", rpc_result)
    assert rpc_result["os_distro"] == KIND_OVERLAY
    assert int(rpc_result["duration_ms"]) >= MIN_OBSERVED_DURATION_MS
    rpc_trace_id = str(rpc_result["trace_id"])
    assert len(rpc_trace_id) == 32

    # 4. Prometheus Istio request rate > 0 (with live traffic driven during poll) & mutual_tls proof
    with _port_forward("mvc", "svc/grafana", 3000) as grafana_port:
        wait_for_istio_metrics(grafana_port, generate_traffic=_call_interval_client_once, timeout_s=240)
        _assert_prometheus_mtls_requests(grafana_port)

    # 5. Tempo trace spans time-interval-client, time-interval-server, time-server, and Envoy sidecar hops
    with _port_forward("mvc", "svc/tempo", 3200) as tempo_port:
        trace_id, _ = wait_for_otel_trace(tempo_port, KIND_OVERLAY, trace_id=rpc_trace_id, timeout_s=180)
        assert trace_id == rpc_trace_id
