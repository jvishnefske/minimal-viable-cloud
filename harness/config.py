"""Central configuration constants and paths for the airgapped test harness."""

from __future__ import annotations

import os
from pathlib import Path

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
BUNDLE_SSH_DIR = BUNDLE_DIR / "ssh"
BUNDLE_BIN_DIR = BUNDLE_DIR / "bin"
BUNDLE_TF_PLUGINS_DIR = BUNDLE_DIR / "terraform-plugins"
BUNDLE_MANIFEST_JSON = BUNDLE_DIR / "bundle-manifest.json"

PVE_PASSWORD_FILE = OUTPUT_DIR / "proxmox_password.txt"

# Upstream URLs (ONLY used by scripts/prepare_airgap_bundle.py — never during pytest!)
DEBIAN_CLOUD_URL = (
    "https://cloud.debian.org/images/cloud/bookworm/latest/"
    "debian-12-genericcloud-amd64.qcow2"
)
FCOS_STREAM_URL = "https://builds.coreos.fedoraproject.org/streams/stable.json"
UBUNTU_CORE_URL = (
    "https://cdimage.ubuntu.com/ubuntu-core/24/dangerous-stable/current/"
    "ubuntu-core-24-amd64.img.xz"
)
K3S_RELEASE_API = "https://api.github.com/repos/k3s-io/k3s/releases/latest"
K3S_INSTALL_SCRIPT_URL = "https://get.k3s.io"
MICROK8S_SNAP_CHANNEL = "1.35-strict/stable"
OCI_REGISTRY_IMAGE = "docker.io/library/registry:2.8.3"

APP_OCI_IMAGES = [
    "docker.io/grafana/tempo:2.6.1",
    "docker.io/grafana/grafana:11.3.0",
]

PVE_HOSTNAME = "pve-node"
PVE_FQDN = "pve-node.local"
PVE_BRIDGE = "vmbr0"
PVE_BRIDGE_IP = "10.20.0.1"
PVE_SUBNET = "10.20.0.0/24"
PVE_GIT_PORT = 8090
PVE_OCI_REGISTRY_PORT = 5000

CEPH_POOL_NAME = "vm-pool"
CEPH_STORAGE_ID = "vm-pool"

# Airgap enforcement: QEMU restricts guest internet access by default during pytest!
AIRGAP_RESTRICT_NET = os.environ.get("MVC_AIRGAP_RESTRICT", "1") != "0"

PVE_RAM_MB = int(os.environ.get("MVC_PVE_RAM_MB", "16384"))
PVE_CPUS = int(os.environ.get("MVC_PVE_CPUS", "8"))

GUEST_FEDORA = {
    "distro": "fedora-coreos",
    "vmid": 201,
    "name": "fcos-node",
    "mac": "52:54:00:12:34:10",
    "ip": "10.20.0.10",
    "user": "core",
    "ram_mb": 4608,
    "cpus": 4,
    "k8s_api_port": 6443,
}

GUEST_UBUNTU_CORE = {
    "distro": "ubuntu-core",
    "vmid": 202,
    "name": "ucore-node",
    "mac": "52:54:00:12:34:20",
    "ip": "10.20.0.20",
    "user": "ubuntu",
    "ram_mb": 4608,
    "cpus": 4,
    "k8s_api_port": 16443,
}
