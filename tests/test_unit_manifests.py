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


def test_flux_app_depends_on_infra() -> None:
    def kustomization(name: str) -> dict[str, Any]:
        text = (IAC_DIR / "gitops" / f"flux-{name}.yaml.tftpl").read_text(encoding="utf-8")
        return next(d for d in yaml.safe_load_all(text) if d["kind"] == "Kustomization")

    infra, app = kustomization("infra"), kustomization("app")
    assert infra["metadata"]["name"] == "mvc-infra"
    assert "dependsOn" not in infra["spec"]
    assert app["metadata"]["name"] == "mvc-app"
    assert app["spec"]["dependsOn"] == [{"name": "mvc-infra"}]
