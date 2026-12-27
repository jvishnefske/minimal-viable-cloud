"""Offline unit tests for `mvc validate`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from minimal_viable_cloud.cli import app
from minimal_viable_cloud.status import CLOUD_STATUS_MARKER
from minimal_viable_cloud.validate import (
    check_gitless,
    check_istio_ports,
    check_namespace_injection,
    check_pinned_images,
    format_validation_report,
    format_validation_report_markdown,
    validate_manifests,
)

pytestmark = pytest.mark.unit

RUNNER = CliRunner()

VALID_YAML = """\
apiVersion: v1
kind: Namespace
metadata:
  name: demo
  labels:
    istio-injection: enabled
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: demo
spec:
  template:
    spec:
      containers:
        - name: web
          image: docker.io/nginxinc/nginx-unprivileged:1.27.3-alpine
---
apiVersion: v1
kind: Service
metadata:
  name: web
  namespace: demo
spec:
  ports:
    - name: http-web
      appProtocol: http
      port: 8080
"""


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_validate_manifests_happy_path_with_mock_istioctl(tmp_path: Path) -> None:
    manifest = tmp_path / "app.yaml"
    manifest.write_text(VALID_YAML, encoding="utf-8")

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "kubectl":
            return _proc("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: mvc\n")
        if cmd[0] == "/fake/istioctl":
            return _proc("No validation issues found")
        raise AssertionError(f"unexpected cmd: {cmd}")

    report = validate_manifests(manifest, runner=fake_runner, istioctl_bin="/fake/istioctl")
    assert report.ok is True
    assert report.document_count == 3
    by_name = {c.name: c for c in report.checks}
    assert by_name["render"].status == "OK"
    assert by_name["gitless"].status == "OK"
    assert by_name["pinned-images"].status == "OK"
    assert by_name["istio-ports"].status == "OK"
    assert by_name["istio-injection"].status == "OK"
    assert by_name["istioctl-analyze"].status == "OK"
    assert "Summary: PASS" in format_validation_report(report)


def test_validate_manifests_catches_contract_violations(tmp_path: Path) -> None:
    bad_docs = [
        {"kind": "GitRepository", "metadata": {"name": "legacy-git"}},
        {"kind": "Namespace", "metadata": {"name": "unlabeled"}},
        {"kind": "Namespace", "metadata": {"name": "kube-system"}},
        {
            "kind": "Deployment",
            "metadata": {"name": "bad-app"},
            "spec": {"template": {"spec": {"containers": [{"name": "c", "image": "nginx:latest"}]}}},
        },
        {
            "kind": "Service",
            "metadata": {"name": "bad-svc"},
            "spec": {"ports": [{"name": "web", "port": 80}]},
        },
    ]
    assert check_gitless(bad_docs).status == "FAIL"
    assert check_pinned_images(bad_docs).status == "FAIL"
    assert check_istio_ports(bad_docs).status == "FAIL"
    assert check_namespace_injection(bad_docs).status == "FAIL"

    missing = tmp_path / "does-not-exist"
    report = validate_manifests(missing, istioctl_bin="")
    assert report.ok is False
    assert "does not exist" in report.errors[0]


def test_validate_skips_or_fails_when_istioctl_missing(tmp_path: Path) -> None:
    manifest = tmp_path / "app.yaml"
    manifest.write_text(VALID_YAML, encoding="utf-8")

    skip_report = validate_manifests(manifest, istioctl_bin="")
    assert skip_report.ok is True
    assert {c.name: c.status for c in skip_report.checks}["istioctl-analyze"] == "SKIP"

    fail_report = validate_manifests(manifest, require_istioctl=True, istioctl_bin="")
    assert fail_report.ok is False
    assert {c.name: c.status for c in fail_report.checks}["istioctl-analyze"] == "FAIL"


def test_cli_validate_json_and_text(tmp_path: Path) -> None:
    manifest = tmp_path / "app.yaml"
    manifest.write_text(VALID_YAML, encoding="utf-8")

    res_json = RUNNER.invoke(app, ["validate", str(manifest), "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["ok"] is True
    assert data["document_count"] == 3

    res_text = RUNNER.invoke(app, ["validate", str(manifest)])
    assert res_text.exit_code == 0
    assert "Summary: PASS" in res_text.output

    md_out = tmp_path / "val.md"
    res_md = RUNNER.invoke(app, ["validate", str(manifest), "--format", "markdown", "--markdown-out", str(md_out)])
    assert res_md.exit_code == 0
    assert res_md.output.startswith(CLOUD_STATUS_MARKER)
    assert "✅ PASS" in res_md.output
    assert md_out.read_text(encoding="utf-8") == res_md.output

    res_missing = RUNNER.invoke(app, ["validate", str(tmp_path / "nope"), "--json"])
    assert res_missing.exit_code == 1
    bad_report = validate_manifests(tmp_path / "nope", istioctl_bin="")
    bad_md = format_validation_report_markdown(bad_report, title="Check Failed")
    assert "❌ FAIL" in bad_md
    assert "### Errors" in bad_md
