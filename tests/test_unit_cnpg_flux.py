"""Offline tests for the Flux objects of the CloudNativePG example (manifests/examples/cnpg-postgres/flux)."""

from __future__ import annotations

import base64
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness.config import MANIFESTS_DIR
from harness.flux_examples import (
    ARTIFACTS,
    COSIGN_SECRET,
    DEFAULT_REGISTRY,
    EXAMPLE_DIR,
    OPERATOR,
    cosign_public_key_secret,
    find_condition,
    load_example_docs,
    operator_manifest_docs,
    operator_pin,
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


def test_every_source_is_pinned_by_digest_or_requires_a_cosign_signature() -> None:
    sources = _by_kind(load_example_docs(), "OCIRepository")
    assert set(sources) == {OPERATOR, "example-db"}
    for name, src in sources.items():
        assert src["spec"]["url"].startswith(f"oci://{DEFAULT_REGISTRY}/"), name
        assert "insecure" not in src["spec"], f"{name}: TLS must stay on by default"
    # The database artifact is published by the user: only revisions signed by the key are accepted.
    db = sources["example-db"]["spec"]
    assert db["verify"] == {"provider": "cosign", "secretRef": {"name": COSIGN_SECRET}}
    assert db["ref"]["tag"]
    # The operator is upstream content: exactly the artifact digest pinned in ci/manifests.lock.
    pin = operator_pin()
    operator = sources[OPERATOR]["spec"]
    assert operator["ref"] == {"digest": pin.oci_digest}
    assert operator["url"] == pin.oci_url(DEFAULT_REGISTRY)


def test_operator_kustomization_runs_the_release_controller_image_by_digest(
    pinned_upstream_manifests: list[Path], tmp_path: Path
) -> None:
    assert KUBECTL is not None, "kubectl comes from the nix dev shell"
    pin = operator_pin()
    assert pin.dest() in pinned_upstream_manifests
    (image_pin,) = _by_kind(load_example_docs(), "Kustomization")[OPERATOR]["spec"]["images"]
    # Release tag, asset name and controller image tag move together on upgrade.
    assert pin.tag == f"v{image_pin['newTag']}"
    assert pin.asset == f"cnpg-{image_pin['newTag']}.yaml"
    (deploy,) = [d for d in operator_manifest_docs() if d["kind"] == "Deployment"]
    assert deploy["metadata"]["name"] == "cnpg-controller-manager"
    (container,) = deploy["spec"]["template"]["spec"]["containers"]
    assert container["image"] == f"{image_pin['name']}:{image_pin['newTag']}", "the image pin must match upstream"

    # kustomize-controller applies spec.images as a kustomize image transformer over the artifact.
    (tmp_path / "operator.yaml").write_bytes(pin.dest().read_bytes())
    kust = {"resources": ["operator.yaml"], "images": [image_pin]}
    (tmp_path / "kustomization.yaml").write_text(yaml.safe_dump(kust), encoding="utf-8")
    out = subprocess.run([KUBECTL, "kustomize", str(tmp_path)], capture_output=True, text=True, check=True).stdout
    (rendered,) = [d for d in yaml.safe_load_all(out) if d and d["kind"] == "Deployment"]
    image = rendered["spec"]["template"]["spec"]["containers"][0]["image"]
    assert image == f"{image_pin['name']}:{image_pin['newTag']}@{image_pin['digest']}"
    assert image_pin["digest"].startswith("sha256:") and len(image_pin["digest"]) == 71


def test_operator_manifest_is_not_vendored() -> None:
    cnpg = MANIFESTS_DIR / "examples" / "cnpg-postgres"
    assert not (cnpg / "operator").exists(), "the operator comes from Flux, not from a committed kustomization"
    assert not (MANIFESTS_DIR / "examples" / "flux-oci-cnpg").exists(), "one CNPG example: cnpg-postgres/flux"
    assert sorted(p.name for p in cnpg.iterdir() if p.is_dir() and p != operator_pin().dest().parent) == [
        "backup",
        "cluster",
        "flux",
        "restore",
    ]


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
    assert ks[OPERATOR]["spec"]["sourceRef"] == {"kind": "OCIRepository", "name": OPERATOR}


def test_artifacts_map_to_existing_kustomize_roots() -> None:
    # Only the database is rendered and pushed from this repository; the operator is mirrored upstream content.
    assert dict(ARTIFACTS) == {"example-db": MANIFESTS_DIR / "examples" / "cnpg-postgres" / "cluster"}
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
    assert sources[OPERATOR]["spec"]["url"] == "oci://ghcr.io/acme/mirror/cloudnative-pg/operator-manifests"
    assert sources[OPERATOR]["spec"]["ref"] == {"digest": operator_pin().oci_digest}, "a digest pin never follows a tag"
    assert "verify" not in sources[OPERATOR]["spec"]
    assert sources["example-db"]["spec"]["url"] == "oci://ghcr.io/acme/mvc-example-db"
    assert sources["example-db"]["spec"]["ref"] == {"tag": "abc123"}
    assert sources["example-db"]["spec"]["verify"]["secretRef"] == {"name": COSIGN_SECRET}
    for src in sources.values():
        assert src["spec"]["secretRef"] == {"name": "ghcr-auth"}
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
