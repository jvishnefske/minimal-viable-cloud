"""Airgapped provisioning of Fedora CoreOS (k3s) and Ubuntu Core 24 (MicroK8s strict) on Proxmox Ceph RBD."""

from __future__ import annotations

import logging
import subprocess
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path

from harness.config import (
    BUNDLE_VM_DIR,
    CEPH_STORAGE_ID,
    GUEST_FEDORA,
    GUEST_UBUNTU_CORE,
)
from harness.images import create_nocloud_iso
from harness.proxmox import ProxmoxHarness

log = logging.getLogger(__name__)


@dataclass
class GuestCluster:
    distro: str
    vmid: int
    ip: str
    user: str
    k8s_api_port: int
    kubeconfig_path: Path
    api_forward_proc: subprocess.Popen[bytes]


def _wait_guest_ssh(pve: ProxmoxHarness, ip: str, user: str, timeout_s: int = 420) -> None:
    log.info("Waiting for SSH %s@%s ...", user, ip)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = pve.guest_ssh(ip, user, "echo guest-ssh-ok", check=False, timeout=12)
            if r.returncode == 0 and "guest-ssh-ok" in r.stdout:
                log.info("SSH ready on %s@%s", user, ip)
                return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(5)
    raise TimeoutError(f"Timed out waiting for SSH on {user}@{ip}")


def _extract_kubeconfig(
    pve: ProxmoxHarness,
    ip: str,
    user: str,
    remote_kubeconfig_cmd: str,
    remote_api_port: int,
    dest_path: Path,
) -> tuple[Path, subprocess.Popen[bytes]]:
    raw = pve.guest_ssh(ip, user, remote_kubeconfig_cmd, timeout=60).stdout
    local_api_port, fwd_proc = pve.start_port_forward(ip, remote_api_port)

    lines = []
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("server: https://"):
            indent = line[: len(line) - len(line.lstrip())]
            lines.append(f"{indent}server: https://127.0.0.1:{local_api_port}")
        else:
            lines.append(line)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dest_path, fwd_proc


def _attach_imported_disk(pve: ProxmoxHarness, vmid: int, image_remote_path: str, size_gb: int = 24) -> None:
    cmd = textwrap.dedent(
        f"""\
        set -euxo pipefail
        qm importdisk {vmid} {image_remote_path} {CEPH_STORAGE_ID}
        VOL=$(qm config {vmid} | awk '/^unused0:/ {{print $2}}')
        test -n "$VOL"
        qm set {vmid} --scsi0 "$VOL" --boot order=scsi0
        qm resize {vmid} scsi0 {size_gb}G
        """
    )
    pve.pve_ssh(cmd, timeout=300)


def provision_fedora_coreos(pve: ProxmoxHarness, work_dir: Path) -> GuestCluster:
    """Create a Fedora CoreOS VM backed by Ceph RBD on Proxmox, boot with Ignition, and install airgapped k3s."""
    cfg = GUEST_FEDORA
    vmid = int(cfg["vmid"])
    ip = str(cfg["ip"])
    user = str(cfg["user"])

    fcos_img = BUNDLE_VM_DIR / "fedora-coreos-qemu.qcow2"
    pve.destroy_vm(vmid)
    pve.pve_scp(fcos_img, "/tmp/fedora-coreos.qcow2", cache_key="fcos-image")

    # Ignition config requires ZERO internet access
    butane_yaml = textwrap.dedent(
        f"""\
        variant: fcos
        version: 1.5.0
        passwd:
          users:
            - name: {user}
              groups:
                - wheel
                - sudo
              ssh_authorized_keys:
                - {pve.ssh_pubkey}
        storage:
          files:
            - path: /etc/hostname
              mode: 0644
              contents:
                inline: fcos-node
            - path: /etc/selinux/config
              mode: 0644
              overwrite: true
              contents:
                inline: |
                  SELINUX=permissive
                  SELINUXTYPE=targeted
            - path: /etc/sysctl.d/99-k8s.conf
              mode: 0644
              contents:
                inline: |
                  net.ipv4.ip_forward = 1
        """
    )

    ign_file = work_dir / f"fcos-{vmid}.ign"
    ign_file.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["butane", "--pretty", "--strict"],
        input=butane_yaml,
        capture_output=True,
        text=True,
        check=True,
    )
    ign_file.write_text(res.stdout, encoding="utf-8")

    remote_ign = f"/var/lib/vz/snippets/fcos-{vmid}.ign"
    pve.pve_scp(ign_file, remote_ign)

    log.info("Creating Fedora CoreOS VM %d on Proxmox Ceph storage '%s'...", vmid, CEPH_STORAGE_ID)
    pve.pve_ssh(
        f"qm create {vmid} --name {cfg['name']} --memory {cfg['ram_mb']} --cores {cfg['cpus']} "
        f"--cpu host --net0 virtio={cfg['mac']},bridge=vmbr0 --scsihw virtio-scsi-pci "
        f"--serial0 socket --vga serial0"
    )
    _attach_imported_disk(pve, vmid, "/tmp/fedora-coreos.qcow2", size_gb=24)
    pve.pve_ssh(f"qm set {vmid} --args '-fw_cfg name=opt/com.coreos/config,file={remote_ign}'")
    pve.pve_ssh(f"qm start {vmid}")

    _wait_guest_ssh(pve, ip, user, timeout_s=360)

    os_release = pve.guest_ssh(ip, user, "cat /etc/os-release").stdout
    log.info("Fedora CoreOS /etc/os-release:\n%s", os_release.strip())
    assert "Fedora" in os_release and "CoreOS" in os_release

    airgap = pve.airgap_http_base
    oci_files = pve.bundle_manifest["oci_images"]
    oci_import_lines = "\n".join(
        f'curl -fsSL "{airgap}/oci-images/{name}" | sudo /usr/local/bin/k3s ctr images import -'
        for name in oci_files
    )

    log.info("Installing k3s completely airgapped on Fedora CoreOS from %s ...", airgap)
    install_script = textwrap.dedent(
        f"""\
        set -euxo pipefail
        sudo setenforce 0 || true
        sudo mkdir -p /usr/local/bin /var/lib/rancher/k3s/agent/images
        sudo curl -fsSL "{airgap}/k3s/k3s" -o /usr/local/bin/k3s
        sudo chmod +x /usr/local/bin/k3s
        sudo curl -fsSL "{airgap}/k3s/k3s-airgap-images-amd64.tar.zst" \
          -o /var/lib/rancher/k3s/agent/images/k3s-airgap-images-amd64.tar.zst
        curl -fsSL "{airgap}/k3s/k3s-install.sh" -o /tmp/k3s-install.sh
        chmod +x /tmp/k3s-install.sh

        sudo env \
          INSTALL_K3S_SKIP_DOWNLOAD=true \
          INSTALL_K3S_SKIP_SELINUX_RPM=true \
          INSTALL_K3S_EXEC="server --write-kubeconfig-mode=644 --disable=traefik --disable=servicelb --tls-san=127.0.0.1 --tls-san={ip}" \
          sh /tmp/k3s-install.sh

        for i in $(seq 1 60); do
          if sudo /usr/local/bin/k3s kubectl get nodes --no-headers 2>/dev/null | grep -q ' Ready '; then
            break
          fi
          sleep 3
        done
        sudo /usr/local/bin/k3s kubectl get nodes

        # Pre-load all airgap OCI images (Flux, Istio, Tempo, Grafana, Connect RPC services)
        {oci_import_lines}
        """
    )
    pve.guest_ssh(ip, user, install_script, timeout=600)

    kubeconfig_path, fwd_proc = _extract_kubeconfig(
        pve,
        ip,
        user,
        "sudo cat /etc/rancher/k3s/k3s.yaml",
        int(cfg["k8s_api_port"]),
        work_dir / "kubeconfig-fedora-coreos.yaml",
    )
    return GuestCluster(
        distro=str(cfg["distro"]),
        vmid=vmid,
        ip=ip,
        user=user,
        k8s_api_port=int(cfg["k8s_api_port"]),
        kubeconfig_path=kubeconfig_path,
        api_forward_proc=fwd_proc,
    )


def provision_ubuntu_core(pve: ProxmoxHarness, work_dir: Path) -> GuestCluster:
    """Create an Ubuntu Core 24 VM backed by Ceph RBD on Proxmox, seed via NoCloud, and install airgapped MicroK8s."""
    cfg = GUEST_UBUNTU_CORE
    vmid = int(cfg["vmid"])
    ip = str(cfg["ip"])
    user = str(cfg["user"])

    ucore_img = BUNDLE_VM_DIR / "ubuntu-core-24-amd64.img"
    pve.destroy_vm(vmid)
    pve.pve_scp(ucore_img, "/tmp/ubuntu-core-24.img", cache_key="ucore-image")

    cidata_iso = work_dir / f"ucore-{vmid}-cidata.iso"
    user_data = textwrap.dedent(
        f"""\
        #cloud-config
        datasource_list: [NoCloud]
        hostname: ucore-node
        runcmd:
          - [sh, -c, "id {user} >/dev/null 2>&1 || adduser --extrausers --disabled-password --gecos '' --shell /bin/bash {user}"]
          - [sh, -c, "mkdir -p /home/{user}/.ssh && printf '%s\\n' '{pve.ssh_pubkey}' > /home/{user}/.ssh/authorized_keys && chmod 700 /home/{user}/.ssh && chmod 600 /home/{user}/.ssh/authorized_keys && chown -R {user}:{user} /home/{user}/.ssh"]
          - [sh, -c, "mkdir -p /etc/sudoers.d && printf '{user} ALL=(ALL) NOPASSWD:ALL\\n' > /etc/sudoers.d/99-{user} && chmod 440 /etc/sudoers.d/99-{user}"]
        """
    )
    meta_data = f"instance-id: ucore-{vmid}\nlocal-hostname: ucore-node\n"
    create_nocloud_iso(cidata_iso, user_data, meta_data)

    remote_iso = f"/var/lib/vz/template/iso/ucore-{vmid}-cidata.iso"
    pve.pve_scp(cidata_iso, remote_iso)

    log.info("Creating Ubuntu Core 24 VM %d (UEFI/OVMF) on Proxmox Ceph storage '%s'...", vmid, CEPH_STORAGE_ID)
    pve.pve_ssh(
        f"qm create {vmid} --name {cfg['name']} --memory {cfg['ram_mb']} --cores {cfg['cpus']} "
        f"--cpu host --machine q35 --bios ovmf --net0 virtio={cfg['mac']},bridge=vmbr0 "
        f"--scsihw virtio-scsi-pci --serial0 socket --vga serial0"
    )
    pve.pve_ssh(f"qm set {vmid} --efidisk0 {CEPH_STORAGE_ID}:1,efitype=4m,pre-enrolled-keys=0")
    _attach_imported_disk(pve, vmid, "/tmp/ubuntu-core-24.img", size_gb=24)
    pve.pve_ssh(f"qm set {vmid} --ide2 local:iso/ucore-{vmid}-cidata.iso,media=cdrom")
    pve.pve_ssh(f"qm start {vmid}")

    _wait_guest_ssh(pve, ip, user, timeout_s=480)

    os_release = pve.guest_ssh(ip, user, "cat /etc/os-release").stdout
    log.info("Ubuntu Core /etc/os-release:\n%s", os_release.strip())
    assert "Ubuntu Core" in os_release

    airgap = pve.airgap_http_base
    snap_order = pve.bundle_manifest["snap_install_order"]
    oci_files = pve.bundle_manifest["oci_images"]

    snap_install_lines = "\n".join(
        textwrap.dedent(
            f"""\
            curl -fsSL "{airgap}/snaps/{name}.assert" -o "/home/{user}/{name}.assert"
            curl -fsSL "{airgap}/snaps/{name}.snap" -o "/home/{user}/{name}.snap"
            sudo snap ack "/home/{user}/{name}.assert"
            sudo snap install "/home/{user}/{name}.snap"
            rm -f "/home/{user}/{name}.snap" "/home/{user}/{name}.assert"
            """
        )
        for name in snap_order
    )

    oci_import_lines = "\n".join(
        f'curl -fsSL "{airgap}/oci-images/{name}" | sudo microk8s ctr image import -'
        for name in oci_files
    )

    log.info("Installing strictly confined MicroK8s snap + OCI images airgapped on Ubuntu Core 24...")
    install_k8s = textwrap.dedent(
        f"""\
        set -euxo pipefail
        sudo snap wait system seed.loaded

        {snap_install_lines}

        # Wait for MicroK8s containerd socket before importing airgap images
        for i in $(seq 1 60); do
          if sudo microk8s ctr version >/dev/null 2>&1; then
            break
          fi
          sleep 3
        done

        # Pre-load all airgap OCI images (MicroK8s CNI/DNS, Flux, Istio, Tempo, Grafana, Connect RPC)
        {oci_import_lines}

        sudo microk8s status --wait-ready --timeout 240
        sudo microk8s enable dns:10.20.0.1

        for i in $(seq 1 60); do
          if sudo microk8s kubectl get nodes --no-headers 2>/dev/null | grep -q ' Ready ' && \
             sudo microk8s kubectl -n kube-system get pods -l k8s-app=kube-dns --no-headers 2>/dev/null | grep -q 'Running'; then
            break
          fi
          sleep 5
        done
        sudo microk8s kubectl get nodes
        sudo microk8s kubectl -n kube-system get pods
        """
    )
    pve.guest_ssh(ip, user, install_k8s, timeout=720)

    kubeconfig_path, fwd_proc = _extract_kubeconfig(
        pve,
        ip,
        user,
        "sudo microk8s config",
        int(cfg["k8s_api_port"]),
        work_dir / "kubeconfig-ubuntu-core.yaml",
    )
    return GuestCluster(
        distro=str(cfg["distro"]),
        vmid=vmid,
        ip=ip,
        user=user,
        k8s_api_port=int(cfg["k8s_api_port"]),
        kubeconfig_path=kubeconfig_path,
        api_forward_proc=fwd_proc,
    )
