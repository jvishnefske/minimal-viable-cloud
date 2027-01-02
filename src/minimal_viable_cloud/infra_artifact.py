"""Render the `mvc-infra` Flux OCI artifact: Istio CRDs, then istiod, then the platform layer.

Flux installs Istio, not Terraform. One OCI artifact carries three directories, each
reconciled by its own Flux Kustomization (see iac/gitops/flux-infra.yaml.tftpl):

- ``istio-crds/``  -> ``mvc-istio-crds``: the ``istio-system`` Namespace, Istio CRDs and the
  Kubernetes Gateway API CRDs (ambient waypoints are Gateway API ``Gateway`` objects)
- ``istiod/``      -> ``mvc-istiod`` (dependsOn ``mvc-istio-crds``): istiod, istio-cni, ztunnel
- ``platform/``    -> ``mvc-infra`` (dependsOn ``mvc-istiod``): ``kubectl kustomize manifests/infra``

Istio runs in ambient mode (no sidecars): ztunnel on every node does L4 mTLS, and a waypoint
in the ``mvc`` namespace does L7 (routing, retries, request metrics, spans).

The Istio manifests come from ``istioctl manifest generate -f manifests/istio-operator.yaml``
at render time (offline; the images are the pinned ones the airgap bundle mirrors), so the
repository does not vendor the ~23k-line generated install. The istio-cni node agent writes
into the distribution's CNI directories, so the Istio ``platform`` (k3s, microk8s, or the
default for kind) is a render argument, not part of the operator file. The Gateway API CRDs
are pinned by SHA-256 in ``ci/manifests.lock`` (``manifests.gateway_api``) and fetched/verified
through :mod:`minimal_viable_cloud.upstream_manifests`.

Usage: ``python -m minimal_viable_cloud.infra_artifact MANIFESTS_DIR OUT_DIR [--platform k3s|microk8s]``
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

from minimal_viable_cloud.upstream_manifests import ManifestPin, Opener, load_manifest_lock, resolve_manifest

# Reconcile order; each Kustomization dependsOn the previous one.
INFRA_KUSTOMIZATIONS: tuple[str, ...] = ("mvc-istio-crds", "mvc-istiod", "mvc-infra")
INFRA_PATHS: dict[str, str] = {"mvc-istio-crds": "istio-crds", "mvc-istiod": "istiod", "mvc-infra": "platform"}
ISTIO_NAMESPACE = "istio-system"

# Istio `values.global.platform` per guest OS: it selects the CNI config/bin directories that
# istio-cni writes into. kind (any stock kubelet) uses the default /etc/cni/net.d + /opt/cni/bin.
ISTIO_PLATFORMS: tuple[str, ...] = ("", "k3s", "microk8s")
_PLATFORM_BY_OS: dict[str, str] = {
    "fedora-coreos": "k3s",
    "fedora-coreos-ha": "k3s",
    "nixos": "k3s",
    "ubuntu-core": "microk8s",
}

# Lock key in ci/manifests.lock (bumped together with the Istio pin in manifests/istio-operator.yaml).
GATEWAY_API_MANIFEST_KEY = "gateway_api"
# Path to a local copy of the release file (same SHA-256) for rendering without network access.
GATEWAY_API_ENV = "MVC_GATEWAY_API_CRDS"

# istiod patches caBundle/failurePolicy on its webhooks after start; Flux must create them
# once and then leave them alone, or every reconcile reverts istiod's patch.
_SSA_ANNOTATION = "kustomize.toolkit.fluxcd.io/ssa"
_WEBHOOK_KINDS = frozenset({"MutatingWebhookConfiguration", "ValidatingWebhookConfiguration"})
_ISTIO_IMAGE_RE = re.compile(r"image:\s*[\"']?docker\.io/istio/([a-z0-9-]+):([^\s\"']+)")
# Images the ambient profile must render; each one is mirrored (ci/images.lock, airgap bundle).
AMBIENT_ISTIO_IMAGES: frozenset[str] = frozenset({"pilot", "install-cni", "ztunnel"})

Runner = Callable[..., subprocess.CompletedProcess[str]]


def platform_for_os(os_name: str) -> str:
    """Istio platform for a guest OS / overlay name (kind and unknown names get the default)."""
    return _PLATFORM_BY_OS.get(os_name, "")


def istio_images(text: str) -> dict[str, set[str]]:
    """Map each `docker.io/istio/<name>` image in rendered YAML to the tags it is used with."""
    found: dict[str, set[str]] = {}
    for name, tag in _ISTIO_IMAGE_RE.findall(text):
        found.setdefault(name, set()).add(tag)
    return found


def split_istio_manifest(
    text: str, *, pinned_tag: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split `istioctl manifest generate` output into (namespace + CRDs, everything else).

    Raises ValueError when the output has no CRDs or no istiod Deployment; with `pinned_tag`,
    also when an ambient image (pilot, install-cni, ztunnel) is missing or any Istio image tag
    differs from the pin (the airgap bundle and the CI mirror carry only the pin).
    """
    docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict) and d.get("kind")]
    crds = [d for d in docs if d["kind"] == "CustomResourceDefinition"]
    rest = [d for d in docs if d["kind"] not in ("CustomResourceDefinition", "Namespace")]
    if not crds:
        raise ValueError("istioctl manifest generate produced no CustomResourceDefinitions")
    if not any(d["kind"] == "Deployment" and d.get("metadata", {}).get("name") == "istiod" for d in rest):
        raise ValueError("istioctl manifest generate produced no istiod Deployment")
    if pinned_tag is not None:
        images = istio_images(text)
        missing = sorted(AMBIENT_ISTIO_IMAGES - images.keys())
        if missing:
            raise ValueError(f"istioctl generated no {missing} image; the operator profile must be ambient")
        stray = sorted(f"{name}:{tag}" for name, tags in images.items() for tag in tags if tag != pinned_tag)
        if stray:
            raise ValueError(f"istioctl generated Istio image(s) {stray}, operator pins {pinned_tag}")
    for doc in rest:
        if doc["kind"] in _WEBHOOK_KINDS:
            doc["metadata"].setdefault("annotations", {})[_SSA_ANNOTATION] = "IfNotPresent"
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ISTIO_NAMESPACE}}
    return [namespace, *crds], rest


def gateway_api_pin(lock: Path | None = None) -> ManifestPin:
    """Return the Gateway API release pin from ``ci/manifests.lock``."""
    return load_manifest_lock(lock)[GATEWAY_API_MANIFEST_KEY]


def gateway_api_crds(
    *,
    cache_dir: Path | None = None,
    source_dir: Path | None = None,
    opener: Opener | None = None,
    lock: Path | None = None,
) -> list[dict[str, Any]]:
    """Return the pinned Gateway API standard CRDs from ``ci/manifests.lock``.

    Resolves from ``$MVC_GATEWAY_API_CRDS``, the verified cache, ``$MVC_BUNDLE_DIR/upstream-manifests``
    (or ``source_dir``), or an HTTPS download. Every source is SHA-256 checked against the lock.
    Only the CRDs are kept: the release's ValidatingAdmissionPolicy guards CRD upgrades and Istio
    does not need it.
    """
    override = os.environ.get(GATEWAY_API_ENV)
    pin = gateway_api_pin(lock)
    path = resolve_manifest(
        pin,
        override_path=Path(override) if override else None,
        cache_dir=cache_dir,
        source_dir=source_dir,
        opener=opener,
    )
    docs = yaml.safe_load_all(path.read_text(encoding="utf-8"))
    return [d for d in docs if isinstance(d, dict) and d.get("kind") == "CustomResourceDefinition"]


def istioctl_generate_cmd(istioctl: str, operator: Path, platform: str = "") -> list[str]:
    """`istioctl manifest generate` for the operator file and the distribution's CNI platform."""
    if platform not in ISTIO_PLATFORMS:
        raise ValueError(f"Unknown Istio platform {platform!r}; expected one of {ISTIO_PLATFORMS}")
    cmd = [istioctl, "manifest", "generate", "-f", str(operator)]
    return [*cmd, "--set", f"values.global.platform={platform}"] if platform else cmd


def _write_docs(path: Path, docs: Sequence[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump_all(docs, sort_keys=False), encoding="utf-8")


def render_infra_artifact(
    manifests_dir: Path,
    out_dir: Path,
    *,
    platform: str = "",
    istioctl: str = "istioctl",
    kubectl: str = "kubectl",
    runner: Runner = subprocess.run,
    env: dict[str, str] | None = None,
    opener: Opener | None = None,
    source_dir: Path | None = None,
) -> Path:
    """Write istio-crds/, istiod/ and platform/ (each an all.yaml) under `out_dir`; return `out_dir`."""
    operator = manifests_dir / "istio-operator.yaml"
    pinned_tag = str(yaml.safe_load(operator.read_text(encoding="utf-8"))["spec"]["tag"])

    def _out(cmd: list[str]) -> str:
        return runner(cmd, capture_output=True, text=True, check=True, env=env).stdout

    crds, istiod = split_istio_manifest(
        _out(istioctl_generate_cmd(istioctl, operator, platform)), pinned_tag=pinned_tag
    )
    _write_docs(
        out_dir / INFRA_PATHS["mvc-istio-crds"] / "all.yaml",
        [*crds, *gateway_api_crds(opener=opener, source_dir=source_dir)],
    )
    _write_docs(out_dir / INFRA_PATHS["mvc-istiod"] / "all.yaml", istiod)
    platform_yaml = out_dir / INFRA_PATHS["mvc-infra"] / "all.yaml"
    platform_yaml.parent.mkdir(parents=True, exist_ok=True)
    platform_yaml.write_text(_out([kubectl, "kustomize", str(manifests_dir / "infra")]), encoding="utf-8")
    return out_dir


_USAGE = "usage: python -m minimal_viable_cloud.infra_artifact MANIFESTS_DIR OUT_DIR [--platform k3s|microk8s]"


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    platform = ""
    if len(args) == 4 and args[2] == "--platform":
        platform = args[3]
        args = args[:2]
    if len(args) != 2 or platform not in ISTIO_PLATFORMS:
        print(_USAGE, file=sys.stderr)
        return 2
    render_infra_artifact(Path(args[0]), Path(args[1]), platform=platform)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
