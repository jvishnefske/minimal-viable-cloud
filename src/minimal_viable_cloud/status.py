"""Live cluster discovery and readiness checks for `mvc status`."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlunsplit

from pydantic import BaseModel, Field

DEFAULT_INGRESS_NAMESPACE = "mvc"
DEFAULT_FLUX_NAMESPACE = "flux-system"
INGRESS_LABEL_SELECTOR = "istio=ingressgateway"

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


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


class ClusterStatus(BaseModel):
    """Structured output for `mvc status --json`."""

    ok: bool
    nodes: list[str] = Field(default_factory=list)
    ingress: IngressEndpoint | None = None
    flux: list[FluxResourceStatus] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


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
            return cond.get("status") == "True", str(cond.get("message") or "")
    return False, ""


def extract_ready_node_ips(nodes_payload: dict[str, Any]) -> list[str]:
    """Return InternalIP (or fallback ExternalIP) of every Ready node."""
    ips: list[str] = []
    for item in nodes_payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        status = item.get("status") or {}
        ready, _ = _is_ready_condition(status.get("conditions"))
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
        meta = svc.get("metadata") or {}
        ns = str(meta.get("namespace") or "")
        name = str(meta.get("name") or "")
        if ns == preferred_namespace:
            return (0, ns, name)
        if ns == "istio-system":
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
    entries = ((svc.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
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
    svc = _pick_ingress_service(services_payload.get("items") or [], preferred_namespace)
    if svc is None:
        return None

    meta = svc.get("metadata") or {}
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
        namespace=str(meta.get("namespace") or ""),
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
    for item in flux_payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        meta = item.get("metadata") or {}
        ready, message = _is_ready_condition((item.get("status") or {}).get("conditions"))
        results.append(
            FluxResourceStatus(
                kind=str(item.get("kind") or ""),
                name=str(meta.get("name") or ""),
                namespace=str(meta.get("namespace") or ""),
                ready=ready,
                message=message,
            )
        )
    return results


def collect_cluster_status(
    *,
    kubeconfig: Path | None = None,
    namespace: str = DEFAULT_INGRESS_NAMESPACE,
    flux_namespace: str = DEFAULT_FLUX_NAMESPACE,
    runner: CommandRunner | None = None,
) -> ClusterStatus:
    """Query the live Kubernetes cluster for node IPs, Istio ingress endpoint, and Flux readiness."""
    exec_runner = subprocess.run if runner is None else runner
    errors: list[str] = []

    nodes_data, nodes_err = _run_kubectl_json(["get", "nodes"], kubeconfig=kubeconfig, runner=exec_runner)
    if nodes_err:
        errors.append(nodes_err)
    node_ips = extract_ready_node_ips(nodes_data) if nodes_data else []

    svc_data, svc_err = _run_kubectl_json(
        ["get", "svc", "-A", "-l", INGRESS_LABEL_SELECTOR],
        kubeconfig=kubeconfig,
        runner=exec_runner,
    )
    if svc_err:
        errors.append(svc_err)
    ingress = (
        extract_ingress_endpoint(svc_data, ready_node_ips=node_ips, preferred_namespace=namespace) if svc_data else None
    )
    if svc_data is not None and ingress is None:
        errors.append(f"No ingress Service found matching label `{INGRESS_LABEL_SELECTOR}`")

    flux_data, flux_err = _run_kubectl_json(
        ["get", "ocirepository,kustomization", "-n", flux_namespace],
        kubeconfig=kubeconfig,
        runner=exec_runner,
    )
    if flux_err:
        errors.append(flux_err)
    flux_items = extract_flux_statuses(flux_data) if flux_data else []

    ingress_ready = ingress is not None and ingress.address is not None and ingress.reachable_port is not None
    flux_ready = all(item.ready for item in flux_items)
    ok = not errors and ingress_ready and flux_ready

    return ClusterStatus(
        ok=ok,
        nodes=node_ips,
        ingress=ingress,
        flux=flux_items,
        errors=errors,
    )


def format_cluster_status(status: ClusterStatus) -> str:
    """Render a human-readable summary of `ClusterStatus`."""
    lines: list[str] = [f"Nodes (Ready): {', '.join(status.nodes) if status.nodes else 'none'}"]
    if status.ingress is not None:
        ing = status.ingress
        endpoint = ing.url or "unreachable"
        lines.append(f"Ingress:       {ing.namespace}/{ing.service} ({ing.service_type}) -> {endpoint}")
    else:
        lines.append("Ingress:       not found")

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
