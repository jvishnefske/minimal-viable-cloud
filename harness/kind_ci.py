"""Pure helpers for kind CI image lockfiles, GHCR Flux GitOps rendering, and Istio validation."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.config import IAC_DIR, MANIFESTS_DIR, REPO_ROOT

IMAGES_LOCK_FILE = REPO_ROOT / "ci" / "images.lock"
GHCR_PREFIX = "ghcr.io/"
MESH_APPS = ("time-server", "time-interval-server", "time-interval-client")
# Ambient mesh: app pods carry no proxy; the xDS clients are the namespace waypoint (Envoy)
# and the per-node ztunnel in istio-system.
WAYPOINT = "waypoint"
MESH_PROXIES = (WAYPOINT,)
ISTIO_PROXY = "istio-proxy"
AMBIENT_REDIRECTION_ANNOTATION = "ambient.istio.io/redirection"
CORE_XDS_SHORT_TYPES = {
    "type.googleapis.com/envoy.config.cluster.v3.Cluster": "CDS",
    "type.googleapis.com/envoy.config.listener.v3.Listener": "LDS",
    "type.googleapis.com/envoy.config.endpoint.v3.ClusterLoadAssignment": "EDS",
    "type.googleapis.com/envoy.config.route.v3.RouteConfiguration": "RDS",
}
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_REF_RE = re.compile(r"^[a-z0-9._/-]+:[a-zA-Z0-9._-]+$")


@dataclass(frozen=True)
class ImagePin:
    """One pinned third-party container image mirrored to GHCR."""

    key: str
    source: str
    digest: str
    mirror: str
    load_as: str

    @property
    def source_digest_ref(self) -> str:
        repo = self.source.rsplit(":", 1)[0]
        return f"{repo}@{self.digest}"

    @property
    def mirror_digest_ref(self) -> str:
        return f"{self.mirror}@{self.digest}"


def _require_str(table: dict[str, Any], field: str, where: str, *, allow_empty: bool = False) -> str:
    value = table.get(field)
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ValueError(f"{where}.{field} must be a non-empty string")
    return value


def parse_image_lock(data: dict[str, Any]) -> dict[str, ImagePin]:
    """Validate a parsed ci/images.lock document and return pinned images keyed by name."""
    images = data.get("images")
    if not isinstance(images, dict) or not images:
        raise ValueError("[images.<name>] tables are required")

    pins: dict[str, ImagePin] = {}
    for key, raw in images.items():
        where = f"images.{key}"
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be a table")
        source = _require_str(raw, "source", where)
        digest = _require_str(raw, "digest", where)
        mirror = _require_str(raw, "mirror", where)
        load_as = _require_str(raw, "load_as", where, allow_empty=True)
        if not _REF_RE.match(source):
            raise ValueError(f"{where}.source {source!r} must be a tagged image reference")
        if not _DIGEST_RE.match(digest):
            raise ValueError(f"{where}.digest {digest!r} must be a sha256 digest")
        if not mirror.startswith(GHCR_PREFIX) or not _REF_RE.match(mirror):
            raise ValueError(f"{where}.mirror {mirror!r} must be a tagged ghcr.io image reference")
        if load_as and not _REF_RE.match(load_as):
            raise ValueError(f"{where}.load_as {load_as!r} must be empty or a tagged image reference")
        pins[str(key)] = ImagePin(key=str(key), source=source, digest=digest, mirror=mirror, load_as=load_as)
    return pins


def load_image_lock(path: Path = IMAGES_LOCK_FILE) -> dict[str, ImagePin]:
    """Read and validate the pinned image lockfile."""
    with path.open("rb") as fh:
        return parse_image_lock(tomllib.load(fh))


def render_ghcr_flux_manifests(
    template_name: str,
    *,
    registry: str,
    repo: str,
    tag: str,
    secret_name: str | None = None,
) -> str:
    """Render iac/gitops/flux-<template_name>.yaml.tftpl for HTTPS GHCR OCI artifacts.

    Keeps the exact OCIRepository + Kustomization structure (including dependsOn on mvc-app)
    from iac/gitops while switching the OCIRepository from insecure airgap HTTP to TLS GHCR.
    """
    tpl_path = IAC_DIR / "gitops" / f"flux-{template_name}.yaml.tftpl"
    import yaml

    rendered = (
        tpl_path.read_text(encoding="utf-8")
        .replace("${oci_registry}", registry)
        .replace("${oci_repo}", repo)
        .replace("${oci_tag}", tag)
    )
    docs = [doc for doc in yaml.safe_load_all(rendered) if doc]
    for doc in docs:
        if doc.get("kind") == "OCIRepository":
            spec = doc.setdefault("spec", {})
            spec["insecure"] = False
            if secret_name:
                spec["secretRef"] = {"name": secret_name}
    return yaml.safe_dump_all(docs, sort_keys=False)


def extract_mesh_config_yaml(operator_path: Path | None = None) -> str:
    """Return spec.meshConfig from manifests/istio-operator.yaml as standalone YAML."""
    src = operator_path or (MANIFESTS_DIR / "istio-operator.yaml")
    import yaml

    operator = yaml.safe_load(src.read_text(encoding="utf-8"))
    mesh_cfg = operator.get("spec", {}).get("meshConfig")
    if not isinstance(mesh_cfg, dict) or not mesh_cfg:
        raise ValueError(f"{src} is missing spec.meshConfig")
    return yaml.safe_dump(mesh_cfg, sort_keys=False)


def assert_mesh_pods_ambient(pods: list[dict[str, Any]], apps: tuple[str, ...] = MESH_APPS) -> None:
    """Assert every active pod of each app is in the ambient mesh: redirected by istio-cni, no sidecar, all ready.

    istio-cni sets ``ambient.istio.io/redirection: enabled`` once it has plumbed the pod's traffic
    into ztunnel; without it STRICT mTLS would reject the pod's connections.
    """
    for app in apps:
        matching = [
            pod
            for pod in pods
            if pod.get("metadata", {}).get("labels", {}).get("app") == app
            and pod.get("metadata", {}).get("deletionTimestamp") is None
        ]
        assert matching, f"No active pod found with label app={app} in namespace mvc"
        for pod in matching:
            name = pod.get("metadata", {}).get("name", app)
            annotations = pod.get("metadata", {}).get("annotations") or {}
            assert annotations.get(AMBIENT_REDIRECTION_ANNOTATION) == "enabled", (
                f"{name} is not captured by ztunnel ({AMBIENT_REDIRECTION_ANNOTATION}={annotations.get(AMBIENT_REDIRECTION_ANNOTATION)!r})"
            )
            status = pod.get("status", {})
            statuses = [*status.get("containerStatuses", []), *status.get("initContainerStatuses", [])]
            assert ISTIO_PROXY not in {s.get("name") for s in statuses}, f"{name} still has an istio-proxy sidecar"
            running = status.get("containerStatuses", [])
            assert running and all(s.get("ready") is True for s in running), f"{name} containers not ready: {running}"


def _decode_json_stream(raw: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    objs: list[dict[str, Any]] = []
    idx = 0
    length = len(raw)
    while idx < length:
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, end = decoder.raw_decode(raw, idx)
        if isinstance(obj, dict):
            objs.append(obj)
        idx = end
    return objs


def _parse_proxy_resource(resource: Any) -> tuple[str, dict[str, str]] | None:
    if not isinstance(resource, dict):
        return None
    proxy_id = str(resource.get("node", {}).get("id", ""))
    if not proxy_id:
        return None
    statuses: dict[str, str] = {}
    for cfg in resource.get("genericXdsConfigs") or []:
        if not isinstance(cfg, dict):
            continue
        type_url = str(cfg.get("typeUrl", ""))
        short = CORE_XDS_SHORT_TYPES.get(type_url, type_url.rsplit(".", 1)[-1])
        statuses[short] = str(cfg.get("configStatus", "UNKNOWN"))
    return proxy_id, statuses


def parse_proxy_status_json(raw: str) -> dict[str, dict[str, str]]:
    """Parse `istioctl proxy-status -o json` into {proxy_id: {short_type: configStatus}}."""
    proxies: dict[str, dict[str, str]] = {}
    for response in _decode_json_stream(raw):
        for resource in response.get("resources") or []:
            parsed = _parse_proxy_resource(resource)
            if parsed is not None:
                proxy_id, statuses = parsed
                proxies[proxy_id] = statuses
    return proxies


def assert_istio_version_synced(
    raw_json: str,
    *,
    namespace: str = "mvc",
    expected_apps: tuple[str, ...] = MESH_PROXIES,
) -> str:
    """Assert control plane and expected data-plane proxies match the istioctl client version."""
    payload = json.loads(raw_json)
    client_ver = str((payload.get("clientVersion") or {}).get("version", "")).strip()
    assert client_ver, f"Missing clientVersion.version in istioctl version output: {raw_json!r}"

    mesh_entries = payload.get("meshVersion") or []
    assert mesh_entries, f"No control-plane components reported by istioctl version: {raw_json!r}"
    for entry in mesh_entries:
        comp_ver = str((entry.get("Info") or {}).get("version", "")).strip()
        assert comp_ver == client_ver, f"Control-plane version mismatch: {entry} != {client_ver}"

    dp_entries = payload.get("dataPlaneVersion") or []
    dp_by_id = {
        str(entry.get("ID", "")): str(entry.get("IstioVersion", "")).strip()
        for entry in dp_entries
        if isinstance(entry, dict) and entry.get("ID")
    }
    suffix = f".{namespace}"
    for app in expected_apps:
        matches = [pid for pid in dp_by_id if pid.startswith(f"{app}-") and pid.endswith(suffix)]
        assert matches, f"Missing dataPlaneVersion entry for {app} in {namespace}; found={sorted(dp_by_id)}"
        for pid in matches:
            assert dp_by_id[pid] == client_ver, f"Data-plane version mismatch on {pid}: {dp_by_id[pid]} != {client_ver}"
    return client_ver


def assert_proxies_synced(
    raw_json: str,
    *,
    namespace: str = "mvc",
    expected_apps: tuple[str, ...] = MESH_PROXIES,
) -> dict[str, dict[str, str]]:
    """Assert every expected app in `namespace` is connected to istiod with all xDS configs SYNCED."""
    proxies = parse_proxy_status_json(raw_json)
    assert proxies, f"No proxies reported by istioctl proxy-status: {raw_json!r}"

    bad: list[str] = []
    for proxy_id, xds in proxies.items():
        for xds_type, status in xds.items():
            if status in ("STALE", "NOT_SENT"):
                bad.append(f"{proxy_id} {xds_type}={status}")
    assert not bad, f"Unhealthy proxy xDS states: {', '.join(bad)}"

    suffix = f".{namespace}"
    for app in expected_apps:
        matches = [pid for pid in proxies if pid.startswith(f"{app}-") and pid.endswith(suffix)]
        assert matches, f"Missing proxy-status entry for {app} in {namespace}; found={sorted(proxies)}"
        for pid in matches:
            xds = proxies[pid]
            for core_type in ("CDS", "LDS", "EDS"):
                assert xds.get(core_type) == "SYNCED", f"Proxy {pid} {core_type} not SYNCED: {xds}"
    return proxies


def _cli(argv: list[str]) -> int:
    if not argv or argv[0] not in ("mirror-entries", "kind-node", "kind-load-entries", "mesh-config"):
        print(
            "usage: python3 -m harness.kind_ci <mirror-entries|kind-node|kind-load-entries|mesh-config>",
            file=sys.stderr,
        )
        return 2
    cmd = argv[0]
    if cmd == "mesh-config":
        sys.stdout.write(extract_mesh_config_yaml())
        return 0
    pins = load_image_lock()
    if cmd == "kind-node":
        print(pins["kind_node"].mirror_digest_ref)
        return 0
    if cmd == "mirror-entries":
        for pin in pins.values():
            print(f"{pin.source_digest_ref}\t{pin.mirror}")
        return 0
    for pin in pins.values():
        if pin.load_as:
            print(f"{pin.mirror_digest_ref}\t{pin.load_as}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
