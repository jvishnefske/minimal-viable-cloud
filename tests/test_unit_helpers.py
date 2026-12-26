"""Fast unit tests for pure IaC/observability/butane helpers (no VM or network required)."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from harness.config import GUEST_FEDORA
from harness.observability import extract_trace_details, trace_matches_istio_and_rpc, wait_for_otel_trace
from harness.proxmox import ProxmoxHarness, _write_secret_file
from services.build_oci import (
    IMAGE_REF,
    SERVICE_IMAGE_TAR,
    build_docker_archive,
    read_docker_archive_repo_tags,
)
from tests.iac_helpers import assert_istio_sidecars_ready, build_tf_vars, rewrite_kubeconfig_server


def _sample_complete_trace(distro: str) -> dict:
    return {
        "batches": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": f"time-interval-client-{distro}"}},
                        {"key": "os.distro", "value": {"stringValue": distro}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {"name": "request-time-interval", "attributes": []},
                            {"name": "interval.v1.TimeIntervalService/GetInterval", "attributes": []},
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "time-interval-client.mvc"}},
                        {"key": "istio.mesh_id", "value": {"stringValue": "cluster.local"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "time-interval-server.mvc.svc.cluster.local:8081/*",
                                "attributes": [{"key": "component", "value": {"stringValue": "proxy"}}],
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "time-interval-server.mvc"}},
                        {"key": "istio.mesh_id", "value": {"stringValue": "cluster.local"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "time-server.mvc.svc.cluster.local:8080/*",
                                "attributes": [{"key": "component", "value": {"stringValue": "proxy"}}],
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": f"time-interval-server-{distro}"}},
                        {"key": "os.distro", "value": {"stringValue": distro}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {"name": "interval.v1.TimeIntervalService/GetInterval", "attributes": []},
                            {"name": "wait-interval", "attributes": []},
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "time-server.mvc"}},
                        {"key": "istio.mesh_id", "value": {"stringValue": "cluster.local"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "time-server.mvc.svc.cluster.local:8080/*",
                                "attributes": [{"key": "component", "value": {"stringValue": "proxy"}}],
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": f"time-server-{distro}"}},
                        {"key": "os.distro", "value": {"stringValue": distro}},
                    ]
                },
                "scopeSpans": [{"spans": [{"name": "time.v1.TimeService/GetTime", "attributes": []}]}],
            },
        ]
    }


@pytest.mark.unit
def test_rewrite_kubeconfig_server() -> None:
    raw = (
        "apiVersion: v1\n"
        "clusters:\n"
        "- cluster:\n"
        "    certificate-authority-data: AAA\n"
        "    server: https://10.20.0.10:6443\n"
        "  name: default\n"
    )
    rewritten = rewrite_kubeconfig_server(raw, 54321)
    assert "    server: https://127.0.0.1:54321\n" in rewritten
    assert "10.20.0.10:6443" not in rewritten


@pytest.mark.unit
def test_build_tf_vars(tmp_path: Path) -> None:
    pw = tmp_path / "pw.txt"
    payload = build_tf_vars(
        api_base="https://127.0.0.1:8006/api2/json",
        password_file=pw,
        pve_ssh_port=2222,
        airgap_http_base="https://10.20.0.1:8090/airgap",
        airgap_ca_pem="-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n",
        oci_images=["a.tar", "b.tar"],
        snap_install_order=["core22", "microk8s"],
        guest_cfg=GUEST_FEDORA,
        work_dir=tmp_path,
    )
    assert payload["os_variant"] == "fedora-coreos"
    assert payload["enable_istio"] is True
    assert payload["work_dir"] == str(tmp_path)
    assert payload["vm_id"] == 201
    assert payload["airgap_ca_pem"].startswith("-----BEGIN CERTIFICATE-----")
    assert payload["airgap_dns_server"] == "10.20.0.1"


@pytest.mark.unit
def test_assert_istio_sidecars_ready_ignores_terminating_and_checks_native_sidecar() -> None:
    pods = [
        # Terminating pod for time-server should be ignored
        {
            "metadata": {"labels": {"app": "time-server"}, "deletionTimestamp": "2026-12-25T00:00:00Z"},
            "status": {"containerStatuses": [{"name": "time-server", "ready": False}]},
        },
        {
            "metadata": {"labels": {"app": "time-server"}},
            "status": {
                "containerStatuses": [{"name": "time-server", "ready": True}],
                "initContainerStatuses": [{"name": "istio-proxy", "ready": True}],
            },
        },
        {
            "metadata": {"labels": {"app": "time-interval-server"}},
            "status": {
                "containerStatuses": [
                    {"name": "time-interval-server", "ready": True},
                    {"name": "istio-proxy", "ready": True},
                ],
            },
        },
        {
            "metadata": {"labels": {"app": "time-interval-client"}},
            "status": {
                "containerStatuses": [{"name": "time-interval-client", "ready": True}],
                "initContainerStatuses": [{"name": "istio-proxy", "ready": True}],
            },
        },
    ]
    assert_istio_sidecars_ready(pods)

    with pytest.raises(AssertionError, match="No active"):
        assert_istio_sidecars_ready(pods[:1], apps=("time-server",))


@pytest.mark.unit
def test_extract_and_verify_per_hop_istio_trace() -> None:
    trace = _sample_complete_trace("fedora-coreos")
    summary = extract_trace_details(trace)
    assert trace_matches_istio_and_rpc(summary, "fedora-coreos") is True
    assert trace_matches_istio_and_rpc(summary, "ubuntu-core") is False

    # Removing the second-hop Envoy span must fail the stricter Istio check
    trace_missing_hop = _sample_complete_trace("fedora-coreos")
    trace_missing_hop["batches"] = [
        b
        for b in trace_missing_hop["batches"]
        if not any(
            a["key"] == "service.name" and a["value"].get("stringValue") == "time-server.mvc"
            for a in b["resource"]["attributes"]
        )
    ]
    assert trace_matches_istio_and_rpc(extract_trace_details(trace_missing_hop), "fedora-coreos") is False


@pytest.mark.unit
def test_wait_for_otel_trace_handles_non_json_then_matches_exact_trace_id() -> None:
    bad_resp = MagicMock(status_code=200)
    bad_resp.json.side_effect = ValueError("not json")
    good_resp = MagicMock(status_code=200)
    good_resp.json.return_value = _sample_complete_trace("ubuntu-core")

    with patch("harness.observability.requests.get", side_effect=[bad_resp, good_resp]) as mock_get:
        tid, data = wait_for_otel_trace(30320, "ubuntu-core", trace_id="abcd1234" * 4, timeout_s=10)
    assert tid == "abcd1234" * 4
    assert data == good_resp.json.return_value
    assert mock_get.call_count == 2
    assert f"/api/traces/{tid}" in mock_get.call_args_list[0].args[0]


@pytest.mark.unit
def test_write_secret_file_mode_0600(tmp_path: Path) -> None:
    secret_path = tmp_path / "secret.txt"
    _write_secret_file(secret_path, "super-secret-value")
    assert secret_path.read_text(encoding="utf-8") == "super-secret-value\n"
    assert stat.S_IMODE(secret_path.stat().st_mode) == 0o600


@pytest.mark.unit
def test_butane_compile_helper() -> None:
    sample_bu = "variant: fcos\nversion: 1.5.0\npasswd:\n  users:\n    - name: core\n"
    proc = subprocess.run(
        [sys.executable, "iac/butane/butane_compile.py"],
        input=json.dumps({"butane_yaml": sample_bu}),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert len(out["ignition_sha256"]) == 64
    ign = json.loads(out["ignition_json"])
    assert ign["ignition"]["version"].startswith("3.")
    assert ign["passwd"]["users"][0]["name"] == "core"


@pytest.mark.unit
def test_build_docker_archive_and_read_repo_tags(tmp_path: Path) -> None:
    import tarfile

    fake_bin = tmp_path / "time-server"
    fake_bin.write_bytes(b"#!/bin/sh\n")
    out_tar = tmp_path / SERVICE_IMAGE_TAR
    build_docker_archive([fake_bin], out_tar)
    assert read_docker_archive_repo_tags(out_tar) == {IMAGE_REF}

    empty_tar = tmp_path / "empty.tar"
    with tarfile.open(empty_tar, mode="w"):
        pass
    with pytest.raises(ValueError, match="missing manifest.json"):
        read_docker_archive_repo_tags(empty_tar)


@pytest.mark.unit
def test_prepare_session_service_image_validates_repo_tag(tmp_path: Path) -> None:
    import io
    import tarfile

    harness = object.__new__(ProxmoxHarness)
    harness.session_dir = tmp_path

    def write_tar_with_tag(tag: str):
        def _fake_build(out_tar: Path, **_kwargs: object) -> Path:
            payload = json.dumps([{"Config": "cfg.json", "RepoTags": [tag], "Layers": []}]).encode("utf-8")
            with tarfile.open(out_tar, mode="w") as tf:
                ti = tarfile.TarInfo(name="manifest.json")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            return out_tar

        return _fake_build

    with patch("harness.proxmox.build_service_image_tar", side_effect=write_tar_with_tag(IMAGE_REF)):
        built = harness._prepare_session_service_image()
        assert built == tmp_path / SERVICE_IMAGE_TAR

    with (
        patch(
            "harness.proxmox.build_service_image_tar",
            side_effect=write_tar_with_tag("docker.io/library/mvc-time-services:latest"),
        ),
        pytest.raises(RuntimeError, match=f"missing expected ref {IMAGE_REF}"),
    ):
        harness._prepare_session_service_image()


def test_pinned_session_accepts_only_the_pinned_cert(tmp_path) -> None:
    """The PVE API session verifies a self-signed cert by fingerprint, without verify=False."""
    import hashlib
    import http.server
    import ssl
    import threading

    import requests

    from harness.proxmox import _FingerprintAdapter

    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
         "-days", "1", "-subj", "/CN=pve"],
        check=True, capture_output=True,
    )  # fmt: skip

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"https://127.0.0.1:{server.server_port}/"
    good = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
    try:
        for fingerprint, ok in ((good, True), ("00" * 32, False)):
            session = requests.Session()
            session.mount("https://", _FingerprintAdapter(fingerprint))
            if ok:
                assert session.get(url, timeout=5).text == "ok"
            else:
                with pytest.raises(requests.exceptions.SSLError):
                    session.get(url, timeout=5)
    finally:
        server.shutdown()
