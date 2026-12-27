"""Offline unit tests for `mvc status` live cluster discovery."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from harness.config import REPO_ROOT
from minimal_viable_cloud.cli import app
from minimal_viable_cloud.status import (
    ClusterStatus,
    collect_cluster_status,
    extract_ingress_endpoint,
    extract_ready_node_ips,
    format_cluster_status,
)

pytestmark = pytest.mark.unit

RUNNER = CliRunner()


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["kubectl"], returncode=returncode, stdout=stdout, stderr=stderr)


def _nodes_json() -> str:
    return json.dumps(
        {
            "items": [
                {
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "addresses": [{"type": "InternalIP", "address": "10.20.0.11"}],
                    }
                },
                {
                    "status": {
                        "conditions": [{"type": "Ready", "status": "False"}],
                        "addresses": [{"type": "InternalIP", "address": "10.20.0.12"}],
                    }
                },
                {
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "addresses": [{"type": "ExternalIP", "address": "192.0.2.13"}],
                    }
                },
            ]
        }
    )


def _nodeport_svc_json() -> str:
    return json.dumps(
        {
            "items": [
                {
                    "metadata": {"name": "istio-ingressgateway", "namespace": "istio-system"},
                    "spec": {
                        "type": "NodePort",
                        "ports": [{"name": "http2", "port": 80, "nodePort": 31080}],
                    },
                },
                {
                    "metadata": {"name": "mvc-ingressgateway", "namespace": "mvc"},
                    "spec": {
                        "type": "NodePort",
                        "ports": [
                            {"name": "status-port", "port": 15021, "nodePort": 30021},
                            {"name": "http2", "port": 80, "nodePort": 30080},
                        ],
                    },
                },
            ]
        }
    )


def _flux_json(*, all_ready: bool = True) -> str:
    return json.dumps(
        {
            "items": [
                {
                    "kind": "OCIRepository",
                    "metadata": {"name": "mvc-infra", "namespace": "flux-system"},
                    "status": {"conditions": [{"type": "Ready", "status": "True", "message": "stored artifact"}]},
                },
                {
                    "kind": "Kustomization",
                    "metadata": {"name": "makeict-mesh", "namespace": "flux-system"},
                    "status": {
                        "conditions": [
                            {
                                "type": "Ready",
                                "status": "True" if all_ready else "False",
                                "message": "Applied revision" if all_ready else "waiting for mvc-infra",
                            }
                        ]
                    },
                },
            ]
        }
    )


def test_collect_cluster_status_nodeport_happy_path(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd:
            return _proc(_nodeport_svc_json())
        if "ocirepository,kustomization" in cmd:
            return _proc(_flux_json(all_ready=True))
        raise AssertionError(f"unexpected cmd: {cmd}")

    kubeconfig = tmp_path / "kubeconfig"
    status = collect_cluster_status(kubeconfig=kubeconfig, runner=fake_runner)

    assert status.ok is True
    assert status.nodes == ["10.20.0.11", "192.0.2.13"]
    assert status.ingress is not None
    assert status.ingress.namespace == "mvc"
    assert status.ingress.service == "mvc-ingressgateway"
    assert status.ingress.address == "10.20.0.11"
    assert status.ingress.reachable_port == 30080
    assert status.ingress.url == "http://10.20.0.11:30080"
    assert len(status.flux) == 2
    assert all(f.ready for f in status.flux)
    assert all("--kubeconfig" in c and str(kubeconfig) in c for c in calls)


def test_extract_ingress_loadbalancer_and_clusterip_and_istio_system_fallback() -> None:
    lb_payload = {
        "items": [
            {
                "metadata": {"name": "istio-ingressgateway", "namespace": "istio-system"},
                "spec": {"type": "LoadBalancer", "ports": [{"name": "http2", "port": 80}]},
                "status": {"loadBalancer": {"ingress": [{"ip": "203.0.113.5"}]}},
            }
        ]
    }
    lb = extract_ingress_endpoint(lb_payload, ready_node_ips=["10.20.0.11"])
    assert lb is not None
    assert lb.namespace == "istio-system"
    assert lb.address == "203.0.113.5"
    assert lb.reachable_port == 80
    assert lb.url == "http://203.0.113.5"

    cip_payload = {
        "items": [
            {
                "metadata": {"name": "custom-gw", "namespace": "other"},
                "spec": {
                    "type": "ClusterIP",
                    "clusterIP": "10.43.0.99",
                    "ports": [{"name": "http-web", "port": 8080}],
                },
            }
        ]
    }
    cip = extract_ingress_endpoint(cip_payload, ready_node_ips=[])
    assert cip is not None
    assert cip.address == "10.43.0.99"
    assert cip.reachable_port == 8080
    assert cip.url == "http://10.43.0.99:8080"

    assert extract_ingress_endpoint({"items": []}, ready_node_ips=[]) is None
    assert extract_ready_node_ips({"items": ["not-a-dict"]}) == []


def test_collect_cluster_status_reports_not_ready_and_kubectl_errors() -> None:
    def failing_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "nodes" in cmd:
            return _proc(stderr="connection refused", returncode=1)
        if "svc" in cmd:
            return _proc(stdout="{not-json")
        return _proc(_flux_json(all_ready=False))

    status = collect_cluster_status(runner=failing_runner)
    assert status.ok is False
    assert status.ingress is None
    assert len(status.errors) == 2
    assert any("connection refused" in e for e in status.errors)
    assert any("invalid JSON" in e for e in status.errors)
    assert any(not item.ready for item in status.flux)


def test_collect_cluster_status_missing_ingress_service() -> None:
    def no_svc_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd:
            return _proc(json.dumps({"items": []}))
        return _proc(_flux_json(all_ready=True))

    status = collect_cluster_status(runner=no_svc_runner)
    assert status.ok is False
    assert any("No ingress Service found" in e for e in status.errors)


def test_cli_status_json_and_text_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    ok_status = ClusterStatus(
        ok=True,
        nodes=["10.20.0.11"],
        ingress=extract_ingress_endpoint(json.loads(_nodeport_svc_json()), ready_node_ips=["10.20.0.11"]),
        flux=[],
        errors=[],
    )
    monkeypatch.setattr("minimal_viable_cloud.cli.collect_cluster_status", lambda **_kw: ok_status)

    res_json = RUNNER.invoke(app, ["status", "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["ok"] is True
    assert data["ingress"]["address"] == "10.20.0.11"
    assert data["ingress"]["reachable_port"] == 30080

    res_text = RUNNER.invoke(app, ["status"])
    assert res_text.exit_code == 0
    assert "http://10.20.0.11:30080" in res_text.output
    assert "Summary:       OK" in res_text.output

    bad_status = ClusterStatus(ok=False, errors=["cluster unreachable"])
    monkeypatch.setattr("minimal_viable_cloud.cli.collect_cluster_status", lambda **_kw: bad_status)
    res_fail = RUNNER.invoke(app, ["status", "--json"])
    assert res_fail.exit_code == 1
    assert "cluster unreachable" in format_cluster_status(bad_status)


def test_github_action_manifest_contract_and_no_script_injection() -> None:
    action_path = REPO_ROOT / "action.yml"
    assert action_path.is_file()
    data = yaml.safe_load(action_path.read_text(encoding="utf-8"))

    assert data["runs"]["using"] == "composite"
    assert {"command", "version", "kubeconfig", "namespace", "flux-namespace", "fail-on-error"} <= set(data["inputs"])
    assert {"ok", "json", "ingress-address", "ingress-port", "ingress-url"} <= set(data["outputs"])

    run_steps = [step for step in data["runs"]["steps"] if step.get("id") == "run"]
    assert len(run_steps) == 1
    for step in data["runs"]["steps"]:
        assert "${{ inputs." not in step.get("run", "")
    assert "--no-build" in run_steps[0]["run"]
