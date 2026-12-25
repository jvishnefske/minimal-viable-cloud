"""Image downloading, caching, cloud-init ISO generation, and airgap bundle validation."""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

import requests

from harness.config import (
    BUNDLE_BIN_DIR,
    BUNDLE_DIR,
    BUNDLE_K3S_DIR,
    BUNDLE_MANIFEST_JSON,
    BUNDLE_MANIFESTS_DIR,
    BUNDLE_OCI_DIR,
    BUNDLE_SNAPS_DIR,
    BUNDLE_SSH_DIR,
    BUNDLE_TF_PLUGINS_DIR,
    BUNDLE_VM_DIR,
    CACHE_DIR,
    DEBIAN_CLOUD_URL,
    FCOS_STREAM_URL,
    PVE_BRIDGE,
    PVE_BRIDGE_IP,
    PVE_FQDN,
    PVE_HOSTNAME,
    UBUNTU_CORE_URL,
)

log = logging.getLogger(__name__)


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def load_airgap_manifest() -> dict[str, Any]:
    """Validate that the single airgap bundle folder contains all required binary artifacts."""
    if not BUNDLE_MANIFEST_JSON.exists():
        raise FileNotFoundError(
            f"Airgap bundle not found at {BUNDLE_DIR}. "
            f"Run `nix develop --command python3 scripts/prepare_airgap_bundle.py` once while online "
            f"to populate all binary requirements into {BUNDLE_DIR}."
        )
    manifest = json.loads(BUNDLE_MANIFEST_JSON.read_text(encoding="utf-8"))

    required_paths = [
        BUNDLE_VM_DIR / "pve-base.qcow2",
        BUNDLE_VM_DIR / "fedora-coreos-qemu.qcow2",
        BUNDLE_VM_DIR / "ubuntu-core-24-amd64.img",
        BUNDLE_K3S_DIR / "k3s",
        BUNDLE_K3S_DIR / "k3s-install.sh",
        BUNDLE_K3S_DIR / "k3s-airgap-images-amd64.tar.zst",
        BUNDLE_MANIFESTS_DIR / "flux-install.yaml",
        BUNDLE_MANIFESTS_DIR / "istio-install.yaml",
        BUNDLE_SSH_DIR / "id_ed25519",
        BUNDLE_SSH_DIR / "id_ed25519.pub",
        BUNDLE_BIN_DIR / "registry",
        BUNDLE_TF_PLUGINS_DIR,
    ]
    for snap_name in manifest.get("snap_install_order", []):
        required_paths.append(BUNDLE_SNAPS_DIR / f"{snap_name}.snap")
        required_paths.append(BUNDLE_SNAPS_DIR / f"{snap_name}.assert")
    for tar_name in manifest.get("oci_images", []):
        required_paths.append(BUNDLE_OCI_DIR / tar_name)

    missing = [str(p) for p in required_paths if not p.exists() or p.stat().st_size == 0]
    if missing:
        raise FileNotFoundError(
            f"Airgap bundle at {BUNDLE_DIR} is incomplete; missing artifacts:\n"
            + "\n".join(f"  - {m}" for m in missing)
            + "\nRe-run `nix develop --command python3 scripts/prepare_airgap_bundle.py`."
        )
    return manifest


def ensure_ssh_keypair(key_dir: Path | None = None) -> tuple[Path, str]:
    target_dir = key_dir or BUNDLE_SSH_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    priv = target_dir / "id_ed25519"
    pub = target_dir / "id_ed25519.pub"
    if not priv.exists() or not pub.exists():
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv), "-C", "mvc-harness"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        os.chmod(priv, 0o600)
    return priv, pub.read_text(encoding="utf-8").strip()


def download_file(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        log.info("Using cached %s", dest.name)
        return dest

    tmp = dest.with_suffix(dest.suffix + ".part")
    log.info("Downloading %s -> %s", url, dest)
    with requests.get(url, stream=True, timeout=180) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length", "0"))
        downloaded = 0
        last_pct = -10
        with tmp.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        pct = int(downloaded * 100 / total)
                        if pct >= last_pct + 20:
                            last_pct = pct
                            log.info("  %s: %d%% (%d MiB)", dest.name, pct, downloaded // (1024 * 1024))
    tmp.rename(dest)
    return dest


def ensure_debian_cloud_image(out_dir: Path | None = None) -> Path:
    target = (out_dir or CACHE_DIR) / "debian-12-genericcloud-amd64.qcow2"
    return download_file(DEBIAN_CLOUD_URL, target)


def ensure_fedora_coreos_image(out_dir: Path | None = None) -> Path:
    target_dir = out_dir or BUNDLE_VM_DIR
    dest = target_dir / "fedora-coreos-qemu.qcow2"
    if dest.exists() and dest.stat().st_size > 0:
        log.info("Using cached Fedora CoreOS image %s", dest)
        return dest

    log.info("Resolving latest Fedora CoreOS stable QEMU image...")
    resp = requests.get(FCOS_STREAM_URL, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    url = data["architectures"]["x86_64"]["artifacts"]["qemu"]["formats"]["qcow2.xz"]["disk"]["location"]
    xz_path = download_file(url, CACHE_DIR / "fedora-coreos-qemu.qcow2.xz")

    tmp = dest.with_suffix(".qcow2.part")
    log.info("Decompressing %s -> %s", xz_path.name, dest)
    with tmp.open("wb") as out_f:
        subprocess.run(["xz", "-dc", str(xz_path)], stdout=out_f, check=True)
    tmp.rename(dest)
    return dest


def ensure_ubuntu_core_image(out_dir: Path | None = None) -> Path:
    target_dir = out_dir or BUNDLE_VM_DIR
    dest = target_dir / "ubuntu-core-24-amd64.img"
    if dest.exists() and dest.stat().st_size > 0:
        log.info("Using cached Ubuntu Core 24 image %s", dest)
        return dest

    xz_path = download_file(UBUNTU_CORE_URL, CACHE_DIR / "ubuntu-core-24-amd64.img.xz")
    tmp = dest.with_suffix(".img.part")
    log.info("Decompressing %s -> %s", xz_path.name, dest)
    with tmp.open("wb") as out_f:
        subprocess.run(["xz", "-dc", str(xz_path)], stdout=out_f, check=True)
    tmp.rename(dest)
    return dest


def create_nocloud_iso(
    out_iso: Path,
    user_data: str,
    meta_data: str,
    network_config: str | None = None,
) -> Path:
    out_iso.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cidata_") as td:
        td_path = Path(td)
        (td_path / "user-data").write_text(user_data, encoding="utf-8")
        (td_path / "meta-data").write_text(meta_data, encoding="utf-8")
        files = [str(td_path / "user-data"), str(td_path / "meta-data")]
        if network_config is not None:
            (td_path / "network-config").write_text(network_config, encoding="utf-8")
            files.append(str(td_path / "network-config"))
        subprocess.run(
            [
                "xorriso",
                "-as",
                "genisoimage",
                "-output",
                str(out_iso),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                *files,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    return out_iso


def _ssh_cmd(port: int, key_path: Path, cmd: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "ssh",
            "-i",
            str(key_path),
            "-p",
            str(port),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "BatchMode=yes",
            "root@127.0.0.1",
            cmd,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _wait_ssh(port: int, key_path: Path, timeout_s: int = 300) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = _ssh_cmd(port, key_path, "echo ready", timeout=10)
            if r.returncode == 0 and "ready" in r.stdout:
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(3)
    raise TimeoutError(f"Timed out waiting for SSH on port {port}")


def ensure_pve_base_image(
    ssh_key_path: Path,
    ssh_pubkey: str,
    *,
    out_dir: Path | None = None,
) -> Path:
    """Build (or reuse cached) Proxmox VE 8 + Ceph Squid base qcow2 image."""
    target_dir = out_dir or BUNDLE_VM_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    base_qcow2 = target_dir / "pve-base.qcow2"
    marker = target_dir / "pve-base.v1.ready"
    if base_qcow2.exists() and marker.exists():
        log.info("Using cached Proxmox VE base image %s", base_qcow2)
        return base_qcow2

    debian_img = ensure_debian_cloud_image()
    build_qcow2 = target_dir / "pve-base.building.qcow2"
    if build_qcow2.exists():
        build_qcow2.unlink()
    shutil.copy2(debian_img, build_qcow2)
    subprocess.run(["qemu-img", "resize", str(build_qcow2), "40G"], check=True)

    seed_iso = CACHE_DIR / "pve-build-seed.iso"
    user_data = textwrap.dedent(
        f"""\
        #cloud-config
        hostname: {PVE_HOSTNAME}
        fqdn: {PVE_FQDN}
        manage_etc_hosts: false
        disable_root: false
        ssh_pwauth: true
        users:
          - name: root
            ssh_authorized_keys:
              - {ssh_pubkey}
        write_files:
          - path: /etc/cloud/cloud.cfg.d/99-mvc.cfg
            content: |
              manage_etc_hosts: false
              network: {{config: disabled}}
          - path: /etc/ssh/sshd_config.d/99-mvc.conf
            content: |
              PermitRootLogin yes
              PasswordAuthentication yes
        runcmd:
          - systemctl reload ssh || systemctl reload sshd || true
        """
    )
    meta_data = f"instance-id: pve-build-1\nlocal-hostname: {PVE_HOSTNAME}\n"
    create_nocloud_iso(seed_iso, user_data, meta_data)

    ssh_port = pick_free_port()
    serial_log = CACHE_DIR / "pve-build-serial.log"
    qemu_cmd = [
        "qemu-system-x86_64",
        "-enable-kvm",
        "-cpu",
        "host,+vmx",
        "-smp",
        "6",
        "-m",
        "6144",
        "-drive",
        f"file={build_qcow2},if=virtio,cache=writeback,format=qcow2",
        "-drive",
        f"file={seed_iso},media=cdrom,readonly=on",
        "-netdev",
        f"user,id=net0,net=10.0.2.0/24,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
        "-device",
        "virtio-net-pci,netdev=net0",
        "-serial",
        f"file:{serial_log}",
        "-display",
        "none",
    ]
    log.info("Booting Debian 12 VM to bake Proxmox VE + Ceph base image (ssh port %d)...", ssh_port)
    proc = subprocess.Popen(qemu_cmd)
    try:
        _wait_ssh(ssh_port, ssh_key_path, timeout_s=240)
        log.info("Debian 12 builder VM is reachable via SSH. Installing Proxmox kernel...")

        phase1 = textwrap.dedent(
            f"""\
            set -euxo pipefail
            export DEBIAN_FRONTEND=noninteractive

            UPLINK=$(ip route show default | awk '{{print $5; exit}}')
            echo "Detected uplink interface: $UPLINK"

            cat > /etc/hosts <<'EOF'
            127.0.0.1 localhost
            {PVE_BRIDGE_IP} {PVE_FQDN} {PVE_HOSTNAME}
            EOF
            hostnamectl set-hostname {PVE_HOSTNAME}

            apt-get update
            apt-get install -y curl gnupg ca-certificates bridge-utils dnsmasq iptables git python3 qemu-utils mtools xorriso

            systemctl stop dnsmasq || true
            systemctl disable dnsmasq || true

            rm -f /etc/network/interfaces.d/50-cloud-init
            cat > /etc/network/interfaces <<EOF
            auto lo
            iface lo inet loopback

            auto $UPLINK
            iface $UPLINK inet dhcp

            auto {PVE_BRIDGE}
            iface {PVE_BRIDGE} inet static
                address {PVE_BRIDGE_IP}/24
                bridge-ports none
                bridge-stp off
                bridge-fd 0
            EOF

            ifup {PVE_BRIDGE} || (ip link add name {PVE_BRIDGE} type bridge && ip addr add {PVE_BRIDGE_IP}/24 dev {PVE_BRIDGE} && ip link set {PVE_BRIDGE} up)

            curl -fsSL https://enterprise.proxmox.com/debian/proxmox-release-bookworm.gpg \
              -o /etc/apt/trusted.gpg.d/proxmox-release-bookworm.gpg
            echo "deb http://download.proxmox.com/debian/pve bookworm pve-no-subscription" \
              > /etc/apt/sources.list.d/pve-install-repo.list
            echo "deb http://download.proxmox.com/debian/ceph-squid bookworm no-subscription" \
              > /etc/apt/sources.list.d/ceph.list

            apt-get update
            apt-get -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" full-upgrade
            apt-get -y install proxmox-default-kernel
            """
        )
        r = _ssh_cmd(ssh_port, ssh_key_path, phase1, timeout=900)
        if r.returncode != 0:
            raise RuntimeError(f"PVE base phase1 failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")

        log.info("Rebooting builder VM into Proxmox kernel...")
        _ssh_cmd(ssh_port, ssh_key_path, "nohup sh -c 'sleep 1; reboot' >/dev/null 2>&1 &", timeout=15)
        time.sleep(10)
        _wait_ssh(ssh_port, ssh_key_path, timeout_s=240)

        uname_r = _ssh_cmd(ssh_port, ssh_key_path, "uname -r", timeout=15).stdout.strip()
        log.info("Builder VM rebooted on kernel: %s", uname_r)
        if "pve" not in uname_r:
            raise RuntimeError(f"Expected Proxmox kernel (*-pve), got: {uname_r}")

        log.info("Installing proxmox-ve and Ceph Squid packages (this takes a few minutes on first run)...")
        phase2 = textwrap.dedent(
            f"""\
            set -euxo pipefail
            export DEBIAN_FRONTEND=noninteractive

            echo "postfix postfix/mailname string {PVE_FQDN}" | debconf-set-selections
            echo "postfix postfix/main_mailer_type string 'Local only'" | debconf-set-selections

            apt-get update
            apt-get -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" \
              install proxmox-ve postfix open-iscsi chrony

            rm -f /etc/apt/sources.list.d/pve-enterprise.list
            apt-get -y remove os-prober || true
            apt-get -y remove 'linux-image-amd64' 'linux-image-6.1.*' || true
            update-grub

            apt-get update
            apt-get -y -o Dpkg::Options::="--force-confdef" -o Dpkg::Options::="--force-confold" \
              install ceph ceph-osd ceph-mon ceph-mgr ceph-mds ceph-volume gdisk nvme-cli

            cat > /etc/sysctl.d/99-mvc-forwarding.conf <<'EOF'
            net.ipv4.ip_forward=1
            EOF

            cat > /etc/dnsmasq.d/mvc-vmbr0.conf <<'EOF'
            port=0
            interface={PVE_BRIDGE}
            bind-interfaces
            dhcp-range=10.20.0.50,10.20.0.150,12h
            dhcp-option=option:router,{PVE_BRIDGE_IP}
            dhcp-option=option:dns-server,10.0.2.3,1.1.1.1
            dhcp-host=52:54:00:12:34:10,10.20.0.10,fcos-node
            dhcp-host=52:54:00:12:34:20,10.20.0.20,ucore-node
            EOF

            mkdir -p /var/lib/vz/snippets /var/lib/vz/template/iso /srv/git /srv/airgap
            apt-get clean
            sync
            """
        )
        r = _ssh_cmd(ssh_port, ssh_key_path, phase2, timeout=1200)
        if r.returncode != 0:
            raise RuntimeError(f"PVE base phase2 failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")

        log.info("Shutting down builder VM cleanly...")
        _ssh_cmd(ssh_port, ssh_key_path, "nohup sh -c 'sleep 1; poweroff' >/dev/null 2>&1 &", timeout=15)
        proc.wait(timeout=120)
    except Exception:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise

    build_qcow2.rename(base_qcow2)
    marker.write_text("v1\n", encoding="utf-8")
    log.info("Baked Proxmox VE + Ceph base image: %s", base_qcow2)
    return base_qcow2
