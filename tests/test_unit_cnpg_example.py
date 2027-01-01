"""Offline checks for the CloudNativePG example (operator + HA PostgreSQL cluster)."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from harness.config import MANIFESTS_DIR

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl required for kustomize"),
    # operator/ renders the CNPG release manifest pinned in ci/manifests.lock.
    pytest.mark.usefixtures("pinned_upstream_manifests"),
]

EXAMPLE = "examples/cnpg-postgres"
DIGEST_REF = re.compile(r"@sha256:[0-9a-f]{64}$")


def _render(path: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["kubectl", "kustomize", str(MANIFESTS_DIR / path)], check=True, capture_output=True, text=True
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == kind]


def _unknown_fields(value: Any, schema: dict[str, Any], path: str = "spec") -> list[str]:
    """Return field paths in `value` that the CRD structural schema does not declare."""
    if schema.get("x-kubernetes-preserve-unknown-fields") or not isinstance(value, dict):
        return []
    props = schema.get("properties")
    if props is None:
        return []
    bad: list[str] = []
    for key, child in value.items():
        if key not in props:
            bad.append(f"{path}.{key}")
        else:
            bad.extend(_unknown_fields(child, props[key], f"{path}.{key}"))
    return bad


def test_operator_renders_pinned_release_with_crds_and_digest_pinned_image() -> None:
    docs = _render(f"{EXAMPLE}/operator")
    crds = {d["spec"]["names"]["kind"] for d in _kind(docs, "CustomResourceDefinition")}
    assert {"Cluster", "Backup", "ScheduledBackup", "Pooler"} <= crds
    assert [n["metadata"]["name"] for n in _kind(docs, "Namespace")] == ["cnpg-system"]
    (deploy,) = _kind(docs, "Deployment")
    assert deploy["metadata"]["name"] == "cnpg-controller-manager"
    image = deploy["spec"]["template"]["spec"]["containers"][0]["image"]
    assert image.startswith("ghcr.io/cloudnative-pg/cloudnative-pg:1.31.0@sha256:")
    assert DIGEST_REF.search(image)


def test_cluster_is_ha_with_generated_credentials_and_pinned_image() -> None:
    docs = _render(f"{EXAMPLE}/cluster")
    (cluster,) = _kind(docs, "Cluster")
    spec = cluster["spec"]
    assert spec["instances"] >= 3
    assert spec["enableSuperuserAccess"] is False
    assert DIGEST_REF.search(spec["imageName"])
    assert ":latest" not in spec["imageName"]
    assert spec["affinity"]["enablePodAntiAffinity"] is True
    # No static password anywhere: the operator generates the app Secret at provisioning.
    initdb = spec["bootstrap"]["initdb"]
    assert "secret" not in initdb
    assert "password" not in yaml.safe_dump(cluster).lower()
    assert spec["storage"]["size"]


def test_cluster_spec_matches_operator_crd_schema() -> None:
    crd = next(
        d
        for d in _kind(_render(f"{EXAMPLE}/operator"), "CustomResourceDefinition")
        if d["spec"]["names"]["kind"] == "Cluster"
    )
    version = next(v for v in crd["spec"]["versions"] if v["name"] == "v1")
    (cluster,) = _kind(_render(f"{EXAMPLE}/cluster"), "Cluster")
    assert cluster["apiVersion"] == "postgresql.cnpg.io/v1"
    assert _unknown_fields(cluster["spec"], version["schema"]["openAPIV3Schema"]["properties"]["spec"]) == []


def test_database_namespace_is_not_mesh_injected_and_client_uses_generated_secret() -> None:
    docs = _render(f"{EXAMPLE}/cluster")
    (ns,) = _kind(docs, "Namespace")
    assert ns["metadata"]["labels"]["istio-injection"] == "disabled"
    (job,) = _kind(docs, "Job")
    env = job["spec"]["template"]["spec"]["containers"][0]["env"][0]
    ref = env["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "example-pg-app", "key": "uri"}
    assert DIGEST_REF.search(job["spec"]["template"]["spec"]["containers"][0]["image"])
