"""Offline checks for the optional Traefik edge (TLS-ALPN-01 / HTTP-01 ACME in front of Istio)."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from harness.config import MANIFESTS_DIR

# Resolved at import: other tests prepend fake binaries to PATH.
KUBECTL = shutil.which("kubectl")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(KUBECTL is None, reason="kubectl required for kustomize"),
]


def _render() -> list[dict[str, Any]]:
    out = subprocess.run(
        [str(KUBECTL), "kustomize", str(MANIFESTS_DIR / "edge" / "traefik")],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _config(docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    (cm,) = [d for d in docs if d["kind"] == "ConfigMap"]
    return {k: yaml.safe_load(v) for k, v in cm["data"].items()}


def test_traefik_image_is_digest_pinned() -> None:
    (deploy,) = [d for d in _render() if d["kind"] == "Deployment"]
    image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
    assert re.fullmatch(r"docker\.io/library/traefik:v3\.\d+\.\d+@sha256:[0-9a-f]{64}", image)


def test_acme_enables_tls_alpn_and_http_challenges_against_staging_by_default() -> None:
    static = _config(_render())["traefik.yaml"]
    acme = static["certificatesResolvers"]["le"]["acme"]
    assert acme["tlsChallenge"] == {}
    assert acme["httpChallenge"]["entryPoint"] == "web"
    assert acme["httpChallenge"]["entryPoint"] in static["entryPoints"]
    assert "staging" in acme["caServer"]
    assert acme["storage"].startswith("/data/")


def test_edge_forwards_to_the_istio_ingress_gateway_and_is_not_meshed() -> None:
    docs = _render()
    cfg = _config(docs)
    entry_points = cfg["traefik.yaml"]["entryPoints"]
    dyn = cfg["dynamic.yaml"]["http"]
    routers = dyn["routers"]
    assert routers["to-mesh-http"]["entryPoints"] == ["web"]
    assert routers["to-mesh-http"]["service"] == "mesh-gateway"
    assert routers["to-mesh-https"]["entryPoints"] == ["websecure"]
    assert routers["to-mesh-https"]["service"] == "mesh-gateway"
    assert "tls" in routers["to-mesh-https"]
    for router in routers.values():
        assert all(ep in entry_points for ep in router["entryPoints"])
    url = dyn["services"]["mesh-gateway"]["loadBalancer"]["servers"][0]["url"]
    assert url == "http://mvc-ingressgateway.mvc.svc.cluster.local:80"
    assert dyn["services"]["mesh-gateway"]["loadBalancer"]["passHostHeader"] is True
    (ns,) = [d for d in docs if d["kind"] == "Namespace"]
    assert ns["metadata"]["labels"]["istio-injection"] == "disabled"


def test_single_replica_recreate_and_hardened() -> None:
    (deploy,) = [d for d in _render() if d["kind"] == "Deployment"]
    assert deploy["spec"]["replicas"] == 1  # ACME state is not shared between OSS replicas
    assert deploy["spec"]["strategy"]["type"] == "Recreate"
    pod_spec = deploy["spec"]["template"]["spec"]
    assert not pod_spec.get("hostNetwork", False)
    assert pod_spec["securityContext"]["fsGroup"] == 65532
    sc = pod_spec["containers"][0]["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["runAsUser"] == 65532
    assert sc["readOnlyRootFilesystem"] is True
    assert sc["allowPrivilegeEscalation"] is False
    # Regression guard for SonarCloud kubernetes:S5849: drop ALL with zero added capabilities.
    assert sc["capabilities"] == {"drop": ["ALL"]}
    assert "add" not in sc["capabilities"]


def test_unprivileged_container_ports_preserve_host_ports_and_static_entrypoints() -> None:
    docs = _render()
    (deploy,) = [d for d in docs if d["kind"] == "Deployment"]
    container = deploy["spec"]["template"]["spec"]["containers"][0]
    ports = {p["name"]: p for p in container["ports"]}

    assert ports["web"] == {"name": "web", "containerPort": 8000, "hostPort": 80}
    assert ports["websecure"] == {"name": "websecure", "containerPort": 8443, "hostPort": 443}
    assert ports["traefik"] == {"name": "traefik", "containerPort": 8080}

    container_ports = [p["containerPort"] for p in container["ports"]]
    assert all(port >= 1024 for port in container_ports)
    assert len(container_ports) == len(set(container_ports))

    static = _config(docs)["traefik.yaml"]
    assert static["entryPoints"]["web"]["address"] == f":{ports['web']['containerPort']}"
    assert static["entryPoints"]["websecure"]["address"] == f":{ports['websecure']['containerPort']}"
    assert static["ping"] == {}
    assert container["readinessProbe"]["httpGet"] == {"path": "/ping", "port": 8080}
    assert container["livenessProbe"]["httpGet"] == {"path": "/ping", "port": 8080}
