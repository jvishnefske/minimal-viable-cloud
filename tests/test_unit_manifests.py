"""Offline checks for the infra / test-service manifest split (no cluster needed)."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from harness.config import IAC_DIR, MANIFESTS_DIR
from minimal_viable_cloud.status import parse_duration_seconds

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl required for kustomize"),
]

APP_OVERLAYS = ["fedora-coreos", "fedora-coreos-ha", "nixos", "ubuntu-core"]
INFRA_NAMES = {"tempo", "grafana", "prometheus", "mvc-ingressgateway"}


def _render(path: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["kubectl", "kustomize", str(MANIFESTS_DIR / path)], check=True, capture_output=True, text=True
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _by_kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == kind]


def test_infra_has_istio_logging_metrics_tracing_and_otel() -> None:
    docs = _render("infra")
    (tel,) = _by_kind(docs, "Telemetry")
    assert tel["metadata"]["namespace"] == "istio-system"
    assert tel["spec"]["accessLogging"][0]["providers"][0]["name"] == "envoy"
    assert tel["spec"]["metrics"][0]["providers"][0]["name"] == "prometheus"
    assert tel["spec"]["tracing"][0]["providers"][0]["name"] == "otel-tempo"
    names = {d["metadata"]["name"] for d in _by_kind(docs, "Deployment") + _by_kind(docs, "DaemonSet")}
    assert names == INFRA_NAMES
    assert _by_kind(docs, "Namespace")
    assert _by_kind(docs, "Gateway")
    (pa,) = _by_kind(docs, "PeerAuthentication")
    assert pa["metadata"]["namespace"] == "istio-system"
    assert pa["spec"]["mtls"]["mode"] == "STRICT"


def test_infra_grafana_provisions_prometheus_and_dashboard() -> None:
    docs = _render("infra")
    cms = {d["metadata"]["name"]: d for d in _by_kind(docs, "ConfigMap")}
    ds = yaml.safe_load(cms["grafana-datasources"]["data"]["datasources.yaml"])["datasources"]
    assert {d["uid"] for d in ds} == {"tempo", "prometheus"}
    dash = json.loads(cms["grafana-dashboards"]["data"]["istio-mesh.json"])
    assert dash["uid"] == "mvc-istio-mesh"
    assert all(p["targets"][0]["expr"].count("istio_") for p in dash["panels"])


def test_istio_operator_enables_access_log() -> None:
    op = yaml.safe_load((MANIFESTS_DIR / "istio-operator.yaml").read_text(encoding="utf-8"))
    assert op["spec"]["meshConfig"]["accessLogFile"] == "/dev/stdout"


@pytest.mark.parametrize("overlay", APP_OVERLAYS)
def test_app_overlays_contain_no_infra(overlay: str) -> None:
    docs = _render(f"overlays/{overlay}")
    assert not _by_kind(docs, "Namespace")
    assert not _by_kind(docs, "Telemetry")
    assert not _by_kind(docs, "PeerAuthentication")
    deployed = {d["metadata"]["name"] for d in _by_kind(docs, "Deployment")}
    assert {"time-server", "time-interval-server", "time-interval-client"} <= deployed
    assert not deployed & INFRA_NAMES
    assert not _by_kind(docs, "DaemonSet")


def test_ingress_gateway_runs_one_local_pod_per_node() -> None:
    """externalTrafficPolicy: Local needs a ready gateway on every node, whatever the node count."""
    docs = _render("infra")
    assert not [d for d in _by_kind(docs, "Deployment") if d["metadata"]["name"] == "mvc-ingressgateway"]
    (ds,) = [d for d in _by_kind(docs, "DaemonSet") if d["metadata"]["name"] == "mvc-ingressgateway"]
    pod = ds["spec"]["template"]["spec"]
    assert "nodeSelector" not in pod
    assert "affinity" not in pod
    labels = ds["spec"]["template"]["metadata"]["labels"]
    (svc,) = [s for s in _by_kind(docs, "Service") if s["metadata"]["name"] == "mvc-ingressgateway"]
    assert svc["spec"]["externalTrafficPolicy"] == "Local"
    assert all(labels.get(k) == v for k, v in svc["spec"]["selector"].items())
    assert {p["nodePort"] for p in svc["spec"]["ports"]} == {30080, 30021}


def test_flux_app_depends_on_infra() -> None:
    def kustomizations(name: str) -> dict[str, dict[str, Any]]:
        text = (IAC_DIR / "gitops" / f"flux-{name}.yaml.tftpl").read_text(encoding="utf-8")
        return {d["metadata"]["name"]: d for d in yaml.safe_load_all(text) if d["kind"] == "Kustomization"}

    infra_ks = kustomizations("infra")
    # Flux installs Istio: CRDs, then istiod, then the platform, all from the one mvc-infra source.
    assert list(infra_ks) == ["mvc-istio-crds", "mvc-istiod", "mvc-infra"]
    assert "dependsOn" not in infra_ks["mvc-istio-crds"]["spec"]
    assert infra_ks["mvc-istiod"]["spec"]["dependsOn"] == [{"name": "mvc-istio-crds"}]
    assert infra_ks["mvc-infra"]["spec"]["dependsOn"] == [{"name": "mvc-istiod"}]
    for ks in infra_ks.values():
        assert ks["spec"]["wait"] is True
        assert ks["spec"]["sourceRef"] == {"kind": "OCIRepository", "name": "mvc-infra"}
        # Above Flux's 60s minimum and decoupled from the 30s --requeue-dependency retry so
        # periodic Ready=Unknown windows do not trigger cascading DependencyNotReady dips.
        assert parse_duration_seconds(ks["spec"]["interval"]) >= 60.0
        assert parse_duration_seconds(ks["spec"]["retryInterval"]) >= 30.0
    assert [ks["spec"]["path"] for ks in infra_ks.values()] == ["./istio-crds", "./istiod", "./platform"]
    app = kustomizations("app")["mvc-app"]
    assert app["spec"]["dependsOn"] == [{"name": "mvc-infra"}]
    assert parse_duration_seconds(app["spec"]["interval"]) >= 60.0
    assert parse_duration_seconds(app["spec"]["retryInterval"]) >= 30.0


def _deployment_env(docs: list[dict[str, Any]], name: str) -> dict[str, str]:
    dep = next(d for d in _by_kind(docs, "Deployment") if d["metadata"]["name"] == name)
    container = dep["spec"]["template"]["spec"]["containers"][0]
    return {entry["name"]: str(entry.get("value", "")) for entry in container.get("env", [])}


def test_time_services_use_env_driven_service_addrs_without_url_schemes() -> None:
    docs = _render("base")
    time_server_env = _deployment_env(docs, "time-server")
    interval_server_env = _deployment_env(docs, "time-interval-server")
    interval_client_env = _deployment_env(docs, "time-interval-client")

    assert interval_server_env["TIME_SERVER_ADDR"] == "time-server:8080"
    assert "TIME_SERVER_URL" not in interval_server_env
    assert interval_client_env["TIME_INTERVAL_SERVER_ADDR"] == "time-interval-server:8081"
    assert "TIME_INTERVAL_SERVER_URL" not in interval_client_env

    for env in (time_server_env, interval_server_env, interval_client_env):
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "tempo:4318"
        for value in env.values():
            assert "://" not in value


def test_time_service_ports_declare_http_for_istio() -> None:
    docs = _render("base")
    services = {s["metadata"]["name"]: s for s in _by_kind(docs, "Service")}
    assert {"time-server", "time-interval-server"} <= set(services)
    for name in ("time-server", "time-interval-server"):
        ports = services[name]["spec"]["ports"]
        assert ports
        for port in ports:
            port_name = port["name"]
            assert port_name == "http" or port_name.startswith("http-")
            assert port.get("appProtocol") == "http"


@pytest.mark.parametrize(
    ("overlay", "expected_distro"),
    [
        ("fedora-coreos", "fedora-coreos"),
        ("fedora-coreos-ha", "fedora-coreos"),
        ("nixos", "nixos"),
        ("ubuntu-core", "ubuntu-core"),
    ],
)
def test_app_overlays_patch_os_distro_on_every_time_service(overlay: str, expected_distro: str) -> None:
    docs = _render(f"overlays/{overlay}")
    for name in ("time-server", "time-interval-server", "time-interval-client"):
        env = _deployment_env(docs, name)
        assert env["OS_DISTRO"] == expected_distro
