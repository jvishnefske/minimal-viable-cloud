"""Offline unit tests for `mvc preview` orchestration and pin synchronization."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from harness.config import REPO_ROOT
from harness.kind_ci import load_image_lock
from minimal_viable_cloud.cli import app
from minimal_viable_cloud.preview import (
    DEFAULT_PREVIEW_IMAGES,
    ISTIO_SHA256,
    ISTIO_VERSION,
    KIND_SHA256,
    KIND_VERSION,
    _download_verified,
    _extract_tar_binary,
    detect_workload_namespaces,
    ensure_preview_tools,
    load_preview_images,
    parse_load_images,
    run_preview,
    validate_cluster_name,
    validate_wait_timeout,
)
from minimal_viable_cloud.status import CLOUD_STATUS_MARKER, ClusterStatus, IngressEndpoint
from minimal_viable_cloud.validate import validate_manifests

pytestmark = pytest.mark.unit

RUNNER = CliRunner()


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_preview_tool_and_image_pins_match_ci_sources() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "kind-e2e.yml").read_text(encoding="utf-8"))
    env = wf["env"]
    assert KIND_VERSION == env["KIND_VERSION"]
    assert KIND_SHA256 == env["KIND_SHA256"]
    assert ISTIO_VERSION == env["ISTIO_VERSION"]
    assert ISTIO_SHA256 == env["ISTIO_SHA256"]

    ci_pins = load_image_lock()
    preview_pins = load_preview_images()
    assert set(DEFAULT_PREVIEW_IMAGES) == set(ci_pins)
    for key, ci_pin in ci_pins.items():
        assert preview_pins[key].mirror_digest_ref == ci_pin.mirror_digest_ref
        assert DEFAULT_PREVIEW_IMAGES[key].mirror_digest_ref == ci_pin.mirror_digest_ref
        assert DEFAULT_PREVIEW_IMAGES[key].load_as == ci_pin.load_as


def test_preview_smoke_fixture_passes_offline_validation() -> None:
    smoke_dir = REPO_ROOT / "manifests" / "preview-smoke"
    report = validate_manifests(smoke_dir, require_istioctl=False)
    assert report.ok is True, report.errors
    assert report.document_count == 4


def test_detect_workload_namespaces_and_validators() -> None:
    yaml_with_ns = "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: kube-system\n---\napiVersion: v1\nkind: Namespace\nmetadata:\n  name: apps\n"
    assert detect_workload_namespaces(yaml_with_ns) == ["apps"]

    yaml_without_ns = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  namespace: makeict\n"
    assert detect_workload_namespaces(yaml_without_ns) == ["makeict"]

    assert validate_cluster_name("mvc-preview-1") == "mvc-preview-1"
    with pytest.raises(ValueError):
        validate_cluster_name("BAD_NAME")
    assert validate_wait_timeout("180s") == "180s"
    with pytest.raises(ValueError):
        validate_wait_timeout("forever")


def test_extract_tar_binary_and_download_verified_guard(tmp_path: Path) -> None:
    archive = tmp_path / "istio.tar.gz"
    payload = b"#!/bin/sh\necho istioctl\n"
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo("istioctl")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    out_bin = tmp_path / "istioctl"
    _extract_tar_binary(archive, "istioctl", out_bin)
    assert out_bin.read_bytes() == payload

    with pytest.raises(ValueError, match="non-HTTPS"):
        _download_verified("ftp://example.invalid/file", tmp_path / "x", hashlib.sha256(b"x").hexdigest())


def test_ensure_preview_tools_downloads_and_extracts_kubectl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools_dir = tmp_path / "tools"
    monkeypatch.setenv("PATH", "")

    def fake_downloader(url: str, dest: Path, _sha: str) -> None:
        if url.endswith("kind-linux-amd64"):
            dest.write_bytes(b"#!/bin/sh\nexit 0\n")
        else:
            with tarfile.open(dest, "w:gz") as tf:
                data = b"#!/bin/sh\nexit 0\n"
                info = tarfile.TarInfo("istioctl")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["docker", "create"]:
            return _proc("container-123\n")
        if cmd[:2] == ["docker", "cp"]:
            Path(cmd[3]).write_bytes(b"#!/bin/sh\nexit 0\n")
            return _proc()
        return _proc()

    tools = ensure_preview_tools(
        tools_dir,
        kind_node_ref="ghcr.io/jvishnefske/mirror/kindest/node:v1.35.8@sha256:" + "0" * 64,
        runner=fake_runner,
        downloader=fake_downloader,
    )
    assert Path(tools["kind"]).is_file()
    assert Path(tools["istioctl"]).is_file()
    assert Path(tools["kubectl"]).is_file()


def test_parse_load_images_splits_validates_and_dedupes() -> None:
    assert parse_load_images(None) == []
    assert parse_load_images(["a:1,b:2\n ghcr.io/o/c@sha256:abc", "a:1", ""]) == [
        "a:1",
        "b:2",
        "ghcr.io/o/c@sha256:abc",
    ]
    for bad in ("--privileged", "a;rm", "$(id)"):
        with pytest.raises(ValueError, match="Invalid image reference"):
            parse_load_images([bad])


def test_run_preview_load_image_failure_reports_step_and_deletes_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("minimal_viable_cloud.preview.gateway_api_crds", lambda: [])
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    for name in ("kind", "istioctl", "kubectl"):
        p = tools_dir / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    manifest = tmp_path / "app.yaml"
    manifest.write_text(
        "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: demo\n  labels:\n    istio.io/dataplane-mode: ambient\n",
        encoding="utf-8",
    )
    cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(cmd)
        if cmd[1:3] == ["load", "docker-image"]:
            return _proc(stderr='image: "demo/missing:preview" not present locally', returncode=1)
        if "kustomize" in cmd:
            return _proc("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: mvc\n")
        return _proc("No validation issues found")

    with pytest.raises(RuntimeError, match="kind load local image demo/missing:preview failed"):
        run_preview(manifest, tools_dir=tools_dir, load_images=["demo/missing:preview"], runner=fake_runner)
    assert any(c[1:3] == ["delete", "cluster"] for c in cmds)
    assert not any("rendered-app.yaml" in c[-1] for c in cmds)

    with pytest.raises(ValueError, match="Invalid image reference"):
        run_preview(manifest, tools_dir=tools_dir, load_images=["--all"], runner=fake_runner)


def test_run_preview_happy_path_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_crd = {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition", "metadata": {"name": "x"}}
    monkeypatch.setattr("minimal_viable_cloud.preview.gateway_api_crds", lambda: [fake_crd])
    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    for name in ("kind", "istioctl", "kubectl"):
        p = tools_dir / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    manifest = tmp_path / "app.yaml"
    manifest.write_text(
        "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: demo\n  labels:\n    istio.io/dataplane-mode: ambient\n",
        encoding="utf-8",
    )

    cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(cmd)
        if "kustomize" in cmd:
            return _proc("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: mvc\n")
        if "nodes" in cmd:
            return _proc(
                json.dumps(
                    {
                        "items": [
                            {
                                "status": {
                                    "conditions": [{"type": "Ready", "status": "True"}],
                                    "addresses": [{"type": "InternalIP", "address": "172.18.0.2"}],
                                }
                            }
                        ]
                    }
                )
            )
        if "svc" in cmd:
            return _proc(
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {"name": "mvc-ingressgateway", "namespace": "mvc"},
                                "spec": {
                                    "type": "NodePort",
                                    "ports": [{"name": "http2", "port": 80, "nodePort": 30080}],
                                },
                            }
                        ]
                    }
                )
            )
        if "ocirepository,kustomization" in cmd:
            return _proc(stderr="the server doesn't have a resource type", returncode=1)
        if "deployments,statefulsets,daemonsets" in cmd:
            return _proc(
                json.dumps(
                    {
                        "items": [
                            {
                                "kind": "Deployment",
                                "metadata": {"name": "web", "namespace": "demo"},
                                "spec": {"replicas": 1},
                                "status": {"readyReplicas": 1},
                            }
                        ]
                    }
                )
            )
        if "pods" in cmd or "peerauthentication" in cmd or "gateway" in cmd or "virtualservice" in cmd:
            return _proc(json.dumps({"items": []}))
        return _proc("No validation issues found")

    status = run_preview(
        manifest,
        tools_dir=tools_dir,
        include_observability=True,
        load_images=["demo/web:preview, demo/db:preview", "demo/web:preview"],
        runner=fake_runner,
    )
    assert status.ok is True
    # Locally built images are loaded once each, after the cluster exists and before the manifests are applied.
    loads = [i for i, c in enumerate(cmds) if c[1:3] == ["load", "docker-image"]]
    assert [cmds[i][-1] for i in loads] == ["demo/web:preview", "demo/db:preview"]
    assert all(cmds[i][3:5] == ["--name", "mvc-preview"] for i in loads)
    assert next(i for i, c in enumerate(cmds) if "create" in c and "cluster" in c) < loads[0]
    assert loads[-1] < next(i for i, c in enumerate(cmds) if c[1:2] == ["apply"] and "rendered-app.yaml" in c[-1])
    assert status.ingress is not None
    assert status.ingress.address == "172.18.0.2"
    assert any("delete" in c and "cluster" in c for c in cmds)
    assert any("-k" in c for c in cmds)
    # Gateway API CRDs (for the ambient waypoint) are applied before istioctl installs Istio.
    crd_apply = next(i for i, c in enumerate(cmds) if "--server-side" in c)
    assert crd_apply < next(i for i, c in enumerate(cmds) if "install" in c and c[0].endswith("istioctl"))

    missing_status = run_preview(tmp_path / "does-not-exist.yaml", tools_dir=tools_dir, runner=fake_runner)
    assert missing_status.ok is False
    assert any("does not exist" in e for e in missing_status.errors)


def test_cli_preview_json_markdown_and_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "app.yaml"
    manifest.write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: demo\n", encoding="utf-8")

    ok_status = ClusterStatus(
        ok=True,
        nodes=["172.18.0.2"],
        ingress=IngressEndpoint(
            namespace="mvc",
            service="mvc-ingressgateway",
            service_type="NodePort",
            port=80,
            node_port=30080,
            addresses=["172.18.0.2"],
            address="172.18.0.2",
            reachable_port=30080,
            url="http://172.18.0.2:30080",
        ),
    )
    monkeypatch.setattr("minimal_viable_cloud.cli.run_preview", lambda *_a, **_kw: ok_status)

    md_file = tmp_path / "preview.md"
    seen: dict[str, Any] = {}

    def fake_preview(*_a: Any, **kw: Any) -> ClusterStatus:
        seen.update(kw)
        return ok_status

    monkeypatch.setattr("minimal_viable_cloud.cli.run_preview", fake_preview)
    res = RUNNER.invoke(
        app,
        ["preview", str(manifest), "--json", "--markdown-out", str(md_file), "--load-image", "demo/web:preview"],
    )
    assert res.exit_code == 0, res.output
    assert seen["load_images"] == ["demo/web:preview"]
    assert json.loads(res.output)["ok"] is True
    assert CLOUD_STATUS_MARKER in md_file.read_text(encoding="utf-8")

    def boom(*_a: Any, **_kw: Any) -> ClusterStatus:
        raise RuntimeError("kind failed")

    monkeypatch.setattr("minimal_viable_cloud.cli.run_preview", boom)
    res_err = RUNNER.invoke(app, ["preview", str(manifest), "--format", "markdown"])
    assert res_err.exit_code == 1
    assert "kind failed" in res_err.output
