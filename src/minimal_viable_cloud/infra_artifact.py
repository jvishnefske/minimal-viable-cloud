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
are the upstream release file, fetched by URL under a SHA-256 pin and cached.

Usage: ``python -m minimal_viable_cloud.infra_artifact MANIFESTS_DIR OUT_DIR [--platform k3s|microk8s]``
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import yaml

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

# Gateway API standard channel at the version Istio 1.31 is built and tested against
# (istio.io/latest/docs/releases/supported-releases). Bump together with the Istio pin.
GATEWAY_API_VERSION = "v1.6.0"
GATEWAY_API_URL = (
    f"https://github.com/kubernetes-sigs/gateway-api/releases/download/{GATEWAY_API_VERSION}/standard-install.yaml"
)
GATEWAY_API_SHA256 = "a557172e8348f758479e9ee4000bbbb4b4aa48302a6b73461823ea5349bad56d"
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
Fetcher = Callable[[str], bytes]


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


def _download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 - fixed https URL, SHA-256 checked
        return bytes(resp.read())


def _default_cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "mvc"


def gateway_api_crds(*, fetch: Fetcher | None = None, cache_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return the pinned Gateway API standard CRDs from ``$MVC_GATEWAY_API_CRDS``, the cache, or a download.

    Every source is SHA-256 checked. Only the CRDs are kept: the release's
    ValidatingAdmissionPolicy guards CRD upgrades and Istio does not need it.
    """
    override = os.environ.get(GATEWAY_API_ENV)
    cached = (cache_dir or _default_cache_dir()) / f"gateway-api-{GATEWAY_API_VERSION}-standard-install.yaml"
    source = Path(override) if override else cached
    data = source.read_bytes() if source.is_file() else (fetch or _download)(GATEWAY_API_URL)
    digest = hashlib.sha256(data).hexdigest()
    if digest != GATEWAY_API_SHA256:
        raise ValueError(f"Gateway API {GATEWAY_API_VERSION} sha256 {digest} != pinned {GATEWAY_API_SHA256}")
    if not source.is_file():
        cached.parent.mkdir(parents=True, exist_ok=True)
        partial = cached.with_suffix(".partial")
        partial.write_bytes(data)
        partial.replace(cached)
    docs = yaml.safe_load_all(data.decode("utf-8"))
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
    fetch: Fetcher | None = None,
) -> Path:
    """Write istio-crds/, istiod/ and platform/ (each an all.yaml) under `out_dir`; return `out_dir`."""
    operator = manifests_dir / "istio-operator.yaml"
    pinned_tag = str(yaml.safe_load(operator.read_text(encoding="utf-8"))["spec"]["tag"])

    def _out(cmd: list[str]) -> str:
        return runner(cmd, capture_output=True, text=True, check=True, env=env).stdout

    crds, istiod = split_istio_manifest(
        _out(istioctl_generate_cmd(istioctl, operator, platform)), pinned_tag=pinned_tag
    )
    _write_docs(out_dir / INFRA_PATHS["mvc-istio-crds"] / "all.yaml", [*crds, *gateway_api_crds(fetch=fetch)])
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
