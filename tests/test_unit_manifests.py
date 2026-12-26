"""Offline checks for the infra / test-service manifest split (no cluster needed)."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from harness.config import IAC_DIR, MANIFESTS_DIR

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl required for kustomize"),
]

APP_OVERLAYS = ["fedora-coreos", "fedora-coreos-ha", "nixos", "ubuntu-core"]
INFRA_NAMES = {"tempo", "grafana", "prometheus"}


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
    assert tel["spec"]["accessLogging"][0]["providers"][0]["name"] == "envoy"
    assert tel["spec"]["metrics"][0]["providers"][0]["name"] == "prometheus"
    assert tel["spec"]["tracing"][0]["providers"][0]["name"] == "otel-tempo"
    names = {d["metadata"]["name"] for d in _by_kind(docs, "Deployment")}
    assert names == INFRA_NAMES
    assert _by_kind(docs, "Namespace")
    assert _by_kind(docs, "PeerAuthentication")[0]["spec"]["mtls"]["mode"] == "STRICT"


def test_infra_grafana_provisions_prometheus_and_dashboard() -> None:
    docs = _render("infra")
    cms = {d["metadata"]["name"]: d for d in _by_kind(docs, "ConfigMap")}
    ds = yaml.safe_load(cms["grafana-datasources"]["data"]["datasources.yaml"])["datasources"]
    assert {d["uid"] for d in ds} == {"tempo", "prometheus"}
    dash = json.loads(cms["grafana-dashboards"]["data"]["istio-mesh.json"])
    assert dash["uid"] == "mvc-istio-mesh"

    by_title = {p["title"]: p for p in dash["panels"]}
    assert by_title["mvc version"]["type"] == "stat"
    assert by_title["mvc version"]["targets"][0]["expr"] == "mvc_build_info"
    assert by_title["Capabilities"]["type"] == "row"
    assert "mutual_tls" in by_title["mTLS STRICT"]["targets"][0]["expr"]
    assert "istio-proxies" in by_title["Sidecar-injected pods"]["targets"][0]["expr"]
    assert (
        by_title["Request rate"]["targets"][0]["expr"]
        == 'sum(rate(istio_requests_total{reporter="destination",destination_workload=~"time-.*"}[1m]))'
    )
    assert "histogram_quantile(0.99" in by_title["p99 latency"]["targets"][0]["expr"]
    assert "tempo_" in by_title["Traces (Tempo)"]["targets"][0]["expr"]
    assert any("tempo" in link["url"] for link in by_title["Traces (Tempo)"].get("links", []))
    assert "flux-controllers" in by_title["Flux Ready"]["targets"][0]["expr"]

    timeseries_panels = [p for p in dash["panels"] if p["type"] == "timeseries"]
    assert len(timeseries_panels) == 4
    assert all("istio_" in p["targets"][0]["expr"] for p in timeseries_panels)


def test_prometheus_build_info_matches_package_version() -> None:
    import tomllib

    from harness.config import REPO_ROOT
    from minimal_viable_cloud import __version__

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == __version__

    docs = _render("infra")
    cms = {d["metadata"]["name"]: d for d in _by_kind(docs, "ConfigMap")}
    rules = yaml.safe_load(cms["prometheus-config"]["data"]["rules.yml"])
    build_rules = [r for g in rules["groups"] for r in g["rules"] if r.get("record") == "mvc_build_info"]
    assert len(build_rules) == 1
    assert build_rules[0]["labels"]["version"] == __version__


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


def test_flux_app_depends_on_infra() -> None:
    def kustomization(name: str) -> dict[str, Any]:
        text = (IAC_DIR / "gitops" / f"flux-{name}.yaml.tftpl").read_text(encoding="utf-8")
        return next(d for d in yaml.safe_load_all(text) if d["kind"] == "Kustomization")

    infra, app = kustomization("infra"), kustomization("app")
    assert infra["metadata"]["name"] == "mvc-infra"
    assert "dependsOn" not in infra["spec"]
    assert app["metadata"]["name"] == "mvc-app"
    assert app["spec"]["dependsOn"] == [{"name": "mvc-infra"}]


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
