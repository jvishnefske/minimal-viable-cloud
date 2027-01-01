"""Helpers for the signed, ordered Flux OCI example in manifests/examples/flux-oci-cnpg.

The example ships two Flux artifacts (CloudNativePG operator, then the database that needs its CRDs)
whose OCIRepositories require a cosign signature. These helpers render the Flux objects for a given
registry/tag, build the public-key Secret, and classify verification status, so the kind e2e and
the offline unit tests exercise the same code.
"""

from __future__ import annotations

import base64
import copy
import re
from pathlib import Path
from typing import Any

import yaml

from harness.config import MANIFESTS_DIR

EXAMPLE_DIR = MANIFESTS_DIR / "examples" / "flux-oci-cnpg"
_CNPG_DIR = MANIFESTS_DIR / "examples" / "cnpg-postgres"
# (Flux object name == OCI repository suffix, kustomize root pushed as that artifact), in apply order.
ARTIFACTS: tuple[tuple[str, Path], ...] = (
    ("cnpg-operator", _CNPG_DIR / "operator"),
    ("example-db", _CNPG_DIR / "cluster"),
)
DEFAULT_REGISTRY = "ghcr.io/jvishnefske"
COSIGN_SECRET = "mvc-examples-cosign"
COSIGN_KEY_NAME = "mvc-examples.pub"
UNSIGNED_PROBE = "example-db-unsigned"

_REGISTRY_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*(:[0-9]+)?(/[a-z0-9._-]+)*$")
# OCI distribution spec tag grammar.
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_PUBLIC_KEY_RE = re.compile(r"^-----BEGIN PUBLIC KEY-----\n.+\n-----END PUBLIC KEY-----\n?$", re.DOTALL)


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
    repo = spec["url"].rsplit("/", 1)[1]
    spec["url"] = f"oci://{registry}/{repo}"
    spec["ref"] = {"tag": tag}
    if pull_secret:
        spec["secretRef"] = {"name": pull_secret}
    return source


def render_flux_example(*, registry: str, tag: str, pull_secret: str | None = None) -> str:
    """Render the example's Flux objects pointing at ``registry``/<repo>:``tag``.

    Only the OCIRepository URL, tag and optional pull Secret change; the verification policy and
    the Kustomizations (ordering and health gates) are kept exactly as committed.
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
