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
    acme = _config(_render())["traefik.yaml"]["certificatesResolvers"]["le"]["acme"]
    assert acme["tlsChallenge"] == {}
    assert acme["httpChallenge"]["entryPoint"] == "web"
    assert "staging" in acme["caServer"]
    assert acme["storage"].startswith("/data/")


def test_edge_forwards_to_the_istio_ingress_gateway_and_is_not_meshed() -> None:
    docs = _render()
    dyn = _config(docs)["dynamic.yaml"]["http"]
    url = dyn["services"]["mesh-gateway"]["loadBalancer"]["servers"][0]["url"]
    assert url == "http://mvc-ingressgateway.mvc.svc.cluster.local:80"
    assert dyn["services"]["mesh-gateway"]["loadBalancer"]["passHostHeader"] is True
    (ns,) = [d for d in docs if d["kind"] == "Namespace"]
    assert ns["metadata"]["labels"]["istio-injection"] == "disabled"


def test_single_replica_recreate_and_hardened() -> None:
    (deploy,) = [d for d in _render() if d["kind"] == "Deployment"]
    assert deploy["spec"]["replicas"] == 1  # ACME state is not shared between OSS replicas
    assert deploy["spec"]["strategy"]["type"] == "Recreate"
    sc = deploy["spec"]["template"]["spec"]["containers"][0]["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["readOnlyRootFilesystem"] is True
    assert sc["capabilities"]["drop"] == ["ALL"]
