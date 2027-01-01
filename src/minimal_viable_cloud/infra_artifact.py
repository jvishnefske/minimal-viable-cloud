"""Render the `mvc-infra` Flux OCI artifact: Istio CRDs, then istiod, then the platform layer.

Flux installs Istio, not Terraform. One OCI artifact carries three directories, each
reconciled by its own Flux Kustomization (see iac/gitops/flux-infra.yaml.tftpl):

- ``istio-crds/``  -> ``mvc-istio-crds``: the ``istio-system`` Namespace + Istio CRDs
- ``istiod/``      -> ``mvc-istiod`` (dependsOn ``mvc-istio-crds``): istiod, RBAC, webhooks
- ``platform/``    -> ``mvc-infra`` (dependsOn ``mvc-istiod``): ``kubectl kustomize manifests/infra``

The Istio manifests come from ``istioctl manifest generate -f manifests/istio-operator.yaml``
at render time (offline; the images are the pinned ones the airgap bundle mirrors), so the
repository does not vendor the ~23k-line generated install.

Usage: ``python -m minimal_viable_cloud.infra_artifact MANIFESTS_DIR OUT_DIR``
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

# Reconcile order; each Kustomization dependsOn the previous one.
INFRA_KUSTOMIZATIONS: tuple[str, ...] = ("mvc-istio-crds", "mvc-istiod", "mvc-infra")
INFRA_PATHS: dict[str, str] = {"mvc-istio-crds": "istio-crds", "mvc-istiod": "istiod", "mvc-infra": "platform"}
ISTIO_NAMESPACE = "istio-system"

# istiod patches caBundle/failurePolicy on its webhooks after start; Flux must create them
# once and then leave them alone, or every reconcile reverts istiod's patch.
_SSA_ANNOTATION = "kustomize.toolkit.fluxcd.io/ssa"
_WEBHOOK_KINDS = frozenset({"MutatingWebhookConfiguration", "ValidatingWebhookConfiguration"})
_PILOT_IMAGE_RE = re.compile(r"image:\s*[\"']?docker\.io/istio/pilot:([^\s\"']+)")

Runner = Callable[..., subprocess.CompletedProcess[str]]


def split_istio_manifest(
    text: str, *, pinned_tag: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split `istioctl manifest generate` output into (namespace + CRDs, everything else).

    Raises ValueError when the output has no CRDs or no istiod Deployment, or when the
    generated pilot image tag differs from `pinned_tag` (the airgap bundle mirrors only the pin).
    """
    docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict) and d.get("kind")]
    crds = [d for d in docs if d["kind"] == "CustomResourceDefinition"]
    rest = [d for d in docs if d["kind"] not in ("CustomResourceDefinition", "Namespace")]
    if not crds:
        raise ValueError("istioctl manifest generate produced no CustomResourceDefinitions")
    if not any(d["kind"] == "Deployment" and d.get("metadata", {}).get("name") == "istiod" for d in rest):
        raise ValueError("istioctl manifest generate produced no istiod Deployment")
    if pinned_tag is not None:
        tags = set(_PILOT_IMAGE_RE.findall(text))
        if tags != {pinned_tag}:
            raise ValueError(f"istioctl generated pilot image tag(s) {sorted(tags)}, operator pins {pinned_tag}")
    for doc in rest:
        if doc["kind"] in _WEBHOOK_KINDS:
            doc["metadata"].setdefault("annotations", {})[_SSA_ANNOTATION] = "IfNotPresent"
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ISTIO_NAMESPACE}}
    return [namespace, *crds], rest


def _write_docs(path: Path, docs: Sequence[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump_all(docs, sort_keys=False), encoding="utf-8")


def render_infra_artifact(
    manifests_dir: Path,
    out_dir: Path,
    *,
    istioctl: str = "istioctl",
    kubectl: str = "kubectl",
    runner: Runner = subprocess.run,
    env: dict[str, str] | None = None,
) -> Path:
    """Write istio-crds/, istiod/ and platform/ (each an all.yaml) under `out_dir`; return `out_dir`."""
    operator = manifests_dir / "istio-operator.yaml"
    pinned_tag = str(yaml.safe_load(operator.read_text(encoding="utf-8"))["spec"]["tag"])

    def _out(cmd: list[str]) -> str:
        return runner(cmd, capture_output=True, text=True, check=True, env=env).stdout

    crds, istiod = split_istio_manifest(
        _out([istioctl, "manifest", "generate", "-f", str(operator)]), pinned_tag=pinned_tag
    )
    _write_docs(out_dir / INFRA_PATHS["mvc-istio-crds"] / "all.yaml", crds)
    _write_docs(out_dir / INFRA_PATHS["mvc-istiod"] / "all.yaml", istiod)
    platform = out_dir / INFRA_PATHS["mvc-infra"] / "all.yaml"
    platform.parent.mkdir(parents=True, exist_ok=True)
    platform.write_text(_out([kubectl, "kustomize", str(manifests_dir / "infra")]), encoding="utf-8")
    return out_dir


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("usage: python -m minimal_viable_cloud.infra_artifact MANIFESTS_DIR OUT_DIR", file=sys.stderr)
        return 2
    render_infra_artifact(Path(args[0]), Path(args[1]))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
