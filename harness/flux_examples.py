"""Helpers for the ordered Flux OCI objects of the CloudNativePG example (manifests/examples/cnpg-postgres/flux).

Flux reconciles two artifacts: the operator, which is the upstream release manifest mirrored as an
OCI artifact and pinned by digest (ci/manifests.lock), then the database that needs its CRDs, whose
OCIRepository requires a cosign signature. These helpers render the Flux objects for a given
registry/tag, build the public-key Secret, and classify verification status, so the kind e2e and
the offline unit tests exercise the same code.
"""

from __future__ import annotations

import base64
import copy
import functools
import re
from pathlib import Path
from typing import Any

import yaml

from harness.config import MANIFESTS_DIR
from harness.upstream_manifests import ManifestPin, load_manifest_lock

_CNPG_DIR = MANIFESTS_DIR / "examples" / "cnpg-postgres"
EXAMPLE_DIR = _CNPG_DIR / "flux"
# Flux object of the operator; its artifact is the mirror pinned in ci/manifests.lock under this key.
OPERATOR = "cnpg-operator"
OPERATOR_LOCK_KEY = "cnpg_operator"
# (Flux object name, kustomize root rendered, pushed and signed as that artifact).
ARTIFACTS: tuple[tuple[str, Path], ...] = (("example-db", _CNPG_DIR / "cluster"),)
DEFAULT_REGISTRY = "ghcr.io/jvishnefske"
COSIGN_SECRET = "mvc-examples-cosign"
COSIGN_KEY_NAME = "mvc-examples.pub"
UNSIGNED_PROBE = "example-db-unsigned"

_REGISTRY_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*(:[0-9]+)?(/[a-z0-9._-]+)*$")
# OCI distribution spec tag grammar.
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_PUBLIC_KEY_RE = re.compile(r"^-----BEGIN PUBLIC KEY-----\n.+\n-----END PUBLIC KEY-----\n?$", re.DOTALL)


def operator_pin() -> ManifestPin:
    """The operator release manifest pin (asset sha256 and Flux artifact digest) in ci/manifests.lock."""
    return load_manifest_lock()[OPERATOR_LOCK_KEY]


@functools.cache
def operator_manifest_docs() -> tuple[dict[str, Any], ...]:
    """The fetched upstream operator release manifest as YAML documents (read-only; cached).

    It is not committed: run ``python -m harness.upstream_manifests fetch`` first.
    """
    text = operator_pin().dest().read_text(encoding="utf-8")
    return tuple(d for d in yaml.safe_load_all(text) if d)


def load_example_docs() -> list[dict[str, Any]]:
    """Return the example's Flux objects in kustomization resource order."""
    kust = yaml.safe_load((EXAMPLE_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    docs: list[dict[str, Any]] = []
    for resource in kust["resources"]:
        text = (EXAMPLE_DIR / resource).read_text(encoding="utf-8")
        docs.extend(d for d in yaml.safe_load_all(text) if d)
    return docs


def _check_registry(registry: str) -> str:
    registry = registry.strip().rstrip("/")
    if not _REGISTRY_RE.match(registry):
        raise ValueError(f"registry must look like host[:port]/path without a scheme, got {registry!r}")
    return registry


def _check_tag(tag: str) -> str:
    if not _TAG_RE.match(tag):
        raise ValueError(f"tag must match the OCI tag grammar [A-Za-z0-9_][A-Za-z0-9._-]{{0,127}}, got {tag!r}")
    return tag


def _retarget(source: dict[str, Any], registry: str, tag: str, pull_secret: str | None) -> dict[str, Any]:
    source = copy.deepcopy(source)
    spec = source["spec"]
    # Everything below the default registry is the repository path (the mirror's has several parts).
    repo = spec["url"].removeprefix(f"oci://{DEFAULT_REGISTRY}/")
    spec["url"] = f"oci://{registry}/{repo}"
    # A digest pin names the same content in every registry; only tag references follow ``tag``.
    if "digest" not in spec["ref"]:
        spec["ref"] = {"tag": tag}
    if pull_secret:
        spec["secretRef"] = {"name": pull_secret}
    return source


def render_flux_example(*, registry: str, tag: str, pull_secret: str | None = None) -> str:
    """Render the example's Flux objects pointing at ``registry``/<repo>:``tag``.

    Only the OCIRepository registry, tag and optional pull Secret change; the operator's digest pin,
    the verification policy and the Kustomizations (ordering, image pin and health gates) are kept
    exactly as committed.
    """
    registry, tag = _check_registry(registry), _check_tag(tag)
    docs = [
        _retarget(d, registry, tag, pull_secret) if d["kind"] == "OCIRepository" else d for d in load_example_docs()
    ]
    return yaml.safe_dump_all(docs, sort_keys=False)


def render_unsigned_probe(*, registry: str, tag: str, pull_secret: str | None = None) -> str:
    """Render a copy of the ``example-db`` source (same verify policy) for a tag that is NOT signed.

    It has no Kustomization, so a wrongly accepted artifact still cannot be applied; the e2e uses it
    to prove source-controller rejects unsigned revisions.
    """
    registry, tag = _check_registry(registry), _check_tag(tag)
    source = next(
        d for d in load_example_docs() if d["kind"] == "OCIRepository" and d["metadata"]["name"] == "example-db"
    )
    probe = _retarget(source, registry, tag, pull_secret)
    probe["metadata"]["name"] = UNSIGNED_PROBE
    return yaml.safe_dump(probe, sort_keys=False)


def cosign_public_key_secret(
    public_key_pem: str, *, name: str = COSIGN_SECRET, namespace: str = "flux-system"
) -> dict[str, Any]:
    """Build the Secret holding the cosign public key (source-controller only reads ``*.pub`` keys)."""
    if not _PUBLIC_KEY_RE.match(public_key_pem):
        raise ValueError("expected a PEM-encoded cosign public key (BEGIN PUBLIC KEY), never the private key")
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": "Opaque",
        "data": {COSIGN_KEY_NAME: base64.b64encode(public_key_pem.encode()).decode()},
    }


def find_condition(obj: dict[str, Any], cond_type: str) -> dict[str, Any] | None:
    """Return the status condition of ``cond_type`` or None."""
    for cond in obj.get("status", {}).get("conditions", []) or []:
        if cond.get("type") == cond_type:
            return dict(cond)
    return None


def source_verification_state(obj: dict[str, Any]) -> str:
    """Classify an OCIRepository as ``verified``, ``rejected`` or ``pending`` from its conditions."""
    verified = find_condition(obj, "SourceVerified")
    if verified and verified.get("status") == "True" and verified.get("reason") == "Succeeded":
        return "verified"
    if verified and verified.get("status") == "False":
        return "rejected"
    return "pending"
