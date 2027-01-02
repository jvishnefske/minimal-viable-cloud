"""Central configuration constants and paths for the airgapped test harness."""

from __future__ import annotations

import ipaddress
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BUNDLE_DIR = Path(os.environ.get("MVC_BUNDLE_DIR", str(REPO_ROOT / "airgap-bundle")))
CACHE_DIR = Path(os.environ.get("MVC_CACHE_DIR", str(REPO_ROOT / ".cache")))
OUTPUT_DIR = Path(os.environ.get("MVC_OUTPUT_DIR", str(REPO_ROOT / "output")))
MANIFESTS_DIR = REPO_ROOT / "manifests"
SERVICES_DIR = REPO_ROOT / "services"
IAC_DIR = REPO_ROOT / "iac"
IAC_TF_DIR = IAC_DIR / "terraform"

# Single airgap bundle subdirectories
BUNDLE_VM_DIR = BUNDLE_DIR / "vm-images"
BUNDLE_K3S_DIR = BUNDLE_DIR / "k3s"
BUNDLE_SNAPS_DIR = BUNDLE_DIR / "snaps"
BUNDLE_OCI_DIR = BUNDLE_DIR / "oci-images"
BUNDLE_MANIFESTS_DIR = BUNDLE_DIR / "manifests"
# Release manifests pinned in ci/manifests.lock, for offline checkouts (harness/upstream_manifests.py).
BUNDLE_UPSTREAM_MANIFESTS_DIR = BUNDLE_DIR / "upstream-manifests"
BUNDLE_SSH_DIR = BUNDLE_DIR / "ssh"
BUNDLE_BIN_DIR = BUNDLE_DIR / "bin"
BUNDLE_TF_PLUGINS_DIR = BUNDLE_DIR / "terraform-plugins"
BUNDLE_MANIFEST_JSON = BUNDLE_DIR / "bundle-manifest.json"

PVE_PASSWORD_FILE = OUTPUT_DIR / "proxmox_password.txt"

# Upstream URLs (ONLY used by scripts/prepare_airgap_bundle.py — never during pytest!)
DEBIAN_CLOUD_URL = "https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-amd64.qcow2"
FCOS_STREAM_URL = "https://builds.coreos.fedoraproject.org/streams/stable.json"
UBUNTU_CORE_URL = "https://cdimage.ubuntu.com/ubuntu-core/26/dangerous-stable/current/ubuntu-core-26-amd64.qcow2"
K3S_RELEASE_API = "https://api.github.com/repos/k3s-io/k3s/releases/latest"
K3S_INSTALL_SCRIPT_URL = "https://get.k3s.io"
MICROK8S_SNAP_CHANNEL = "1.35-strict/stable"
OCI_REGISTRY_IMAGE = "docker.io/library/registry:2.8.3"

APP_OCI_IMAGES = [
    "docker.io/grafana/tempo:2.6.1",
    "docker.io/grafana/grafana:11.3.0",
    "docker.io/prom/prometheus:v2.55.1",
]

NETWORK_CONFIG_FILE = Path(os.environ.get("MVC_NETWORK_CONFIG", str(REPO_ROOT / "harness" / "network.toml")))

_MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


@dataclass(frozen=True)
class GuestNet:
    """Address assignment for one nested guest VM on the Proxmox bridge."""

    name: str
    mac: str
    ip: str


@dataclass(frozen=True)
class NetworkPlan:
    """Validated address plan for the Proxmox bridge (see harness/network.toml)."""

    bridge: str
    subnet: str
    prefix_len: int
    gateway: str
    dhcp_first: str
    dhcp_last: str
    guests: dict[str, GuestNet]


def _require_str(table: dict[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}.{key} must be a non-empty string")
    return value


def _host_in(subnet: ipaddress.IPv4Network, value: str, where: str) -> ipaddress.IPv4Address:
    addr = ipaddress.ip_address(value)
    if not isinstance(addr, ipaddress.IPv4Address) or addr not in subnet:
        raise ValueError(f"{where} {value} is not an IPv4 address inside {subnet}")
    if addr in (subnet.network_address, subnet.broadcast_address):
        raise ValueError(f"{where} {value} is the network or broadcast address of {subnet}")
    return addr


def _parse_guest(distro: str, table: Any, subnet: ipaddress.IPv4Network) -> GuestNet:
    if not isinstance(table, dict):
        raise ValueError(f"guests.{distro} must be a table")
    where = f"guests.{distro}"
    name = _require_str(table, "name", where)
    mac = _require_str(table, "mac", where).lower()
    ip = _require_str(table, "ip", where)
    if not _NAME_RE.match(name):
        raise ValueError(f"{where}.name {name!r} is not a valid hostname label")
    if not _MAC_RE.match(mac):
        raise ValueError(f"{where}.mac {mac!r} is not a colon-separated MAC address")
    _host_in(subnet, ip, f"{where}.ip")
    return GuestNet(name=name, mac=mac, ip=ip)


def parse_network_plan(data: dict[str, Any]) -> NetworkPlan:
    """Validate a decoded network.toml document and return the address plan.

    Raises ValueError when a key is missing, malformed, or an address falls outside the bridge subnet.
    """
    bridge = data.get("bridge")
    if not isinstance(bridge, dict):
        raise ValueError("[bridge] table is required")
    name = _require_str(bridge, "name", "bridge")
    if not _NAME_RE.match(name) or len(name) > 15:
        raise ValueError(f"bridge.name {name!r} is not a valid interface name")
    subnet = ipaddress.ip_network(_require_str(bridge, "subnet", "bridge"), strict=True)
    if not isinstance(subnet, ipaddress.IPv4Network):
        raise ValueError("bridge.subnet must be an IPv4 network")
    gateway = _host_in(subnet, _require_str(bridge, "gateway", "bridge"), "bridge.gateway")
    first = _host_in(subnet, _require_str(bridge, "dhcp_first", "bridge"), "bridge.dhcp_first")
    last = _host_in(subnet, _require_str(bridge, "dhcp_last", "bridge"), "bridge.dhcp_last")
    if first > last:
        raise ValueError("bridge.dhcp_first must not be above bridge.dhcp_last")

    guests_table = data.get("guests")
    if not isinstance(guests_table, dict) or not guests_table:
        raise ValueError("[guests.<distro>] tables are required")
    guests = {str(distro): _parse_guest(str(distro), table, subnet) for distro, table in guests_table.items()}
    taken = {str(gateway)}
    for distro, guest in guests.items():
        addr = ipaddress.ip_address(guest.ip)
        if guest.ip in taken or first <= addr <= last:
            raise ValueError(f"guests.{distro}.ip {guest.ip} collides with another address or the DHCP pool")
        taken.add(guest.ip)

    return NetworkPlan(
        bridge=name,
        subnet=str(subnet),
        prefix_len=subnet.prefixlen,
        gateway=str(gateway),
        dhcp_first=str(first),
        dhcp_last=str(last),
        guests=guests,
    )


def load_network_plan(path: Path = NETWORK_CONFIG_FILE) -> NetworkPlan:
    """Read and validate the network address plan from a TOML file."""
    with path.open("rb") as f:
        return parse_network_plan(tomllib.load(f))


NETWORK = load_network_plan()

PVE_HOSTNAME = "pve-node"
PVE_FQDN = "pve-node.local"
PVE_BRIDGE = NETWORK.bridge
PVE_BRIDGE_IP = NETWORK.gateway
PVE_SUBNET = NETWORK.subnet
PVE_PREFIX_LEN = NETWORK.prefix_len
PVE_GIT_PORT = 8090
PVE_OCI_REGISTRY_PORT = 5000
PVE_HA_LB_PORT = 8088

CEPH_POOL_NAME = "vm-pool"
CEPH_STORAGE_ID = "vm-pool"

# Airgap enforcement: QEMU restricts guest internet access by default during pytest!
AIRGAP_RESTRICT_NET = os.environ.get("MVC_AIRGAP_RESTRICT", "1") != "0"

PVE_RAM_MB = int(os.environ.get("MVC_PVE_RAM_MB", "16384"))
PVE_CPUS = int(os.environ.get("MVC_PVE_CPUS", "8"))

GUEST_FEDORA = {
    "distro": "fedora-coreos",
    "vmid": 201,
    "template_vmid": 901,
    "name": NETWORK.guests["fedora-coreos"].name,
    "mac": NETWORK.guests["fedora-coreos"].mac,
    "ip": NETWORK.guests["fedora-coreos"].ip,
    "user": "core",
    "ram_mb": 4608,
    "cpus": 4,
    "k8s_api_port": 6443,
}

GUEST_UBUNTU_CORE = {
    "distro": "ubuntu-core",
    "vmid": 202,
    "template_vmid": 902,
    "name": NETWORK.guests["ubuntu-core"].name,
    "mac": NETWORK.guests["ubuntu-core"].mac,
    "ip": NETWORK.guests["ubuntu-core"].ip,
    "user": "ubuntu",
    "ram_mb": 4608,
    "cpus": 4,
    "k8s_api_port": 16443,
}


GUEST_NIXOS = {
    "distro": "nixos",
    "vmid": 203,
    "template_vmid": 903,
    "name": NETWORK.guests["nixos"].name,
    "mac": NETWORK.guests["nixos"].mac,
    "ip": NETWORK.guests["nixos"].ip,
    "user": "nixos",
    "ram_mb": 4608,
    "cpus": 4,
    "k8s_api_port": 6443,
}


GUEST_FEDORA_HA = {
    "distro": "fedora-coreos-ha",
    "os_variant": "fedora-coreos",  # HA = node_count 3 of the one fedora_coreos module
    "template_vmid": 901,
    "user": "core",
    "ram_mb": 3584,
    "cpus": 2,
    "k8s_api_port": 6443,
    "nodes": [
        {
            "vm_id": 211,
            "name": NETWORK.guests["fcos-ha-1"].name,
            "ip": NETWORK.guests["fcos-ha-1"].ip,
            "mac": NETWORK.guests["fcos-ha-1"].mac,
        },
        {
            "vm_id": 212,
            "name": NETWORK.guests["fcos-ha-2"].name,
            "ip": NETWORK.guests["fcos-ha-2"].ip,
            "mac": NETWORK.guests["fcos-ha-2"].mac,
        },
        {
            "vm_id": 213,
            "name": NETWORK.guests["fcos-ha-3"].name,
            "ip": NETWORK.guests["fcos-ha-3"].ip,
            "mac": NETWORK.guests["fcos-ha-3"].mac,
        },
    ],
}


def dnsmasq_bridge_conf(plan: NetworkPlan = NETWORK) -> str:
    """Render the dnsmasq DHCP config for the Proxmox bridge from the network plan."""
    lines = [
        "port=0",
        f"interface={plan.bridge}",
        "bind-interfaces",
        f"dhcp-range={plan.dhcp_first},{plan.dhcp_last},12h",
        f"dhcp-option=option:router,{plan.gateway}",
        f"dhcp-option=option:dns-server,{plan.gateway}",
    ]
    lines.extend(f"dhcp-host={g.mac},{g.ip},{g.name}" for g in plan.guests.values())
    return "\n".join(lines) + "\n"


# Placeholder line in a shell script template that with_dnsmasq_conf() replaces with the rendered config.
DNSMASQ_CONF_MARKER = "@@MVC_DNSMASQ_CONF@@"


def with_dnsmasq_conf(script: str, plan: NetworkPlan = NETWORK) -> str:
    """Replace the single DNSMASQ_CONF_MARKER line of an already-dedented script with the dnsmasq config."""
    lines = script.split("\n")
    hits = [i for i, line in enumerate(lines) if line.strip() == DNSMASQ_CONF_MARKER]
    if len(hits) != 1:
        raise ValueError(f"expected exactly one {DNSMASQ_CONF_MARKER} line, found {len(hits)}")
    idx = hits[0]
    indent = lines[idx][: len(lines[idx]) - len(lines[idx].lstrip())]
    conf_lines = [indent + line for line in dnsmasq_bridge_conf(plan).rstrip("\n").split("\n")]
    return "\n".join(lines[:idx] + conf_lines + lines[idx + 1 :])
