"""Live cluster discovery, mesh/workload inspection, HTTP probes, and Markdown reporting for `mvc status`."""

from __future__ import annotations

import http.client
import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field

DEFAULT_INGRESS_NAMESPACE = "mvc"
DEFAULT_FLUX_NAMESPACE = "flux-system"
DEFAULT_FLUX_POLL_INTERVAL = 2.0
INGRESS_LABEL_SELECTOR = "istio=ingressgateway"
CLOUD_STATUS_MARKER = "<!-- mvc-cloud-status -->"
DEFAULT_STATUS_TITLE = "MVC Cloud Status"

_DURATION_SECONDS_RE = re.compile(r"^(\d+)([smh])$")
_DURATION_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0}

SYSTEM_NAMESPACES = frozenset(
    {
        "kube-system",
        "kube-public",
        "kube-node-lease",
        "local-path-storage",
        "istio-system",
        "flux-system",
    }
)

_MISSING_CRD_PHRASE = "the server doesn't have a resource type"
_ISTIO_SYSTEM = "istio-system"
_ISTIO_PROXY = "istio-proxy"
_AMBIENT_REDIRECTION = "ambient.istio.io/redirection"
_METADATA = "metadata"
_NAMESPACE = "namespace"
_STATUS = "status"
_CONDITIONS = "conditions"
_ITEMS = "items"
_OWNED_BY_CONTROLLER_KINDS = frozenset({"ReplicaSet", "StatefulSet", "DaemonSet", "Job"})

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
ProbeTarget = tuple[str, str, str]


class IngressEndpoint(BaseModel):
    """Discovered Istio ingress gateway Service and reachable endpoint."""

    namespace: str
    service: str
    service_type: str
    port: int
    node_port: int | None = None
    addresses: list[str] = Field(default_factory=list)
    address: str | None = None
    reachable_port: int | None = None
    url: str | None = None


class FluxResourceStatus(BaseModel):
    """Readiness summary of a Flux OCIRepository or Kustomization."""

    kind: str
    name: str
    namespace: str
    ready: bool
    message: str = ""


class WorkloadStatus(BaseModel):
    """Readiness and Istio mesh membership for a Deployment, StatefulSet, or standalone Pod."""

    namespace: str
    name: str
    kind: str
    ready_replicas: int
    desired_replicas: int
    ready: bool
    # "ambient" (ztunnel-captured), "sidecar" (istio-proxy container), or "" (not in the mesh).
    istio_mesh: str
    message: str = ""


class VirtualServiceSummary(BaseModel):
    """Summary of an Istio VirtualService route."""

    namespace: str
    name: str
    hosts: list[str] = Field(default_factory=list)
    gateways: list[str] = Field(default_factory=list)


class MeshStatus(BaseModel):
    """Istio service mesh configuration and live analysis summary."""

    mtls_mode: str | None = None
    gateways: list[str] = Field(default_factory=list)
    virtual_services: list[VirtualServiceSummary] = Field(default_factory=list)
    analyze_ok: bool | None = None
    analyze_detail: str = ""


class RouteProbeResult(BaseModel):
    """HTTP route probe result sent through the discovered Istio ingress."""

    name: str
    host: str
    path: str = "/"
    status_code: int | None = None
    ok: bool
    detail: str = ""


class ClusterStatus(BaseModel):
    """Structured output for `mvc status --json`."""

    ok: bool
    nodes: list[str] = Field(default_factory=list)
    ingress: IngressEndpoint | None = None
    flux: list[FluxResourceStatus] = Field(default_factory=list)
    workloads: list[WorkloadStatus] = Field(default_factory=list)
    mesh: MeshStatus = Field(default_factory=MeshStatus)
    probes: list[RouteProbeResult] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


def _is_missing_crd_error(detail: str) -> bool:
    return _MISSING_CRD_PHRASE in detail.lower()


def _kubectl_cmd(args: list[str], *, kubeconfig: Path | None) -> list[str]:
    cmd = ["kubectl"]
    if kubeconfig is not None:
        cmd.extend(["--kubeconfig", str(kubeconfig)])
    cmd.extend(args)
    return cmd


def _run_kubectl_json(
    args: list[str],
    *,
    kubeconfig: Path | None,
    runner: CommandRunner,
) -> tuple[dict[str, Any] | None, str | None]:
    cmd = _kubectl_cmd([*args, "-o", "json"], kubeconfig=kubeconfig)
    result = runner(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
        return None, f"`{' '.join(cmd)}` failed: {detail}"
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return None, f"`{' '.join(cmd)}` returned invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"`{' '.join(cmd)}` returned unexpected JSON payload"
    return data, None


def _is_ready_condition(conditions: Any) -> tuple[bool, str]:
    if not isinstance(conditions, list):
        return False, ""
    for cond in conditions:
        if isinstance(cond, dict) and cond.get("type") == "Ready":
            return cond.get(_STATUS) == "True", str(cond.get("message") or "")
    return False, ""


def extract_ready_node_ips(nodes_payload: dict[str, Any]) -> list[str]:
    """Return InternalIP (or fallback ExternalIP) of every Ready node."""
    ips: list[str] = []
    for item in nodes_payload.get(_ITEMS) or []:
        if not isinstance(item, dict):
            continue
        status = item.get(_STATUS) or {}
        ready, _ = _is_ready_condition(status.get(_CONDITIONS))
        if not ready:
            continue
        addr_map = {
            entry.get("type"): entry.get("address")
            for entry in (status.get("addresses") or [])
            if isinstance(entry, dict) and entry.get("address")
        }
        ip = addr_map.get("InternalIP") or addr_map.get("ExternalIP")
        if isinstance(ip, str) and ip:
            ips.append(ip)
    return ips


def _pick_http_port(ports: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not ports:
        return None
    for port in ports:
        if port.get("port") == 80:
            return port
    for port in ports:
        name = str(port.get("name") or "")
        if name.startswith("http"):
            return port
    return ports[0]


def _pick_ingress_service(items: list[dict[str, Any]], preferred_namespace: str) -> dict[str, Any] | None:
    valid = [item for item in items if isinstance(item, dict)]
    if not valid:
        return None

    def _rank(svc: dict[str, Any]) -> tuple[int, str, str]:
        meta = svc.get(_METADATA) or {}
        ns = str(meta.get(_NAMESPACE) or "")
        name = str(meta.get("name") or "")
        if ns == preferred_namespace:
            return (0, ns, name)
        if ns == _ISTIO_SYSTEM:
            return (1, ns, name)
        return (2, ns, name)

    return min(valid, key=_rank)


def _format_endpoint_url(address: str | None, port: int | None) -> str | None:
    if not address or not port:
        return None
    scheme = "https" if port == 443 else "http"
    default_port = 443 if scheme == "https" else 80
    netloc = address if port == default_port else f"{address}:{port}"
    return urlunsplit((scheme, netloc, "", "", ""))


def _loadbalancer_addresses(svc: dict[str, Any]) -> list[str]:
    entries = ((svc.get(_STATUS) or {}).get("loadBalancer") or {}).get("ingress") or []
    return [
        str(entry.get("ip") or entry.get("hostname"))
        for entry in entries
        if isinstance(entry, dict) and (entry.get("ip") or entry.get("hostname"))
    ]


def _resolve_ingress_addresses(
    svc: dict[str, Any],
    spec: dict[str, Any],
    *,
    svc_type: str,
    port_num: int,
    node_port: int | None,
    ready_node_ips: list[str],
) -> tuple[list[str], int | None]:
    lb_addrs = _loadbalancer_addresses(svc) if svc_type == "LoadBalancer" else []
    if lb_addrs:
        return lb_addrs, port_num
    if node_port is not None:
        return list(ready_node_ips), node_port
    cluster_ip = spec.get("clusterIP")
    addrs = [cluster_ip] if isinstance(cluster_ip, str) and cluster_ip not in ("", "None") else []
    return addrs, port_num


def extract_ingress_endpoint(
    services_payload: dict[str, Any],
    *,
    ready_node_ips: list[str],
    preferred_namespace: str = DEFAULT_INGRESS_NAMESPACE,
) -> IngressEndpoint | None:
    """Resolve the primary Istio ingress Service and its reachable address/port."""
    svc = _pick_ingress_service(services_payload.get(_ITEMS) or [], preferred_namespace)
    if svc is None:
        return None

    meta = svc.get(_METADATA) or {}
    spec = svc.get("spec") or {}
    ports = [p for p in (spec.get("ports") or []) if isinstance(p, dict)]
    http_port = _pick_http_port(ports)
    if http_port is None or not isinstance(http_port.get("port"), int):
        return None

    svc_type = str(spec.get("type") or "ClusterIP")
    port_num: int = http_port["port"]
    node_port = http_port.get("nodePort") if isinstance(http_port.get("nodePort"), int) else None
    addresses, reachable_port = _resolve_ingress_addresses(
        svc,
        spec,
        svc_type=svc_type,
        port_num=port_num,
        node_port=node_port,
        ready_node_ips=ready_node_ips,
    )
    primary_addr = addresses[0] if addresses else None
    return IngressEndpoint(
        namespace=str(meta.get(_NAMESPACE) or ""),
        service=str(meta.get("name") or ""),
        service_type=svc_type,
        port=port_num,
        node_port=node_port,
        addresses=addresses,
        address=primary_addr,
        reachable_port=reachable_port,
        url=_format_endpoint_url(primary_addr, reachable_port),
    )


def extract_flux_statuses(flux_payload: dict[str, Any]) -> list[FluxResourceStatus]:
    """Parse Flux OCIRepository and Kustomization readiness from a kubectl list payload."""
    results: list[FluxResourceStatus] = []
    for item in flux_payload.get(_ITEMS) or []:
        if not isinstance(item, dict):
            continue
        meta = item.get(_METADATA) or {}
        ready, message = _is_ready_condition((item.get(_STATUS) or {}).get(_CONDITIONS))
        results.append(
            FluxResourceStatus(
                kind=str(item.get("kind") or ""),
                name=str(meta.get("name") or ""),
                namespace=str(meta.get(_NAMESPACE) or ""),
                ready=ready,
                message=message,
            )
        )
    return results


def parse_duration_seconds(raw: str) -> float:
    """Parse a non-negative duration string like '0s', '90s', '3m', or '1h' into seconds."""
    cleaned = raw.strip()
    match = _DURATION_SECONDS_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid duration {raw!r}: expected e.g. '0s', '180s', or '3m'")
    return int(match.group(1)) * _DURATION_UNIT_SECONDS[match.group(2)]


def _condition_by_type(item: dict[str, Any], cond_type: str) -> dict[str, Any] | None:
    conditions = (item.get(_STATUS) or {}).get(_CONDITIONS)
    if not isinstance(conditions, list):
        return None
    for cond in conditions:
        if isinstance(cond, dict) and cond.get("type") == cond_type:
            return cond
    return None


def _kustomization_deps(item: dict[str, Any]) -> list[tuple[str, str]]:
    default_ns = str((item.get(_METADATA) or {}).get(_NAMESPACE) or "")
    deps: list[tuple[str, str]] = []
    for entry in (item.get("spec") or {}).get("dependsOn") or []:
        if isinstance(entry, dict) and entry.get("name"):
            dep_ns = str(entry.get(_NAMESPACE) or default_ns)
            deps.append((dep_ns, str(entry["name"])))
    return deps


def _kustomization_transient_state(item: dict[str, Any]) -> str:
    ready_cond = _condition_by_type(item, "Ready")
    if ready_cond and ready_cond.get(_STATUS) == "True":
        return "ready"
    stalled = _condition_by_type(item, "Stalled")
    is_stalled = bool(stalled and stalled.get(_STATUS) == "True")
    if ready_cond and not is_stalled:
        status = ready_cond.get(_STATUS)
        reason = str(ready_cond.get("reason") or "")
        if status == "Unknown" and reason == "Progressing":
            return "transient"
        if status == "False" and reason == "DependencyNotReady":
            return "dependency"
    return "failed"


def _is_transient_kustomization(
    key: tuple[str, str],
    by_key: dict[tuple[str, str], dict[str, Any]],
    visiting: set[tuple[str, str]],
    memo: dict[tuple[str, str], bool],
) -> bool:
    if key in memo:
        return memo[key]
    if key in visiting or key not in by_key:
        return False

    state = _kustomization_transient_state(by_key[key])
    if state in ("ready", "transient"):
        memo[key] = True
        return True
    if state != "dependency":
        memo[key] = False
        return False

    deps = _kustomization_deps(by_key[key])
    if not deps:
        memo[key] = False
        return False
    visiting.add(key)
    ok = all(_is_transient_kustomization(dep, by_key, visiting, memo) for dep in deps)
    visiting.remove(key)
    memo[key] = ok
    return ok


def is_flux_transiently_settling(flux_payload: dict[str, Any]) -> bool:
    """Return True only when every non-ready Flux resource is a Kustomization transiently
    reconciling (`Ready=Unknown/Progressing`) or waiting on a dependency retry
    (`Ready=False/DependencyNotReady`) whose dependencies exist and are healthy or transient.

    Any real failure (`ReconciliationFailed`, `HealthCheckFailed`, `Stalled`, missing/cyclic
    dependency, or non-ready `OCIRepository`) returns False immediately so callers do not wait.
    """
    items = [item for item in (flux_payload.get(_ITEMS) or []) if isinstance(item, dict)]
    ks_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for item in items:
        if item.get("kind") == "Kustomization":
            meta = item.get(_METADATA) or {}
            ks_by_key[(str(meta.get(_NAMESPACE) or ""), str(meta.get("name") or ""))] = item

    has_not_ready = False
    memo: dict[tuple[str, str], bool] = {}
    for item in items:
        ready, _ = _is_ready_condition((item.get(_STATUS) or {}).get(_CONDITIONS))
        if ready:
            continue
        has_not_ready = True
        if item.get("kind") != "Kustomization":
            return False
        meta = item.get(_METADATA) or {}
        key = (str(meta.get(_NAMESPACE) or ""), str(meta.get("name") or ""))
        if not _is_transient_kustomization(key, ks_by_key, set(), memo):
            return False
    return has_not_ready


def parse_namespace_filter(raw_values: list[str] | None) -> list[str]:
    """Split comma-separated/repeatable namespace options into a deduplicated ordered list."""
    if not raw_values:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for entry in raw_values:
        for part in entry.split(","):
            ns = part.strip()
            if ns and ns not in seen:
                seen.add(ns)
                result.append(ns)
    return result


def _pod_mesh_mode(pod: dict[str, Any]) -> str:
    """Return ambient (ztunnel-captured), sidecar (istio-proxy container) or an empty string."""
    annotations = (pod.get(_METADATA) or {}).get("annotations") or {}
    if annotations.get(_AMBIENT_REDIRECTION) == "enabled":
        return "ambient"
    status = pod.get(_STATUS) or {}
    spec = pod.get("spec") or {}
    groups = (
        status.get("containerStatuses") or [],
        status.get("initContainerStatuses") or [],
        spec.get("containers") or [],
        spec.get("initContainers") or [],
    )
    has_proxy = any(isinstance(c, dict) and c.get("name") == _ISTIO_PROXY for group in groups for c in group)
    return "sidecar" if has_proxy else ""


def _container_issue(statuses: Any) -> str:
    if not isinstance(statuses, list):
        return ""
    for entry in statuses:
        if not isinstance(entry, dict):
            continue
        state = entry.get("state") or {}
        waiting = state.get("waiting")
        if isinstance(waiting, dict) and waiting.get("reason"):
            reason = str(waiting["reason"])
            msg = str(waiting.get("message") or "").strip()
            return f"{reason}: {msg}" if msg else reason
        terminated = state.get("terminated")
        if isinstance(terminated, dict) and terminated.get("exitCode") not in (None, 0):
            return str(terminated.get("reason") or f"ExitCode {terminated.get('exitCode')}")
    return ""


def _pod_failure_message(pod: dict[str, Any]) -> str:
    status = pod.get(_STATUS) or {}
    for key in ("initContainerStatuses", "containerStatuses"):
        issue = _container_issue(status.get(key))
        if issue:
            return issue
    for cond in status.get(_CONDITIONS) or []:
        if isinstance(cond, dict) and cond.get(_STATUS) == "False" and cond.get("reason"):
            reason = str(cond["reason"])
            msg = str(cond.get("message") or "").strip()
            return f"{reason}: {msg}" if msg else reason
    phase = str(status.get("phase") or "")
    return phase if phase in ("Pending", "Failed", "Unknown") else ""


def _pod_matches_labels(pod: dict[str, Any], match_labels: dict[str, Any]) -> bool:
    if not match_labels:
        return False
    pod_labels = (pod.get(_METADATA) or {}).get("labels") or {}
    return all(pod_labels.get(k) == v for k, v in match_labels.items())


def _is_namespace_selected(namespace: str, selected: set[str]) -> bool:
    if selected:
        return namespace in selected
    return bool(namespace) and namespace not in SYSTEM_NAMESPACES


def _is_standalone_pod(pod: dict[str, Any]) -> bool:
    owners = (pod.get(_METADATA) or {}).get("ownerReferences") or []
    return not any(isinstance(o, dict) and o.get("kind") in _OWNED_BY_CONTROLLER_KINDS for o in owners)


def _build_controller_workload(item: dict[str, Any], ns_pods: list[dict[str, Any]]) -> tuple[WorkloadStatus, set[str]]:
    meta = item.get(_METADATA) or {}
    spec = item.get("spec") or {}
    status = item.get(_STATUS) or {}
    ns = str(meta.get(_NAMESPACE) or "")
    name = str(meta.get("name") or "")
    kind = str(item.get("kind") or "Deployment")
    if kind == "DaemonSet":
        desired = int(status.get("desiredNumberScheduled") or 0)
        ready_replicas = int(status.get("numberReady") or 0)
    else:
        raw_replicas = spec.get("replicas")
        desired = int(raw_replicas) if isinstance(raw_replicas, int) else 1
        ready_replicas = int(status.get("readyReplicas") or 0)
    ready = ready_replicas >= desired

    match_labels = (spec.get("selector") or {}).get("matchLabels") or {}
    matched = [p for p in ns_pods if _pod_matches_labels(p, match_labels)]
    matched_names = {str((p.get(_METADATA) or {}).get("name") or "") for p in matched}
    mesh_modes = sorted({mode for p in matched if (mode := _pod_mesh_mode(p))})

    message = ""
    if not ready:
        issues = [msg for p in matched if (msg := _pod_failure_message(p))]
        message = issues[0] if issues else f"{ready_replicas}/{desired} replicas ready"

    return (
        WorkloadStatus(
            namespace=ns,
            name=name,
            kind=kind,
            ready_replicas=ready_replicas,
            desired_replicas=desired,
            ready=ready,
            istio_mesh="+".join(mesh_modes),
            message=message,
        ),
        matched_names,
    )


def extract_workloads(
    controllers_payload: dict[str, Any] | None,
    pods_payload: dict[str, Any] | None,
    *,
    namespaces: list[str] | None = None,
) -> list[WorkloadStatus]:
    """Build WorkloadStatus records for Deployments, StatefulSets, and standalone Pods."""
    selected = set(namespaces or [])
    pods_by_ns: dict[str, list[dict[str, Any]]] = {}
    for pod in (pods_payload or {}).get(_ITEMS) or []:
        if not isinstance(pod, dict):
            continue
        meta = pod.get(_METADATA) or {}
        ns = str(meta.get(_NAMESPACE) or "")
        if meta.get("deletionTimestamp") or not _is_namespace_selected(ns, selected):
            continue
        pods_by_ns.setdefault(ns, []).append(pod)

    workloads: list[WorkloadStatus] = []
    claimed_pods: set[tuple[str, str]] = set()
    for item in (controllers_payload or {}).get(_ITEMS) or []:
        if not isinstance(item, dict):
            continue
        ns = str((item.get(_METADATA) or {}).get(_NAMESPACE) or "")
        if not _is_namespace_selected(ns, selected):
            continue
        workload, matched_names = _build_controller_workload(item, pods_by_ns.get(ns, []))
        workloads.append(workload)
        for pod_name in matched_names:
            claimed_pods.add((ns, pod_name))

    for ns, pods in pods_by_ns.items():
        for pod in pods:
            pod_name = str((pod.get(_METADATA) or {}).get("name") or "")
            if (ns, pod_name) in claimed_pods or not _is_standalone_pod(pod):
                continue
            pod_ready, _ = _is_ready_condition((pod.get(_STATUS) or {}).get(_CONDITIONS))
            workloads.append(
                WorkloadStatus(
                    namespace=ns,
                    name=pod_name,
                    kind="Pod",
                    ready_replicas=1 if pod_ready else 0,
                    desired_replicas=1,
                    ready=pod_ready,
                    istio_mesh=_pod_mesh_mode(pod),
                    message="" if pod_ready else _pod_failure_message(pod),
                )
            )

    return sorted(workloads, key=lambda w: (w.namespace, w.kind, w.name))


def extract_mtls_mode(pa_payload: dict[str, Any] | None) -> str | None:
    """Extract the mesh-wide PeerAuthentication mTLS mode from `istio-system`."""
    items = [i for i in ((pa_payload or {}).get(_ITEMS) or []) if isinstance(i, dict)]
    if not items:
        return None
    preferred = ("mvc-strict-mtls", "default")
    for pref in preferred:
        for item in items:
            if (item.get(_METADATA) or {}).get("name") == pref:
                mode = ((item.get("spec") or {}).get("mtls") or {}).get("mode")
                if isinstance(mode, str) and mode:
                    return mode
    for item in items:
        mode = ((item.get("spec") or {}).get("mtls") or {}).get("mode")
        if isinstance(mode, str) and mode:
            return mode
    return None


def extract_gateways(gw_payload: dict[str, Any] | None) -> list[str]:
    """Return sorted `namespace/name` strings for Istio Gateways."""
    result: list[str] = []
    for item in (gw_payload or {}).get(_ITEMS) or []:
        if not isinstance(item, dict):
            continue
        meta = item.get(_METADATA) or {}
        ns = str(meta.get(_NAMESPACE) or "")
        name = str(meta.get("name") or "")
        if name:
            result.append(f"{ns}/{name}" if ns else name)
    return sorted(result)


def extract_virtual_services(vs_payload: dict[str, Any] | None) -> list[VirtualServiceSummary]:
    """Return sorted VirtualService summaries."""
    result: list[VirtualServiceSummary] = []
    for item in (vs_payload or {}).get(_ITEMS) or []:
        if not isinstance(item, dict):
            continue
        meta = item.get(_METADATA) or {}
        spec = item.get("spec") or {}
        result.append(
            VirtualServiceSummary(
                namespace=str(meta.get(_NAMESPACE) or ""),
                name=str(meta.get("name") or ""),
                hosts=[str(h) for h in (spec.get("hosts") or []) if h],
                gateways=[str(g) for g in (spec.get("gateways") or []) if g],
            )
        )
    return sorted(result, key=lambda v: (v.namespace, v.name))


def _run_live_istioctl_analyze(
    *,
    kubeconfig: Path | None,
    runner: CommandRunner,
    istioctl_bin: str | None = None,
) -> tuple[bool | None, str]:
    binary = istioctl_bin if istioctl_bin is not None else shutil.which("istioctl")
    if not binary:
        return None, "istioctl not found on PATH"
    cmd = [binary, "analyze", "--all-namespaces"]
    if kubeconfig is not None:
        cmd.extend(["--kubeconfig", str(kubeconfig)])
    result = runner(cmd, capture_output=True, text=True, check=False)
    output = (result.stderr or result.stdout or "").strip()
    if result.returncode == 0:
        return True, output or "No validation issues found"
    return False, output or f"exit code {result.returncode}"


def parse_probe_spec(raw: str, *, default_name: str | None = None) -> ProbeTarget:
    """Parse a host, host/path, or URL into `(name, host, path)` without relying on DNS."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Probe target cannot be empty")
    parsed = urlsplit(cleaned if "://" in cleaned else f"//{cleaned}")
    host = parsed.netloc.strip()
    if not host:
        raise ValueError(f"Could not determine host from probe target: {raw!r}")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    name = (default_name or host).strip()
    return name, host, path


def load_probe_file(path: Path) -> list[ProbeTarget]:
    """Load probe targets from a TSV/whitespace file (`name<TAB>url_or_host`)."""
    targets: list[ProbeTarget] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t") if "\t" in line else line.split()
        if len(parts) >= 2:
            targets.append(parse_probe_spec(parts[1], default_name=parts[0]))
        else:
            targets.append(parse_probe_spec(parts[0]))
    return targets


def run_route_probes(
    ingress: IngressEndpoint | None,
    targets: list[ProbeTarget],
    *,
    timeout: float = 10.0,
) -> list[RouteProbeResult]:
    """Probe each route through `ingress.address:ingress.reachable_port` sending `Host: <host>`."""
    results: list[RouteProbeResult] = []
    for name, host, path in targets:
        if ingress is None or not ingress.address or not ingress.reachable_port:
            results.append(
                RouteProbeResult(
                    name=name,
                    host=host,
                    path=path,
                    status_code=None,
                    ok=False,
                    detail="no reachable ingress endpoint",
                )
            )
            continue
        conn = http.client.HTTPConnection(ingress.address, ingress.reachable_port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"Host": host})
            resp = conn.getresponse()
            resp.read()
            ok = 200 <= resp.status < 400
            detail = f"HTTP {resp.status} {resp.reason}".strip()
            results.append(
                RouteProbeResult(
                    name=name,
                    host=host,
                    path=path,
                    status_code=resp.status,
                    ok=ok,
                    detail=detail,
                )
            )
        except (OSError, http.client.HTTPException) as exc:
            results.append(
                RouteProbeResult(
                    name=name,
                    host=host,
                    path=path,
                    status_code=None,
                    ok=False,
                    detail=str(exc),
                )
            )
        finally:
            conn.close()
    return results


def _collect_mesh_status(
    *,
    kubeconfig: Path | None,
    runner: CommandRunner,
    analyze: bool,
    istioctl_bin: str | None,
) -> MeshStatus:
    pa_data, _ = _run_kubectl_json(
        ["get", "peerauthentication", "-n", _ISTIO_SYSTEM],
        kubeconfig=kubeconfig,
        runner=runner,
    )
    gw_data, _ = _run_kubectl_json(["get", "gateway", "-A"], kubeconfig=kubeconfig, runner=runner)
    vs_data, _ = _run_kubectl_json(["get", "virtualservice", "-A"], kubeconfig=kubeconfig, runner=runner)

    analyze_ok: bool | None = None
    analyze_detail = ""
    if analyze:
        analyze_ok, analyze_detail = _run_live_istioctl_analyze(
            kubeconfig=kubeconfig,
            runner=runner,
            istioctl_bin=istioctl_bin,
        )

    return MeshStatus(
        mtls_mode=extract_mtls_mode(pa_data),
        gateways=extract_gateways(gw_data),
        virtual_services=extract_virtual_services(vs_data),
        analyze_ok=analyze_ok,
        analyze_detail=analyze_detail,
    )


def _collect_workloads(
    *,
    kubeconfig: Path | None,
    runner: CommandRunner,
    workload_namespaces: list[str],
    errors: list[str],
) -> list[WorkloadStatus]:
    ctrl_data, ctrl_err = _run_kubectl_json(
        ["get", "deployments,statefulsets,daemonsets", "-A"],
        kubeconfig=kubeconfig,
        runner=runner,
    )
    if ctrl_err and not _is_missing_crd_error(ctrl_err):
        errors.append(ctrl_err)

    pods_data, pods_err = _run_kubectl_json(["get", "pods", "-A"], kubeconfig=kubeconfig, runner=runner)
    if pods_err and not _is_missing_crd_error(pods_err):
        errors.append(pods_err)

    return extract_workloads(ctrl_data, pods_data, namespaces=workload_namespaces)


def _filter_selector_ingress_services(services_payload: dict[str, Any]) -> dict[str, Any]:
    matched = [
        item
        for item in (services_payload.get(_ITEMS) or [])
        if isinstance(item, dict) and ((item.get("spec") or {}).get("selector") or {}).get("istio") == "ingressgateway"
    ]
    return {_ITEMS: matched}


def _discover_ingress_endpoint(
    *,
    kubeconfig: Path | None,
    runner: CommandRunner,
    node_ips: list[str],
    preferred_namespace: str,
    errors: list[str],
) -> IngressEndpoint | None:
    svc_data, svc_err = _run_kubectl_json(
        ["get", "svc", "-A", "-l", INGRESS_LABEL_SELECTOR],
        kubeconfig=kubeconfig,
        runner=runner,
    )
    if svc_err:
        errors.append(svc_err)
        return None
    ingress = (
        extract_ingress_endpoint(svc_data, ready_node_ips=node_ips, preferred_namespace=preferred_namespace)
        if svc_data
        else None
    )
    if ingress is not None:
        return ingress

    all_svcs, all_err = _run_kubectl_json(["get", "svc", "-A"], kubeconfig=kubeconfig, runner=runner)
    if all_svcs is not None and not all_err:
        ingress = extract_ingress_endpoint(
            _filter_selector_ingress_services(all_svcs),
            ready_node_ips=node_ips,
            preferred_namespace=preferred_namespace,
        )
    if ingress is None:
        errors.append(f"No ingress Service found matching label or selector `{INGRESS_LABEL_SELECTOR}`")
    return ingress


def _collect_flux_statuses(
    *,
    kubeconfig: Path | None,
    flux_namespace: str,
    allow_missing_flux: bool,
    wait_timeout_s: float,
    poll_interval_s: float,
    runner: CommandRunner,
) -> tuple[list[FluxResourceStatus], str | None]:
    deadline = time.monotonic() + max(wait_timeout_s, 0.0)
    while True:
        flux_data, flux_err = _run_kubectl_json(
            ["get", "ocirepository,kustomization", "-n", flux_namespace],
            kubeconfig=kubeconfig,
            runner=runner,
        )
        if flux_err or flux_data is None:
            reported = flux_err if flux_err and not (allow_missing_flux or _is_missing_crd_error(flux_err)) else None
            return [], reported
        flux_items = extract_flux_statuses(flux_data)
        if wait_timeout_s <= 0.0 or not is_flux_transiently_settling(flux_data):
            return flux_items, None
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return flux_items, None
        time.sleep(min(poll_interval_s, remaining))


def collect_cluster_status(
    *,
    kubeconfig: Path | None = None,
    namespace: str = DEFAULT_INGRESS_NAMESPACE,
    flux_namespace: str = DEFAULT_FLUX_NAMESPACE,
    workload_namespaces: list[str] | None = None,
    analyze: bool = False,
    allow_missing_flux: bool = False,
    flux_wait_timeout: float = 0.0,
    flux_poll_interval: float = DEFAULT_FLUX_POLL_INTERVAL,
    probes: list[ProbeTarget] | None = None,
    probe_timeout: float = 10.0,
    runner: CommandRunner | None = None,
    istioctl_bin: str | None = None,
) -> ClusterStatus:
    """Query the live Kubernetes cluster for nodes, ingress, workloads, mesh, Flux, and HTTP probes."""
    exec_runner = subprocess.run if runner is None else runner
    errors: list[str] = []

    nodes_data, nodes_err = _run_kubectl_json(["get", "nodes"], kubeconfig=kubeconfig, runner=exec_runner)
    if nodes_err:
        errors.append(nodes_err)
    node_ips = extract_ready_node_ips(nodes_data) if nodes_data else []

    ingress = _discover_ingress_endpoint(
        kubeconfig=kubeconfig,
        runner=exec_runner,
        node_ips=node_ips,
        preferred_namespace=namespace,
        errors=errors,
    )

    flux_items, flux_err = _collect_flux_statuses(
        kubeconfig=kubeconfig,
        flux_namespace=flux_namespace,
        allow_missing_flux=allow_missing_flux,
        wait_timeout_s=flux_wait_timeout,
        poll_interval_s=flux_poll_interval,
        runner=exec_runner,
    )
    if flux_err:
        errors.append(flux_err)

    ns_filter = parse_namespace_filter(workload_namespaces)
    workloads = _collect_workloads(
        kubeconfig=kubeconfig,
        runner=exec_runner,
        workload_namespaces=ns_filter,
        errors=errors,
    )
    mesh = _collect_mesh_status(
        kubeconfig=kubeconfig,
        runner=exec_runner,
        analyze=analyze,
        istioctl_bin=istioctl_bin,
    )
    probe_results = run_route_probes(ingress, probes or [], timeout=probe_timeout) if probes else []

    ingress_ready = ingress is not None and ingress.address is not None and ingress.reachable_port is not None
    flux_ready = all(item.ready for item in flux_items)
    workloads_ready = all(w.ready for w in workloads)
    probes_ready = all(p.ok for p in probe_results)
    analyze_ready = mesh.analyze_ok is not False
    ok = not errors and ingress_ready and flux_ready and workloads_ready and probes_ready and analyze_ready

    return ClusterStatus(
        ok=ok,
        nodes=node_ips,
        ingress=ingress,
        flux=flux_items,
        workloads=workloads,
        mesh=mesh,
        probes=probe_results,
        errors=errors,
    )


def format_cluster_status(status: ClusterStatus) -> str:
    """Render a human-readable plain-text summary of `ClusterStatus`."""
    lines: list[str] = [f"Nodes (Ready): {', '.join(status.nodes) if status.nodes else 'none'}"]
    if status.ingress is not None:
        ing = status.ingress
        endpoint = ing.url or "unreachable"
        lines.append(f"Ingress:       {ing.namespace}/{ing.service} ({ing.service_type}) -> {endpoint}")
    else:
        lines.append("Ingress:       not found")

    if status.mesh.mtls_mode or status.mesh.gateways or status.mesh.analyze_ok is not None:
        mtls = status.mesh.mtls_mode or "unknown"
        gws = ", ".join(status.mesh.gateways) if status.mesh.gateways else "none"
        lines.append(f"Mesh:          mTLS={mtls} gateways={gws}")

    if status.workloads:
        lines.append("Workloads:")
        for w in status.workloads:
            state = "READY" if w.ready else "NOT READY"
            mesh = w.istio_mesh or "no-mesh"
            suffix = f" ({w.message})" if w.message else ""
            lines.append(
                f"  [{state:<9}] {w.namespace}/{w.kind}/{w.name} "
                f"{w.ready_replicas}/{w.desired_replicas} [{mesh}]{suffix}"
            )

    if status.probes:
        lines.append("Probes:")
        for p in status.probes:
            state = "OK" if p.ok else "FAIL"
            lines.append(f"  [{state:<4}] {p.name} ({p.host}{p.path}) -> {p.detail}")

    if status.flux:
        lines.append("Flux:")
        for item in status.flux:
            state = "READY" if item.ready else "NOT READY"
            lines.append(f"  [{state:<9}] {item.kind}/{item.name} ({item.namespace})")
    else:
        lines.append("Flux:          none")

    for err in status.errors:
        lines.append(f"Error:         {err}")

    lines.append(f"Summary:       {'OK' if status.ok else 'NOT READY'}")
    return "\n".join(lines)


def _md_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip()


def _md_analyze_label(mesh: MeshStatus) -> str:
    if mesh.analyze_ok is True:
        return "PASS"
    if mesh.analyze_ok is False:
        return f"FAIL ({_md_cell(mesh.analyze_detail)})" if mesh.analyze_detail else "FAIL"
    return "skipped"


def _md_workloads_section(workloads: list[WorkloadStatus]) -> list[str]:
    if not workloads:
        return []
    lines = [
        "### Workloads",
        "",
        "| Namespace | Workload | Kind | Ready | Istio Mesh | Message |",
        "|---|---|---|---|---|---|",
    ]
    for w in workloads:
        ready_str = f"{'✅' if w.ready else '❌'} {w.ready_replicas}/{w.desired_replicas}"
        mesh_str = w.istio_mesh or "no"
        lines.append(
            f"| `{_md_cell(w.namespace)}` | `{_md_cell(w.name)}` | {w.kind} "
            f"| {ready_str} | {mesh_str} | {_md_cell(w.message)} |"
        )
    lines.append("")
    return lines


def _md_routes_section(routes: list[VirtualServiceSummary]) -> list[str]:
    if not routes:
        return []
    lines = [
        "### Istio Routes",
        "",
        "| Namespace | VirtualService | Hosts | Gateways |",
        "|---|---|---|---|",
    ]
    for route in routes:
        hosts = ", ".join(f"`{_md_cell(h)}`" for h in route.hosts) or "none"
        gws = ", ".join(f"`{_md_cell(g)}`" for g in route.gateways) or "mesh"
        lines.append(f"| `{_md_cell(route.namespace)}` | `{_md_cell(route.name)}` | {hosts} | {gws} |")
    lines.append("")
    return lines


def _md_probes_section(probes: list[RouteProbeResult]) -> list[str]:
    if not probes:
        return []
    lines = [
        "### HTTP Probes",
        "",
        "| Name | Host | Path | Status | Result |",
        "|---|---|---|---|---|",
    ]
    for p in probes:
        code = str(p.status_code) if p.status_code is not None else "-"
        res = "✅ OK" if p.ok else f"❌ {_md_cell(p.detail or 'FAIL')}"
        lines.append(f"| `{_md_cell(p.name)}` | `{_md_cell(p.host)}` | `{_md_cell(p.path)}` | {code} | {res} |")
    lines.append("")
    return lines


def _md_flux_section(flux: list[FluxResourceStatus]) -> list[str]:
    if not flux:
        return []
    lines = [
        "### Flux GitOps",
        "",
        "| Kind | Name | Namespace | Ready | Message |",
        "|---|---|---|---|---|",
    ]
    for item in flux:
        state = "✅ READY" if item.ready else "❌ NOT READY"
        lines.append(
            f"| {item.kind} | `{_md_cell(item.name)}` | `{_md_cell(item.namespace)}` "
            f"| {state} | {_md_cell(item.message)} |"
        )
    lines.append("")
    return lines


def _md_errors_section(errors: list[str]) -> list[str]:
    if not errors:
        return []
    lines = ["### Errors", ""]
    lines.extend(f"- {_md_cell(err)}" for err in errors)
    lines.append("")
    return lines


def format_cluster_status_markdown(status: ClusterStatus, *, title: str = DEFAULT_STATUS_TITLE) -> str:
    """Render `ClusterStatus` as GitHub-flavored Markdown with a sticky PR comment marker."""
    badge = "✅ READY" if status.ok else "❌ NOT READY"
    nodes_text = ", ".join(f"`{n}`" for n in status.nodes) if status.nodes else "none"
    if status.ingress is not None:
        ing = status.ingress
        endpoint = f"`{ing.url}`" if ing.url else "unreachable"
        ingress_text = f"`{ing.namespace}/{ing.service}` ({ing.service_type}) → {endpoint}"
    else:
        ingress_text = "not found"

    mtls_text = f"`{status.mesh.mtls_mode}`" if status.mesh.mtls_mode else "none"
    gateways_text = ", ".join(f"`{g}`" for g in status.mesh.gateways) if status.mesh.gateways else "none"

    lines = [
        CLOUD_STATUS_MARKER,
        f"## {title}",
        "",
        f"**Status:** {badge}",
        "",
        f"- **Nodes (Ready):** {nodes_text}",
        f"- **Ingress:** {ingress_text}",
        f"- **Mesh mTLS:** {mtls_text} · **Gateways:** {gateways_text} · **istioctl analyze:** {_md_analyze_label(status.mesh)}",
        "",
    ]
    lines.extend(_md_workloads_section(status.workloads))
    lines.extend(_md_routes_section(status.mesh.virtual_services))
    lines.extend(_md_probes_section(status.probes))
    lines.extend(_md_flux_section(status.flux))
    lines.extend(_md_errors_section(status.errors))
    return "\n".join(lines).rstrip() + "\n"
