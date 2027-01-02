"""Offline unit tests for `mvc status` live cluster discovery, mesh/workload inspection, probes, and Markdown."""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from harness.config import REPO_ROOT
from minimal_viable_cloud.cli import app
from minimal_viable_cloud.status import (
    CLOUD_STATUS_MARKER,
    ClusterStatus,
    IngressEndpoint,
    MeshStatus,
    RouteProbeResult,
    VirtualServiceSummary,
    WorkloadStatus,
    collect_cluster_status,
    extract_gateways,
    extract_ingress_endpoint,
    extract_mtls_mode,
    extract_ready_node_ips,
    extract_virtual_services,
    extract_workloads,
    format_cluster_status,
    format_cluster_status_markdown,
    is_flux_transiently_settling,
    load_probe_file,
    parse_duration_seconds,
    parse_namespace_filter,
    parse_probe_spec,
    run_route_probes,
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


def _controllers_json(*, web_ready: int = 1) -> str:
    return json.dumps(
        {
            "items": [
                {
                    "kind": "Deployment",
                    "metadata": {"name": "coredns", "namespace": "kube-system"},
                    "spec": {"replicas": 1, "selector": {"matchLabels": {"k8s-app": "kube-dns"}}},
                    "status": {"readyReplicas": 1},
                },
                {
                    "kind": "Deployment",
                    "metadata": {"name": "web", "namespace": "demo"},
                    "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "web"}}},
                    "status": {"readyReplicas": web_ready},
                },
            ]
        }
    )


def _pods_json(*, failing: bool = False) -> str:
    web_pod: dict[str, Any] = {
        "metadata": {
            "name": "web-abc",
            "namespace": "demo",
            "labels": {"app": "web"},
            "ownerReferences": [{"kind": "ReplicaSet", "name": "web-rs"}],
            "annotations": {"ambient.istio.io/redirection": "enabled"},
        },
        "status": {
            "phase": "Pending" if failing else "Running",
            "initContainerStatuses": [{"name": "istio-init", "ready": True}],
            "containerStatuses": [
                {
                    "name": "web",
                    "ready": not failing,
                    "state": (
                        {"waiting": {"reason": "ImagePullBackOff", "message": "Back-off pulling image"}}
                        if failing
                        else {"running": {}}
                    ),
                }
            ],
        },
    }
    standalone_pod: dict[str, Any] = {
        "metadata": {"name": "debug-pod", "namespace": "demo"},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
            "containerStatuses": [{"name": "debug", "ready": True}, {"name": "istio-proxy", "ready": True}],
        },
    }
    return json.dumps({"items": [web_pod, standalone_pod]})


def _mesh_payloads() -> tuple[str, str, str]:
    pa = json.dumps(
        {
            "items": [
                {
                    "metadata": {"name": "mvc-strict-mtls", "namespace": "istio-system"},
                    "spec": {"mtls": {"mode": "STRICT"}},
                }
            ]
        }
    )
    gw = json.dumps({"items": [{"metadata": {"name": "mvc-gateway", "namespace": "mvc"}}]})
    vs = json.dumps(
        {
            "items": [
                {
                    "metadata": {"name": "web", "namespace": "demo"},
                    "spec": {"hosts": ["web.demo.local"], "gateways": ["mvc/mvc-gateway"]},
                }
            ]
        }
    )
    return pa, gw, vs


def test_collect_cluster_status_nodeport_happy_path(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    pa_json, gw_json, vs_json = _mesh_payloads()

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[0] == "/fake/istioctl":
            return _proc("No validation issues found")
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd:
            return _proc(_nodeport_svc_json())
        if "ocirepository,kustomization" in cmd:
            return _proc(_flux_json(all_ready=True))
        if "deployments,statefulsets,daemonsets" in cmd:
            return _proc(_controllers_json(web_ready=1))
        if "pods" in cmd:
            return _proc(_pods_json(failing=False))
        if "peerauthentication" in cmd:
            return _proc(pa_json)
        if "gateway" in cmd:
            return _proc(gw_json)
        if "virtualservice" in cmd:
            return _proc(vs_json)
        raise AssertionError(f"unexpected cmd: {cmd}")

    kubeconfig = tmp_path / "kubeconfig"
    status = collect_cluster_status(
        kubeconfig=kubeconfig,
        analyze=True,
        runner=fake_runner,
        istioctl_bin="/fake/istioctl",
    )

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
    assert len(status.workloads) == 2
    assert status.workloads[0].name == "web"
    assert status.workloads[0].istio_mesh == "ambient"
    assert status.mesh.mtls_mode == "STRICT"
    assert status.mesh.gateways == ["mvc/mvc-gateway"]
    assert len(status.mesh.virtual_services) == 1
    assert status.mesh.analyze_ok is True
    assert all("--kubeconfig" in c and str(kubeconfig) in c for c in calls)


def test_collect_cluster_status_missing_flux_crd_is_graceful() -> None:
    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd:
            return _proc(_nodeport_svc_json())
        if "ocirepository,kustomization" in cmd:
            return _proc(stderr='error: the server doesn\'t have a resource type "ocirepository"', returncode=1)
        return _proc(json.dumps({"items": []}))

    status = collect_cluster_status(runner=fake_runner)
    assert status.ok is True
    assert status.flux == []
    assert status.errors == []


def test_collect_cluster_status_surfaces_failing_workload_and_analyze_failure() -> None:
    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "/fake/istioctl":
            return _proc(stderr="Error [IST0101] Referenced gateway not found", returncode=1)
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd:
            return _proc(_nodeport_svc_json())
        if "ocirepository,kustomization" in cmd:
            return _proc(_flux_json(all_ready=True))
        if "deployments,statefulsets,daemonsets" in cmd:
            return _proc(_controllers_json(web_ready=0))
        if "pods" in cmd:
            return _proc(_pods_json(failing=True))
        return _proc(json.dumps({"items": []}))

    status = collect_cluster_status(
        workload_namespaces=["demo"],
        analyze=True,
        runner=fake_runner,
        istioctl_bin="/fake/istioctl",
    )
    assert status.ok is False
    web = next(w for w in status.workloads if w.name == "web")
    assert web.ready is False
    assert "ImagePullBackOff" in web.message
    assert status.mesh.analyze_ok is False
    assert "IST0101" in status.mesh.analyze_detail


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
        if "ocirepository,kustomization" in cmd:
            return _proc(_flux_json(all_ready=False))
        return _proc(json.dumps({"items": []}))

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
        if "ocirepository,kustomization" in cmd:
            return _proc(_flux_json(all_ready=True))
        return _proc(json.dumps({"items": []}))

    status = collect_cluster_status(runner=no_svc_runner)
    assert status.ok is False
    assert any("No ingress Service found" in e for e in status.errors)


def test_collect_cluster_status_falls_back_to_service_selector() -> None:
    def selector_only_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd and "-l" in cmd:
            return _proc(json.dumps({"items": []}))
        if "svc" in cmd:
            return _proc(
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {"name": "mvc-ingressgateway", "namespace": "mvc"},
                                "spec": {
                                    "type": "NodePort",
                                    "selector": {"istio": "ingressgateway"},
                                    "ports": [{"name": "http2", "port": 80, "nodePort": 30080}],
                                },
                            }
                        ]
                    }
                )
            )
        if "ocirepository,kustomization" in cmd:
            return _proc(_flux_json(all_ready=True))
        return _proc(json.dumps({"items": []}))

    status = collect_cluster_status(runner=selector_only_runner)
    assert status.ok is True
    assert status.ingress is not None
    assert status.ingress.service == "mvc-ingressgateway"
    assert status.ingress.reachable_port == 30080


def test_route_probes_over_local_http_server(tmp_path: Path) -> None:
    seen_hosts: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_hosts.append(self.headers.get("Host", ""))
            code = 200 if self.path == "/health" else 503
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tsv = tmp_path / "sites.tsv"
        tsv.write_text("# comment\napp\thttps://app.example.local/health\nbroken\tbad.example.local/fail\n", "utf-8")
        targets = load_probe_file(tsv)
        assert targets == [("app", "app.example.local", "/health"), ("broken", "bad.example.local", "/fail")]

        ingress = IngressEndpoint(
            namespace="mvc",
            service="mvc-ingressgateway",
            service_type="NodePort",
            port=80,
            node_port=port,
            addresses=["127.0.0.1"],
            address="127.0.0.1",
            reachable_port=port,
        )
        results = run_route_probes(ingress, targets)
        assert results[0].ok is True
        assert results[0].status_code == 200
        assert results[1].ok is False
        assert results[1].status_code == 503
        assert seen_hosts == ["app.example.local", "bad.example.local"]

        no_ing = run_route_probes(None, targets[:1])
        assert no_ing[0].ok is False
        assert "no reachable ingress" in no_ing[0].detail
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(("number_ready", "ready"), [(3, True), (1, False)])
def test_extract_workloads_counts_daemonset_pods_per_node(number_ready: int, ready: bool) -> None:
    gateway = {
        "kind": "DaemonSet",
        "metadata": {"name": "mvc-ingressgateway", "namespace": "mvc"},
        "spec": {"selector": {"matchLabels": {"app": "mvc-ingressgateway"}}},
        "status": {"desiredNumberScheduled": 3, "numberReady": number_ready},
    }
    pod = {
        "metadata": {
            "name": "mvc-ingressgateway-x1",
            "namespace": "mvc",
            "labels": {"app": "mvc-ingressgateway"},
            "ownerReferences": [{"kind": "DaemonSet", "name": "mvc-ingressgateway"}],
        },
        "status": {"phase": "Running"},
    }
    (w,) = extract_workloads({"items": [gateway]}, {"items": [pod]}, namespaces=["mvc"])
    assert (w.kind, w.ready_replicas, w.desired_replicas, w.ready) == ("DaemonSet", number_ready, 3, ready)
    assert ready or w.message


def test_parse_helpers_and_markdown_rendering() -> None:
    assert parse_namespace_filter(["a, b", "b", "c"]) == ["a", "b", "c"]
    assert parse_probe_spec("wiki.makeict.org/health?x=1") == ("wiki.makeict.org", "wiki.makeict.org", "/health?x=1")
    with pytest.raises(ValueError):
        parse_probe_spec("   ")

    assert (
        extract_mtls_mode({"items": [{"metadata": {"name": "other"}, "spec": {"mtls": {"mode": "PERMISSIVE"}}}]})
        == "PERMISSIVE"
    )
    assert extract_mtls_mode(None) is None
    assert extract_gateways(None) == []
    assert extract_virtual_services(None) == []
    assert extract_workloads(None, None) == []

    status = ClusterStatus(
        ok=True,
        nodes=["10.20.0.11"],
        ingress=extract_ingress_endpoint(json.loads(_nodeport_svc_json()), ready_node_ips=["10.20.0.11"]),
        workloads=[
            WorkloadStatus(
                namespace="demo",
                name="web",
                kind="Deployment",
                ready_replicas=1,
                desired_replicas=1,
                ready=True,
                istio_mesh="ambient",
            )
        ],
        mesh=MeshStatus(
            mtls_mode="STRICT",
            gateways=["mvc/mvc-gateway"],
            virtual_services=[
                VirtualServiceSummary(
                    namespace="demo",
                    name="web",
                    hosts=["web.demo.local"],
                    gateways=["mvc/mvc-gateway"],
                )
            ],
            analyze_ok=True,
            analyze_detail="No validation issues found",
        ),
        probes=[
            RouteProbeResult(
                name="web", host="web.demo.local", path="/", status_code=200, ok=True, detail="HTTP 200 OK"
            )
        ],
    )
    md = format_cluster_status_markdown(status, title="Custom Title")
    assert md.startswith(CLOUD_STATUS_MARKER)
    assert "## Custom Title" in md
    assert "✅ READY" in md
    assert "`STRICT`" in md
    assert "### Workloads" in md
    assert "### Istio Routes" in md
    assert "### HTTP Probes" in md
    text = format_cluster_status(status)
    assert "Mesh:" in text
    assert "Workloads:" in text
    assert "Probes:" in text


def test_cli_status_json_text_and_markdown_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ok_status = ClusterStatus(
        ok=True,
        nodes=["10.20.0.11"],
        ingress=extract_ingress_endpoint(json.loads(_nodeport_svc_json()), ready_node_ips=["10.20.0.11"]),
        flux=[],
        errors=[],
    )
    monkeypatch.setattr("minimal_viable_cloud.cli.collect_cluster_status", lambda **_kw: ok_status)

    md_out = tmp_path / "status.md"
    res_json = RUNNER.invoke(app, ["status", "--json", "--markdown-out", str(md_out)])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["ok"] is True
    assert data["ingress"]["address"] == "10.20.0.11"
    assert data["ingress"]["reachable_port"] == 30080
    assert CLOUD_STATUS_MARKER in md_out.read_text(encoding="utf-8")

    res_md = RUNNER.invoke(app, ["status", "--format", "markdown", "--title", "PR Preview"])
    assert res_md.exit_code == 0
    assert "## PR Preview" in res_md.output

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
    assert {
        "command",
        "manifests-path",
        "version",
        "kubeconfig",
        "namespace",
        "flux-namespace",
        "workload-namespace",
        "probe-hosts",
        "probe-file",
        "include-observability",
        "wait-timeout",
        "keep-cluster",
        "load-images",
        "cluster-name",
        "comment-title",
        "write-summary",
        "comment-on-pr",
        "github-token",
        "fail-on-error",
    } <= set(data["inputs"])
    assert {"ok", "json", "ingress-address", "ingress-port", "ingress-url", "markdown-file"} <= set(data["outputs"])

    run_steps = [step for step in data["runs"]["steps"] if step.get("id") == "run"]
    assert len(run_steps) == 1
    for step in data["runs"]["steps"]:
        assert "${{ inputs." not in step.get("run", "")
    assert "--no-build" in run_steps[0]["run"]
    assert '--wait-timeout "$MVC_WAIT_TIMEOUT"' in run_steps[0]["run"]


def _ks_item(
    name: str,
    *,
    ready_status: str = "True",
    reason: str = "ReconciliationSucceeded",
    message: str = "Applied revision",
    depends_on: list[str] | None = None,
    stalled: bool = False,
) -> dict[str, Any]:
    conditions: list[dict[str, Any]] = [{"type": "Ready", "status": ready_status, "reason": reason, "message": message}]
    if stalled:
        conditions.append({"type": "Stalled", "status": "True", "reason": "InvalidCELExpression"})
    spec: dict[str, Any] = {}
    if depends_on is not None:
        spec["dependsOn"] = [{"name": dep} for dep in depends_on]
    return {
        "kind": "Kustomization",
        "metadata": {"name": name, "namespace": "flux-system"},
        "spec": spec,
        "status": {"conditions": conditions},
    }


def test_parse_duration_seconds_valid_and_invalid() -> None:
    assert parse_duration_seconds("0s") == pytest.approx(0.0)
    assert parse_duration_seconds("90s") == pytest.approx(90.0)
    assert parse_duration_seconds("3m") == pytest.approx(180.0)
    assert parse_duration_seconds("1h") == pytest.approx(3600.0)
    for bad in ("", "10", "-5s", "1.5m", "abc"):
        with pytest.raises(ValueError, match="Invalid duration"):
            parse_duration_seconds(bad)


def test_is_flux_transiently_settling_distinguishes_transient_from_real_failures() -> None:
    # All ready -> no wait needed.
    assert is_flux_transiently_settling({"items": [_ks_item("mvc-istiod")]}) is False

    # Reconciling Kustomization -> transient.
    assert (
        is_flux_transiently_settling(
            {"items": [_ks_item("mvc-istio-crds", ready_status="Unknown", reason="Progressing")]}
        )
        is True
    )

    # Chained DependencyNotReady waiting on an already-Ready upstream (run 53221742556 scenario).
    chained = {
        "items": [
            _ks_item("mvc-istiod", ready_status="True"),
            _ks_item("mvc-infra", ready_status="False", reason="DependencyNotReady", depends_on=["mvc-istiod"]),
            _ks_item("mvc-app", ready_status="False", reason="DependencyNotReady", depends_on=["mvc-infra"]),
        ]
    }
    assert is_flux_transiently_settling(chained) is True

    # Parent reconciling + child DependencyNotReady -> transient.
    parent_progressing = {
        "items": [
            _ks_item("mvc-istiod", ready_status="Unknown", reason="Progressing"),
            _ks_item("mvc-infra", ready_status="False", reason="DependencyNotReady", depends_on=["mvc-istiod"]),
        ]
    }
    assert is_flux_transiently_settling(parent_progressing) is True

    # Parent genuinely failed -> NOT transient (never mask or wait on a real failure).
    parent_failed = {
        "items": [
            _ks_item("mvc-istiod", ready_status="False", reason="HealthCheckFailed"),
            _ks_item("mvc-infra", ready_status="False", reason="DependencyNotReady", depends_on=["mvc-istiod"]),
        ]
    }
    assert is_flux_transiently_settling(parent_failed) is False

    # Stalled, missing dependency, empty dependsOn, cycle, or non-ready OCIRepository -> NOT transient.
    assert (
        is_flux_transiently_settling(
            {"items": [_ks_item("a", ready_status="Unknown", reason="Progressing", stalled=True)]}
        )
        is False
    )
    assert (
        is_flux_transiently_settling(
            {"items": [_ks_item("a", ready_status="False", reason="DependencyNotReady", depends_on=["missing"])]}
        )
        is False
    )
    assert (
        is_flux_transiently_settling(
            {"items": [_ks_item("a", ready_status="False", reason="DependencyNotReady", depends_on=[])]}
        )
        is False
    )
    cyclic = {
        "items": [
            _ks_item("a", ready_status="False", reason="DependencyNotReady", depends_on=["b"]),
            _ks_item("b", ready_status="False", reason="DependencyNotReady", depends_on=["a"]),
        ]
    }
    assert is_flux_transiently_settling(cyclic) is False

    bad_oci = {
        "items": [
            {
                "kind": "OCIRepository",
                "metadata": {"name": "example-db", "namespace": "flux-system"},
                "status": {"conditions": [{"type": "Ready", "status": "False", "reason": "VerificationError"}]},
            }
        ]
    }
    assert is_flux_transiently_settling(bad_oci) is False
    assert is_flux_transiently_settling({"items": [{"kind": "Kustomization", "metadata": {"name": "bad"}}]}) is False


def test_collect_cluster_status_waits_for_transient_flux_and_fails_fast_on_real_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transient_payload = json.dumps(
        {
            "items": [
                _ks_item("mvc-istiod", ready_status="True"),
                _ks_item("mvc-infra", ready_status="False", reason="DependencyNotReady", depends_on=["mvc-istiod"]),
            ]
        }
    )
    settled_payload = json.dumps(
        {
            "items": [
                _ks_item("mvc-istiod", ready_status="True"),
                _ks_item("mvc-infra", ready_status="True"),
            ]
        }
    )
    real_fail_payload = json.dumps(
        {
            "items": [
                _ks_item("mvc-istiod", ready_status="True"),
                _ks_item("mvc-infra", ready_status="False", reason="ReconciliationFailed", message="apply failed"),
            ]
        }
    )

    def _run_scenario(flux_responses: list[str], *, timeout_s: float) -> tuple[ClusterStatus, list[float]]:
        flux_iter = iter(flux_responses)
        now = [0.0]
        sleeps: list[float] = []

        def fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            now[0] += dt

        monkeypatch.setattr("minimal_viable_cloud.status.time.monotonic", lambda: now[0])
        monkeypatch.setattr("minimal_viable_cloud.status.time.sleep", fake_sleep)

        def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "nodes" in cmd:
                return _proc(_nodes_json())
            if "svc" in cmd:
                return _proc(_nodeport_svc_json())
            if "ocirepository,kustomization" in cmd:
                return _proc(next(flux_iter))
            return _proc(json.dumps({"items": []}))

        result = collect_cluster_status(
            flux_wait_timeout=timeout_s,
            flux_poll_interval=2.0,
            runner=fake_runner,
        )
        return result, sleeps

    # 1. Transient DependencyNotReady recovers on poll #2 -> ok=True.
    ok_status, sleeps = _run_scenario([transient_payload, settled_payload], timeout_s=30.0)
    assert ok_status.ok is True
    assert sleeps == [2.0]

    # 2. Transitions from DependencyNotReady to a real failure -> stops immediately, ok=False.
    err_status, sleeps = _run_scenario([transient_payload, real_fail_payload], timeout_s=30.0)
    assert err_status.ok is False
    assert sleeps == [2.0]
    assert any(item.message == "apply failed" for item in err_status.flux)

    # 3. Stuck in DependencyNotReady past timeout -> returns ok=False (never masks stuck state).
    timeout_status, sleeps = _run_scenario([transient_payload, transient_payload, transient_payload], timeout_s=3.0)
    assert timeout_status.ok is False
    assert sleeps == [2.0, 1.0]

    # 4. Real failure on first poll -> 0 sleeps, fails immediately.
    immediate_status, sleeps = _run_scenario([real_fail_payload], timeout_s=60.0)
    assert immediate_status.ok is False
    assert sleeps == []

    # 5. Snapshot mode (timeout=0s) does not wait even for transient state.
    snap_status, sleeps = _run_scenario([transient_payload], timeout_s=0.0)
    assert snap_status.ok is False
    assert sleeps == []

    # 6. Real kubectl error querying Flux surfaces in errors immediately without sleeping.
    def _flux_error_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "nodes" in cmd:
            return _proc(_nodes_json())
        if "svc" in cmd:
            return _proc(_nodeport_svc_json())
        if "ocirepository,kustomization" in cmd:
            return _proc(stderr="forbidden: cannot list kustomizations", returncode=1)
        return _proc(json.dumps({"items": []}))

    err_sleeps: list[float] = []
    monkeypatch.setattr("minimal_viable_cloud.status.time.sleep", err_sleeps.append)
    flux_err_status = collect_cluster_status(
        flux_wait_timeout=30.0,
        runner=_flux_error_runner,
    )
    assert flux_err_status.ok is False
    assert any("forbidden" in e for e in flux_err_status.errors)
    assert err_sleeps == []


def test_cli_status_passes_wait_timeout_and_rejects_invalid_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    ok_status = ClusterStatus(
        ok=True,
        nodes=["10.20.0.11"],
        ingress=extract_ingress_endpoint(json.loads(_nodeport_svc_json()), ready_node_ips=["10.20.0.11"]),
    )

    def fake_collect(**kwargs: Any) -> ClusterStatus:
        captured.update(kwargs)
        return ok_status

    monkeypatch.setattr("minimal_viable_cloud.cli.collect_cluster_status", fake_collect)
    res = RUNNER.invoke(app, ["status", "--json", "--wait-timeout", "90s"])
    assert res.exit_code == 0, res.output
    assert captured["flux_wait_timeout"] == pytest.approx(90.0)

    bad = RUNNER.invoke(app, ["status", "--wait-timeout", "not-a-duration"])
    assert bad.exit_code == 2
    assert "Invalid duration" in bad.output
