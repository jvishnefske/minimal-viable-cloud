"""Ephemeral kind + Istio pre-merge preview orchestrator for `mvc preview`."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from minimal_viable_cloud.infra_artifact import gateway_api_crds
from minimal_viable_cloud.status import (
    SYSTEM_NAMESPACES,
    ClusterStatus,
    ProbeTarget,
    collect_cluster_status,
    parse_namespace_filter,
)
from minimal_viable_cloud.templates import copy_templates_tree, get_templates_root
from minimal_viable_cloud.validate import render_target_yaml, validate_manifests

# Pinned CLI tool versions and SHA256 checksums (kept in sync with .github/workflows/kind-e2e.yml).
KIND_VERSION = "v0.33.0"
KIND_SHA256 = "aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d"
ISTIO_VERSION = "1.31.3"
ISTIO_SHA256 = "382c3004ce2e9c5ed3064b092ae0da7f6bbe30c766a1be282f45725add004860"

DEFAULT_CLUSTER_NAME = "mvc-preview"
DEFAULT_WAIT_TIMEOUT = "180s"
CORE_INFRA_FILES = ("namespace.yaml", "istio-mesh.yaml", "istio-gateway.yaml", "waypoint.yaml")
CORE_IMAGE_KEYS = ("istio_pilot", "istio_proxyv2", "istio_install_cni", "istio_ztunnel")
OBSERVABILITY_IMAGE_KEYS = ("prometheus", "grafana", "tempo")

_CLUSTER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_DURATION_RE = re.compile(r"^\d+[smh]$")
_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
_WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "Pod"})

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class PreviewImagePin:
    """Mirrored container image reference loaded into ephemeral preview clusters."""

    key: str
    mirror: str
    digest: str
    load_as: str

    @property
    def mirror_digest_ref(self) -> str:
        return f"{self.mirror}@{self.digest}"


# Fallback pins matching ci/images.lock for wheel/uvx runs without a repo checkout.
DEFAULT_PREVIEW_IMAGES: dict[str, PreviewImagePin] = {
    "kind_node": PreviewImagePin(
        key="kind_node",
        mirror="ghcr.io/jvishnefske/mirror/kindest/node:v1.35.8",
        digest="sha256:07b2536e30b803ed61d1677a79df6115f798ce64c80f9e22f6ed45afd09323c0",
        load_as="",
    ),
    "istio_pilot": PreviewImagePin(
        key="istio_pilot",
        mirror="ghcr.io/jvishnefske/mirror/istio/pilot:1.31.3",
        digest="sha256:6ad1e816c4d4767ba3f30a6286a96d121851ddb23d33e20736758acb5f3f4ea9",
        load_as="docker.io/istio/pilot:1.31.3",
    ),
    "istio_proxyv2": PreviewImagePin(
        key="istio_proxyv2",
        mirror="ghcr.io/jvishnefske/mirror/istio/proxyv2:1.31.3",
        digest="sha256:eb74eacea98d3fb1e239ea84016085155478586a554158676b9b67d960151084",
        load_as="docker.io/istio/proxyv2:1.31.3",
    ),
    "istio_install_cni": PreviewImagePin(
        key="istio_install_cni",
        mirror="ghcr.io/jvishnefske/mirror/istio/install-cni:1.31.3",
        digest="sha256:e98782038634ef4fadaf78b53dd8fa4134fda3d65838ead5fc1edef245451c0f",
        load_as="docker.io/istio/install-cni:1.31.3",
    ),
    "istio_ztunnel": PreviewImagePin(
        key="istio_ztunnel",
        mirror="ghcr.io/jvishnefske/mirror/istio/ztunnel:1.31.3",
        digest="sha256:2c27371b3139ecbf4f5a017354bd540889482441712e88cd8e654ead5a3eb5b2",
        load_as="docker.io/istio/ztunnel:1.31.3",
    ),
    "prometheus": PreviewImagePin(
        key="prometheus",
        mirror="ghcr.io/jvishnefske/mirror/prom/prometheus:v2.55.1",
        digest="sha256:2659f4c2ebb718e7695cb9b25ffa7d6be64db013daba13e05c875451cf51b0d3",
        load_as="docker.io/prom/prometheus:v2.55.1",
    ),
    "grafana": PreviewImagePin(
        key="grafana",
        mirror="ghcr.io/jvishnefske/mirror/grafana/grafana:11.3.0",
        digest="sha256:a0f881232a6fb71a0554a47d0fe2203b6888fe77f4cefb7ea62bed7eb54e13c3",
        load_as="docker.io/grafana/grafana:11.3.0",
    ),
    "tempo": PreviewImagePin(
        key="tempo",
        mirror="ghcr.io/jvishnefske/mirror/grafana/tempo:2.6.1",
        digest="sha256:ef4384fce6e8ad22b95b243d8fc165628cda655376fd50e7850536ad89d71d50",
        load_as="docker.io/grafana/tempo:2.6.1",
    ),
}

_KIND_CLUSTER_CONFIG = """\
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraPortMappings:
      - containerPort: 30080
        hostPort: 30080
        protocol: TCP
"""


def validate_cluster_name(name: str) -> str:
    """Validate kind cluster name against DNS-label rules."""
    cleaned = name.strip()
    if not _CLUSTER_NAME_RE.match(cleaned):
        raise ValueError(f"Invalid cluster name {name!r}: must match {_CLUSTER_NAME_RE.pattern}")
    return cleaned


def validate_wait_timeout(timeout: str) -> str:
    """Validate kubectl rollout timeout string (e.g. '180s', '3m')."""
    cleaned = timeout.strip()
    if not _DURATION_RE.match(cleaned):
        raise ValueError(f"Invalid wait timeout {timeout!r}: expected e.g. '180s' or '3m'")
    return cleaned


def parse_load_images(values: list[str] | None) -> list[str]:
    """Split repeatable / comma- or newline-separated image refs, validate them, and drop duplicates."""
    refs: list[str] = []
    for value in values or []:
        for ref in re.split(r"[,\s]+", value):
            if not ref:
                continue
            if not _IMAGE_REF_RE.match(ref):
                raise ValueError(f"Invalid image reference {ref!r}: must match {_IMAGE_REF_RE.pattern}")
            if ref not in refs:
                refs.append(ref)
    return refs


def load_preview_images(lock_path: Path | None = None) -> dict[str, PreviewImagePin]:
    """Load mirrored image pins from `ci/images.lock` when available, else use bundled defaults."""
    candidate = lock_path
    if candidate is None:
        repo_lock = Path(__file__).resolve().parents[2] / "ci" / "images.lock"
        if repo_lock.is_file():
            candidate = repo_lock
    if candidate is None or not candidate.is_file():
        return dict(DEFAULT_PREVIEW_IMAGES)

    with candidate.open("rb") as fh:
        data = tomllib.load(fh)
    images = data.get("images") or {}
    pins: dict[str, PreviewImagePin] = {}
    for key, raw in images.items():
        if isinstance(raw, dict):
            pins[str(key)] = PreviewImagePin(
                key=str(key),
                mirror=str(raw["mirror"]),
                digest=str(raw["digest"]),
                load_as=str(raw.get("load_as") or ""),
            )
    return pins


def detect_workload_namespaces(rendered_yaml: str) -> list[str]:
    """Auto-detect application namespaces from rendered Kubernetes YAML."""
    docs = [d for d in yaml.safe_load_all(rendered_yaml) if isinstance(d, dict)]
    declared: list[str] = []
    for doc in docs:
        if doc.get("kind") == "Namespace":
            name = str((doc.get("metadata") or {}).get("name") or "").strip()
            if name and name not in SYSTEM_NAMESPACES and name not in declared:
                declared.append(name)
    if declared:
        return declared

    inferred: list[str] = []
    for doc in docs:
        if doc.get("kind") in _WORKLOAD_KINDS:
            ns = str((doc.get("metadata") or {}).get("namespace") or "").strip()
            if ns and ns not in SYSTEM_NAMESPACES and ns not in inferred:
                inferred.append(ns)
    return inferred


def _write_private_file(path: Path, content: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download_verified(url: str, dest: Path, expected_sha256: str) -> None:
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS download URL: {url}")
    with urllib.request.urlopen(url, timeout=120) as resp:
        data = resp.read()
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    actual = _sha256_file(dest)
    if actual != expected_sha256:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"SHA256 mismatch for {url}: expected {expected_sha256}, got {actual}")


def _extract_tar_binary(archive: Path, member_name: str, dest: Path) -> None:
    with tarfile.open(archive, "r:gz") as tf:
        target = next(
            (m for m in tf.getmembers() if m.isfile() and Path(m.name).name == member_name),
            None,
        )
        if target is None:
            raise RuntimeError(f"Binary {member_name!r} not found in {archive.name}")
        extracted = tf.extractfile(target)
        if extracted is None:
            raise RuntimeError(f"Failed to read {member_name!r} from {archive.name}")
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
        with os.fdopen(fd, "wb") as fh:
            shutil.copyfileobj(extracted, fh)


def _run_checked(cmd: list[str], *, runner: CommandRunner, step: str) -> subprocess.CompletedProcess[str]:
    result = runner(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"{step} failed (`{' '.join(cmd)}`): {detail}")
    return result


def _ensure_binary_from_path_or_dir(name: str, tools_dir: Path) -> Path | None:
    candidate = tools_dir / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    found = shutil.which(name)
    return Path(found) if found else None


def ensure_preview_tools(
    tools_dir: Path,
    *,
    kind_node_ref: str,
    runner: CommandRunner = subprocess.run,
    downloader: Callable[[str, Path, str], None] = _download_verified,
) -> dict[str, str]:
    """Ensure pinned `kind`, `istioctl`, and `kubectl` are installed and on PATH."""
    tools_dir.mkdir(parents=True, exist_ok=True)
    tools_dir.chmod(0o755)

    with tempfile.TemporaryDirectory(prefix="mvc-tools-dl-") as tmp:
        tmp_path = Path(tmp)
        kind_bin = _ensure_binary_from_path_or_dir("kind", tools_dir)
        if kind_bin is None:
            dl_kind = tmp_path / "kind"
            url = f"https://github.com/kubernetes-sigs/kind/releases/download/{KIND_VERSION}/kind-linux-amd64"
            downloader(url, dl_kind, KIND_SHA256)
            kind_bin = tools_dir / "kind"
            shutil.copyfile(dl_kind, kind_bin)
            kind_bin.chmod(0o755)

        istioctl_bin = _ensure_binary_from_path_or_dir("istioctl", tools_dir)
        if istioctl_bin is None:
            dl_istio = tmp_path / "istioctl.tar.gz"
            url = (
                f"https://github.com/istio/istio/releases/download/{ISTIO_VERSION}/"
                f"istioctl-{ISTIO_VERSION}-linux-amd64.tar.gz"
            )
            downloader(url, dl_istio, ISTIO_SHA256)
            istioctl_bin = tools_dir / "istioctl"
            _extract_tar_binary(dl_istio, "istioctl", istioctl_bin)

    _run_checked(["docker", "pull", kind_node_ref], runner=runner, step="docker pull kind_node")
    kubectl_bin = _ensure_binary_from_path_or_dir("kubectl", tools_dir)
    if kubectl_bin is None:
        kubectl_bin = _extract_kubectl_from_kind_node(kind_node_ref, tools_dir, runner=runner)

    current_path = os.environ.get("PATH", "")
    tools_str = str(tools_dir)
    if tools_str not in current_path.split(os.pathsep):
        os.environ["PATH"] = f"{tools_str}{os.pathsep}{current_path}" if current_path else tools_str

    return {
        "kind": str(kind_bin),
        "istioctl": str(istioctl_bin),
        "kubectl": str(kubectl_bin),
    }


def _extract_kubectl_from_kind_node(kind_node_ref: str, tools_dir: Path, *, runner: CommandRunner) -> Path:
    created = _run_checked(["docker", "create", kind_node_ref], runner=runner, step="docker create kind_node")
    cid = created.stdout.strip()
    kubectl_bin = tools_dir / "kubectl"
    try:
        _run_checked(
            ["docker", "cp", f"{cid}:/usr/bin/kubectl", str(kubectl_bin)],
            runner=runner,
            step="docker cp kubectl",
        )
        kubectl_bin.chmod(0o755)
    finally:
        runner(["docker", "rm", "-f", cid], capture_output=True, text=True, check=False)
    return kubectl_bin


def _pull_and_load_mirror_images(
    pins: dict[str, PreviewImagePin],
    *,
    cluster_name: str,
    kind_bin: str,
    include_observability: bool,
    runner: CommandRunner,
) -> None:
    keys = list(CORE_IMAGE_KEYS) + (list(OBSERVABILITY_IMAGE_KEYS) if include_observability else [])
    with tempfile.TemporaryDirectory(prefix="mvc-img-load-") as tmp:
        archive = Path(tmp) / "image.tar"
        for key in keys:
            pin = pins[key]
            _run_checked(["docker", "pull", pin.mirror_digest_ref], runner=runner, step=f"docker pull {key}")
            if not pin.load_as:
                continue
            _run_checked(
                ["docker", "tag", pin.mirror_digest_ref, pin.load_as],
                runner=runner,
                step=f"docker tag {key}",
            )
            _run_checked(
                ["docker", "save", "--platform", "linux/amd64", pin.load_as, "-o", str(archive)],
                runner=runner,
                step=f"docker save {key}",
            )
            _run_checked(
                [kind_bin, "load", "image-archive", "--name", cluster_name, str(archive)],
                runner=runner,
                step=f"kind load {key}",
            )
            archive.unlink(missing_ok=True)


def _load_local_images(refs: list[str], *, cluster_name: str, kind_bin: str, runner: CommandRunner) -> None:
    """Copy images from the local Docker daemon (e.g. built earlier in the same CI job) into the kind node."""
    for ref in refs:
        _run_checked(
            [kind_bin, "load", "docker-image", "--name", cluster_name, ref],
            runner=runner,
            step=f"kind load local image {ref}",
        )


def _install_istio_and_infra(
    *,
    istioctl_bin: str,
    kubectl_bin: str,
    include_observability: bool,
    runner: CommandRunner,
) -> None:
    with tempfile.TemporaryDirectory(prefix="mvc-infra-tpl-") as tmp:
        manifests_dir = Path(tmp) / "manifests"
        copy_templates_tree("manifests", manifests_dir)
        operator_file = manifests_dir / "istio-operator.yaml"
        # Ambient waypoints are Gateway API Gateways: install the pinned CRDs before istiod.
        gateway_api_file = Path(tmp) / "gateway-api-crds.yaml"
        gateway_api_file.write_text(yaml.safe_dump_all(gateway_api_crds(), sort_keys=False), encoding="utf-8")
        _run_checked(
            [kubectl_bin, "apply", "--server-side", "-f", str(gateway_api_file)],
            runner=runner,
            step="apply Gateway API CRDs",
        )
        _run_checked(
            [
                kubectl_bin,
                "wait",
                "--for=condition=Established",
                "crd/gateways.gateway.networking.k8s.io",
                "--timeout=60s",
            ],
            runner=runner,
            step="wait for Gateway API CRDs",
        )
        _run_checked(
            [istioctl_bin, "install", "-y", "--verify", "-f", str(operator_file)],
            runner=runner,
            step="istioctl install",
        )
        _run_checked(
            [kubectl_bin, "-n", "istio-system", "rollout", "status", "deployment/istiod", "--timeout=180s"],
            runner=runner,
            step="wait for istiod",
        )
        infra_dir = manifests_dir / "infra"
        if include_observability:
            _run_checked([kubectl_bin, "apply", "-k", str(infra_dir)], runner=runner, step="apply full mvc-infra")
        else:
            for filename in CORE_INFRA_FILES:
                _run_checked(
                    [kubectl_bin, "apply", "-f", str(infra_dir / filename)],
                    runner=runner,
                    step=f"apply {filename}",
                )
        _run_checked(
            [kubectl_bin, "-n", "mvc", "rollout", "status", "daemonset/mvc-ingressgateway", "--timeout=180s"],
            runner=runner,
            step="wait for mvc-ingressgateway",
        )


def _wait_for_namespace_rollouts(
    *,
    kubectl_bin: str,
    namespaces: list[str],
    wait_timeout: str,
    runner: CommandRunner,
) -> None:
    """Best-effort rollout wait so pods reach Ready or surface real failure reasons."""
    for ns in namespaces:
        res = runner(
            [kubectl_bin, "-n", ns, "get", "deployments,statefulsets,daemonsets", "-o", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            continue
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError:
            continue
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").lower()
            name = str((item.get("metadata") or {}).get("name") or "")
            if kind and name:
                runner(
                    [kubectl_bin, "-n", ns, "rollout", "status", f"{kind}/{name}", f"--timeout={wait_timeout}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )


def run_preview(
    manifests_path: Path,
    *,
    workload_namespaces: list[str] | None = None,
    probes: list[ProbeTarget] | None = None,
    include_observability: bool = False,
    wait_timeout: str = DEFAULT_WAIT_TIMEOUT,
    keep_cluster: bool = False,
    cluster_name: str = DEFAULT_CLUSTER_NAME,
    tools_dir: Path | None = None,
    load_images: list[str] | None = None,
    runner: CommandRunner = subprocess.run,
) -> ClusterStatus:
    """Spin up an ephemeral kind+Istio cluster, deploy `manifests_path`, and collect Cloud Status."""
    validated_name = validate_cluster_name(cluster_name)
    validated_timeout = validate_wait_timeout(wait_timeout)
    local_images = parse_load_images(load_images)
    pins = load_preview_images()
    kind_node_ref = pins["kind_node"].mirror_digest_ref

    effective_tools_dir = tools_dir or (Path(tempfile.gettempdir()) / "mvc-preview-tools")
    tools = ensure_preview_tools(effective_tools_dir, kind_node_ref=kind_node_ref, runner=runner)

    # Validate bundled templates exist and validate downstream manifests fast before creating kind.
    get_templates_root()
    validation = validate_manifests(
        manifests_path,
        require_istioctl=True,
        runner=runner,
        istioctl_bin=tools["istioctl"],
    )
    if not validation.ok:
        return ClusterStatus(ok=False, errors=validation.errors)

    rendered_yaml, render_err = render_target_yaml(manifests_path, runner=runner)
    if render_err or rendered_yaml is None:
        return ClusterStatus(ok=False, errors=[render_err or "Failed to render manifests"])

    target_namespaces = parse_namespace_filter(workload_namespaces) or detect_workload_namespaces(rendered_yaml)
    cluster_created = False
    try:
        with tempfile.TemporaryDirectory(prefix="mvc-preview-") as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "kind-config.yaml"
            _write_private_file(cfg_file, _KIND_CLUSTER_CONFIG)
            _run_checked(
                [
                    tools["kind"],
                    "create",
                    "cluster",
                    "--name",
                    validated_name,
                    "--image",
                    kind_node_ref,
                    "--config",
                    str(cfg_file),
                    "--wait",
                    "120s",
                ],
                runner=runner,
                step="kind create cluster",
            )
            cluster_created = True

            _pull_and_load_mirror_images(
                pins,
                cluster_name=validated_name,
                kind_bin=tools["kind"],
                include_observability=include_observability,
                runner=runner,
            )
            _load_local_images(local_images, cluster_name=validated_name, kind_bin=tools["kind"], runner=runner)
            _install_istio_and_infra(
                istioctl_bin=tools["istioctl"],
                kubectl_bin=tools["kubectl"],
                include_observability=include_observability,
                runner=runner,
            )

            app_file = tmp_path / "rendered-app.yaml"
            _write_private_file(app_file, rendered_yaml)
            _run_checked(
                [tools["kubectl"], "apply", "-f", str(app_file)],
                runner=runner,
                step="kubectl apply service manifests",
            )

        _wait_for_namespace_rollouts(
            kubectl_bin=tools["kubectl"],
            namespaces=target_namespaces,
            wait_timeout=validated_timeout,
            runner=runner,
        )
        return collect_cluster_status(
            workload_namespaces=target_namespaces,
            analyze=True,
            allow_missing_flux=True,
            probes=probes,
            runner=runner,
            istioctl_bin=tools["istioctl"],
        )
    finally:
        if cluster_created and not keep_cluster:
            runner(
                [tools["kind"], "delete", "cluster", "--name", validated_name],
                capture_output=True,
                text=True,
                check=False,
            )
