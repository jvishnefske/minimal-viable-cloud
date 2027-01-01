"""Offline tests for the signed, ordered Flux OCI CloudNativePG example (manifests/examples/flux-oci-cnpg)."""

from __future__ import annotations

import base64
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from harness.config import MANIFESTS_DIR
from harness.flux_examples import (
    ARTIFACTS,
    COSIGN_SECRET,
    DEFAULT_REGISTRY,
    EXAMPLE_DIR,
    cosign_public_key_secret,
    find_condition,
    load_example_docs,
    render_flux_example,
    render_unsigned_probe,
    source_verification_state,
)

pytestmark = pytest.mark.unit

KUBECTL = shutil.which("kubectl")
PUB_PEM = "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEexample\n-----END PUBLIC KEY-----\n"


def _by_kind(docs: list[dict[str, Any]], kind: str) -> dict[str, dict[str, Any]]:
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == kind}


def test_kustomization_lists_exactly_the_example_files() -> None:
    kust = yaml.safe_load((EXAMPLE_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    assert kust["resources"] == ["cnpg-operator.yaml", "example-db.yaml"]
    docs = load_example_docs()
    assert [(d["kind"], d["metadata"]["name"]) for d in docs] == [
        ("OCIRepository", "cnpg-operator"),
        ("Kustomization", "cnpg-operator"),
        ("OCIRepository", "example-db"),
        ("Kustomization", "example-db"),
    ]
    assert {d["metadata"]["namespace"] for d in docs} == {"flux-system"}


def test_kubectl_kustomize_renders_the_same_objects() -> None:
    assert KUBECTL is not None, "kubectl comes from the nix dev shell"
    out = subprocess.run([KUBECTL, "kustomize", str(EXAMPLE_DIR)], capture_output=True, text=True, check=True).stdout
    rendered = [d for d in yaml.safe_load_all(out) if d]
    assert sorted((d["kind"], d["metadata"]["name"]) for d in rendered) == sorted(
        (d["kind"], d["metadata"]["name"]) for d in load_example_docs()
    )


def test_every_source_requires_a_cosign_signature_from_the_key_secret() -> None:
    sources = _by_kind(load_example_docs(), "OCIRepository")
    assert set(sources) == {"cnpg-operator", "example-db"}
    for name, src in sources.items():
        spec = src["spec"]
        assert spec["verify"] == {"provider": "cosign", "secretRef": {"name": COSIGN_SECRET}}, name
        assert spec["url"].startswith(f"oci://{DEFAULT_REGISTRY}/"), name
        assert spec["ref"]["tag"], name
        assert "insecure" not in spec, f"{name}: TLS must stay on by default"


def test_operator_gates_database_through_depends_on_and_health() -> None:
    ks = _by_kind(load_example_docs(), "Kustomization")
    op, db = ks["cnpg-operator"]["spec"], ks["example-db"]["spec"]
    # Operator Ready means CRDs Established and the controller/webhook rolled out.
    assert op["wait"] is True
    assert "dependsOn" not in op
    assert db["dependsOn"] == [{"name": "cnpg-operator"}]
    # The database is gated on the Cluster Ready condition, not on the one-shot smoke Job.
    assert "wait" not in db
    assert db["healthChecks"] == [
        {"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster", "name": "example-pg", "namespace": "example-db"}
    ]
    (expr,) = db["healthCheckExprs"]
    assert expr["kind"] == "Cluster"
    assert "exists(" in expr["current"] and "'Ready'" in expr["current"] and "'True'" in expr["current"]
    assert ".all(" not in expr["current"], "all() on an empty condition list would report Ready"
    for spec in (op, db):
        assert spec["prune"] is True
        assert spec["path"] == "./"
    # The database needs longer than the operator (volumes + 3 sequential instance bootstraps).
    assert db["timeout"] == "15m" and op["timeout"] == "5m"
    assert ks["example-db"]["spec"]["sourceRef"] == {"kind": "OCIRepository", "name": "example-db"}


def test_artifacts_map_to_existing_kustomize_roots() -> None:
    assert [name for name, _ in ARTIFACTS] == ["cnpg-operator", "example-db"]
    cnpg = MANIFESTS_DIR / "examples" / "cnpg-postgres"
    assert dict(ARTIFACTS) == {"cnpg-operator": cnpg / "operator", "example-db": cnpg / "cluster"}
    for _, path in ARTIFACTS:
        assert (path / "kustomization.yaml").is_file()


def test_render_rewrites_registry_tag_and_pull_secret_only() -> None:
    docs = [
        d
        for d in yaml.safe_load_all(
            render_flux_example(registry="ghcr.io/acme/", tag="abc123", pull_secret="ghcr-auth")
        )
        if d
    ]
    sources = _by_kind(docs, "OCIRepository")
    assert sources["cnpg-operator"]["spec"]["url"] == "oci://ghcr.io/acme/mvc-example-cnpg-operator"
    assert sources["example-db"]["spec"]["url"] == "oci://ghcr.io/acme/mvc-example-db"
    for src in sources.values():
        assert src["spec"]["ref"] == {"tag": "abc123"}
        assert src["spec"]["secretRef"] == {"name": "ghcr-auth"}
        assert src["spec"]["verify"]["secretRef"] == {"name": COSIGN_SECRET}
    # Kustomizations are untouched.
    assert _by_kind(docs, "Kustomization") == _by_kind(load_example_docs(), "Kustomization")


def test_render_without_pull_secret_keeps_sources_anonymous() -> None:
    docs = [d for d in yaml.safe_load_all(render_flux_example(registry=DEFAULT_REGISTRY, tag="t")) if d]
    for src in _by_kind(docs, "OCIRepository").values():
        assert "secretRef" not in src["spec"]


@pytest.mark.parametrize("bad", ["", "oci://ghcr.io/a", "ghcr.io/a b"])
def test_render_rejects_bad_registry(bad: str) -> None:
    with pytest.raises(ValueError, match="registry"):
        render_flux_example(registry=bad, tag="t")


@pytest.mark.parametrize("bad", ["", "a:b", "-x", "a" * 129])
def test_render_rejects_bad_tag(bad: str) -> None:
    with pytest.raises(ValueError, match="tag"):
        render_flux_example(registry=DEFAULT_REGISTRY, tag=bad)


def test_unsigned_probe_reuses_verification_policy_without_a_kustomization() -> None:
    doc = yaml.safe_load(render_unsigned_probe(registry="ghcr.io/acme", tag="unsigned-1", pull_secret="ghcr-auth"))
    assert doc["kind"] == "OCIRepository"
    assert doc["metadata"] == {"name": "example-db-unsigned", "namespace": "flux-system"}
    assert doc["spec"]["url"] == "oci://ghcr.io/acme/mvc-example-db"
    assert doc["spec"]["ref"] == {"tag": "unsigned-1"}
    assert doc["spec"]["verify"] == {"provider": "cosign", "secretRef": {"name": COSIGN_SECRET}}
    assert doc["spec"]["secretRef"] == {"name": "ghcr-auth"}


def test_cosign_public_key_secret_uses_pub_suffix_and_base64() -> None:
    secret = cosign_public_key_secret(PUB_PEM)
    assert secret["kind"] == "Secret"
    assert secret["metadata"] == {"name": COSIGN_SECRET, "namespace": "flux-system"}
    assert secret["type"] == "Opaque"
    (key,) = secret["data"]
    assert key.endswith(".pub"), "source-controller ignores keys without the .pub extension"
    assert base64.b64decode(secret["data"][key]).decode() == PUB_PEM


def test_cosign_public_key_secret_rejects_private_or_garbage_keys() -> None:
    with pytest.raises(ValueError, match="public key"):
        cosign_public_key_secret(
            "-----BEGIN ENCRYPTED SIGSTORE PRIVATE KEY-----\nx\n-----END ENCRYPTED SIGSTORE PRIVATE KEY-----\n"
        )
    with pytest.raises(ValueError, match="public key"):
        cosign_public_key_secret("not a key")


def _oci(conditions: list[dict[str, str]]) -> dict[str, Any]:
    return {"status": {"conditions": conditions}}


def test_find_condition_and_source_verification_state() -> None:
    ok = _oci(
        [{"type": "Ready", "status": "True"}, {"type": "SourceVerified", "status": "True", "reason": "Succeeded"}]
    )
    assert find_condition(ok, "Ready") == {"type": "Ready", "status": "True"}
    assert find_condition(ok, "Missing") is None
    assert find_condition({}, "Ready") is None
    assert source_verification_state(ok) == "verified"

    bad = _oci(
        [
            {"type": "Ready", "status": "False", "reason": "VerificationError"},
            {"type": "SourceVerified", "status": "False", "reason": "VerificationError", "message": "no signatures"},
        ]
    )
    assert source_verification_state(bad) == "rejected"
    assert source_verification_state(_oci([{"type": "Ready", "status": "Unknown"}])) == "pending"
    # A verified condition with a non-success reason is not treated as verified.
    odd = _oci([{"type": "SourceVerified", "status": "True", "reason": "Skipped"}])
    assert source_verification_state(odd) == "pending"
