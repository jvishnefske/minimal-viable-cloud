"""Airgapped Proxmox VE + Ceph QEMU/KVM test harness reusable across independent OS tests."""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import socket
import string
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path
from typing import Any

import requests
import urllib3

from harness.config import (
    AIRGAP_RESTRICT_NET,
    BUNDLE_BIN_DIR,
    BUNDLE_K3S_DIR,
    BUNDLE_OCI_DIR,
    BUNDLE_SNAPS_DIR,
    BUNDLE_SSH_DIR,
    BUNDLE_VM_DIR,
    CEPH_POOL_NAME,
    CEPH_STORAGE_ID,
    OUTPUT_DIR,
    PVE_BRIDGE,
    PVE_BRIDGE_IP,
    PVE_CPUS,
    PVE_GIT_PORT,
    PVE_HOSTNAME,
    PVE_OCI_REGISTRY_PORT,
    PVE_PASSWORD_FILE,
    PVE_RAM_MB,
    PVE_SUBNET,
)
from harness.images import ensure_ssh_keypair, load_airgap_manifest, pick_free_port

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
log = logging.getLogger(__name__)

# Serves BOTH Git smart-HTTP repos (/srv/git/*) AND airgapped static artifacts (/airgap/* -> /srv/airgap/*)
GIT_AND_AIRGAP_HTTP_SERVER_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import http.server
    import os
    import shutil
    import socketserver
    import subprocess
    import urllib.parse

    GIT_ROOT = "/srv/git"
    AIRGAP_ROOT = "/srv/airgap"
    GIT_BACKEND = "/usr/lib/git-core/git-http-backend"

    class CombinedHandler(http.server.BaseHTTPRequestHandler):
        def _serve_airgap_file(self, rel_path: str):
            norm = os.path.normpath("/" + rel_path).lstrip("/")
            full_path = os.path.join(AIRGAP_ROOT, norm)
            if not os.path.isfile(full_path):
                self.send_error(404, "Airgap artifact not found")
                return
            size = os.path.getsize(full_path)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(full_path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, length=1024 * 1024)

        def _handle_git(self):
            parsed = urllib.parse.urlsplit(self.path)
            content_len = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(content_len) if content_len > 0 else b""

            env = os.environ.copy()
            env.update({
                "GIT_PROJECT_ROOT": GIT_ROOT,
                "GIT_HTTP_EXPORT_ALL": "1",
                "REQUEST_METHOD": self.command,
                "PATH_INFO": parsed.path,
                "QUERY_STRING": parsed.query,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "REMOTE_ADDR": self.client_address[0],
                "SERVER_PROTOCOL": self.protocol_version,
            })
            proc = subprocess.run([GIT_BACKEND], input=body, capture_output=True, env=env)
            raw = proc.stdout
            sep = b"\\r\\n\\r\\n" if b"\\r\\n\\r\\n" in raw else b"\\n\\n"
            header_blob, _, payload = raw.partition(sep)
            status = 200
            headers = []
            for line in header_blob.decode("iso-8859-1").splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                v = v.strip()
                if k.lower() == "status":
                    status = int(v.split()[0])
                else:
                    headers.append((k.strip(), v))
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path.startswith("/airgap/"):
                self._serve_airgap_file(parsed.path[len("/airgap/"):])
            else:
                self._handle_git()

        def do_POST(self):
            self._handle_git()

        def log_message(self, fmt, *args):
            pass

    class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True

    if __name__ == "__main__":
        with ThreadedTCPServer(("0.0.0.0", int(os.environ.get("GIT_PORT", "8090"))), CombinedHandler) as srv:
            srv.serve_forever()
    """
)


def _generate_random_password(length: int = 24) -> str:
    alphabet = string.ascii_letters + string.digits + "-_@%+=:"
    return "".join(secrets.choice(alphabet) for _ in range(length))


class ProxmoxHarness:
    """Manages an airgapped nested-KVM Proxmox VE instance with Ceph storage."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.session_dir.mkdir(parents=True, exist_ok=True)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        # Validate complete single-folder airgap bundle before booting anything
        self.bundle_manifest = load_airgap_manifest()
        self.ssh_key_path, self.ssh_pubkey = ensure_ssh_keypair(BUNDLE_SSH_DIR)
        self.ssh_port = pick_free_port()
        self.api_port = pick_free_port()
        self.password_file = PVE_PASSWORD_FILE
        self.password: str = ""
        self.api_ticket: str = ""
        self.api_csrf: str = ""

        self._qemu_proc: subprocess.Popen[bytes] | None = None
        self._port_forwards: list[subprocess.Popen[bytes]] = []
        self._uploaded_files: set[str] = set()

    @property
    def api_base(self) -> str:
        return f"https://127.0.0.1:{self.api_port}/api2/json"

    @property
    def airgap_http_base(self) -> str:
        return f"http://{PVE_BRIDGE_IP}:{PVE_GIT_PORT}/airgap"

    @property
    def oci_registry_addr(self) -> str:
        return f"{PVE_BRIDGE_IP}:{PVE_OCI_REGISTRY_PORT}"

    def start(self) -> None:
        base_qcow2 = BUNDLE_VM_DIR / "pve-base.qcow2"

        overlay_qcow2 = self.session_dir / "pve-session.qcow2"
        ceph_osd_qcow2 = self.session_dir / "ceph-osd1.qcow2"
        subprocess.run(
            ["qemu-img", "create", "-f", "qcow2", "-F", "qcow2", "-b", str(base_qcow2), str(overlay_qcow2)],
            check=True,
        )
        subprocess.run(["qemu-img", "create", "-f", "qcow2", str(ceph_osd_qcow2), "40G"], check=True)

        serial_log = self.session_dir / "pve-serial.log"
        restrict_opt = ",restrict=on" if AIRGAP_RESTRICT_NET else ""
        qemu_cmd = [
            "qemu-system-x86_64",
            "-enable-kvm",
            "-cpu",
            "host,+vmx",
            "-smp",
            str(PVE_CPUS),
            "-m",
            str(PVE_RAM_MB),
            "-drive",
            f"file={overlay_qcow2},if=virtio,cache=writeback,format=qcow2",
            "-drive",
            f"file={ceph_osd_qcow2},if=virtio,cache=writeback,format=qcow2",
            "-netdev",
            (
                f"user,id=net0,net=10.0.2.0/24{restrict_opt},"
                f"hostfwd=tcp:127.0.0.1:{self.ssh_port}-:22,"
                f"hostfwd=tcp:127.0.0.1:{self.api_port}-:8006"
            ),
            "-device",
            "virtio-net-pci,netdev=net0",
            "-serial",
            f"file:{serial_log}",
            "-display",
            "none",
        ]
        log.info(
            "Starting airgapped Proxmox VE VM (ssh=127.0.0.1:%d, api=https://127.0.0.1:%d, restrict=%s, ram=%dMiB, cpus=%d)",
            self.ssh_port,
            self.api_port,
            AIRGAP_RESTRICT_NET,
            PVE_RAM_MB,
            PVE_CPUS,
        )
        self._qemu_proc = subprocess.Popen(qemu_cmd)

        self._wait_pve_ssh(timeout_s=240)
        self._wait_pve_services(timeout_s=180)
        self._configure_random_password_and_auth()
        self._configure_networking_and_http_server()
        self._stage_airgap_artifacts_on_pve()
        self._configure_ceph()

    def stop(self) -> None:
        for pf in self._port_forwards:
            if pf.poll() is None:
                pf.terminate()
                try:
                    pf.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pf.kill()
        self._port_forwards.clear()

        if self._qemu_proc is not None and self._qemu_proc.poll() is None:
            log.info("Shutting down Proxmox VE VM...")
            try:
                self.pve_ssh("nohup sh -c 'sleep 1; poweroff' >/dev/null 2>&1 &", check=False, timeout=10)
                self._qemu_proc.wait(timeout=45)
            except Exception:
                self._qemu_proc.terminate()
                try:
                    self._qemu_proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self._qemu_proc.kill()
        self._qemu_proc = None
        # Clean up large disposable overlay disks from session dir
        for disk in (self.session_dir / "pve-session.qcow2", self.session_dir / "ceph-osd1.qcow2"):
            if disk.exists():
                disk.unlink()

    def _ssh_base_args(self) -> list[str]:
        return [
            "-i",
            str(self.ssh_key_path),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "BatchMode=yes",
            "-o",
            "LogLevel=ERROR",
        ]

    def pve_ssh(self, cmd: str, *, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            ["ssh", *self._ssh_base_args(), "-p", str(self.ssh_port), "root@127.0.0.1", cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and res.returncode != 0:
            raise RuntimeError(
                f"Proxmox SSH command failed (rc={res.returncode}): {cmd}\n"
                f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        return res

    def pve_scp(self, local_path: Path, remote_path: str, *, cache_key: str | None = None) -> None:
        if cache_key and cache_key in self._uploaded_files:
            return
        log.info("Copying %s -> pve:%s", local_path.name, remote_path)
        subprocess.run(
            [
                "scp",
                *self._ssh_base_args(),
                "-P",
                str(self.ssh_port),
                str(local_path),
                f"root@127.0.0.1:{remote_path}",
            ],
            check=True,
        )
        if cache_key:
            self._uploaded_files.add(cache_key)

    def _proxy_jump_arg(self) -> str:
        return (
            f"ssh -i {self.ssh_key_path} -p {self.ssh_port} "
            f"-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "
            f"-W %h:%p root@127.0.0.1"
        )

    def guest_ssh(
        self,
        guest_ip: str,
        user: str,
        cmd: str,
        *,
        check: bool = True,
        timeout: int = 300,
    ) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [
                "ssh",
                *self._ssh_base_args(),
                "-o",
                f"ProxyCommand={self._proxy_jump_arg()}",
                f"{user}@{guest_ip}",
                cmd,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and res.returncode != 0:
            raise RuntimeError(
                f"Guest SSH ({user}@{guest_ip}) failed (rc={res.returncode}): {cmd}\n"
                f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        return res

    def guest_scp(self, guest_ip: str, user: str, local_path: Path, remote_path: str) -> None:
        log.info("Copying %s -> %s@%s:%s", local_path.name, user, guest_ip, remote_path)
        subprocess.run(
            [
                "scp",
                *self._ssh_base_args(),
                "-o",
                f"ProxyCommand={self._proxy_jump_arg()}",
                str(local_path),
                f"{user}@{guest_ip}:{remote_path}",
            ],
            check=True,
        )

    def start_port_forward(self, target_host: str, target_port: int) -> tuple[int, subprocess.Popen[bytes]]:
        local_port = pick_free_port()
        proc = subprocess.Popen(
            [
                "ssh",
                *self._ssh_base_args(),
                "-p",
                str(self.ssh_port),
                "-N",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{local_port}:{target_host}:{target_port}",
                "root@127.0.0.1",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._port_forwards.append(proc)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise RuntimeError(f"SSH port forward failed: {err}")
            try:
                with socket.create_connection(("127.0.0.1", local_port), timeout=1):
                    return local_port, proc
            except OSError:
                time.sleep(0.3)
        return local_port, proc

    def stop_port_forward(self, proc: subprocess.Popen[bytes]) -> None:
        if proc in self._port_forwards:
            self._port_forwards.remove(proc)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _wait_pve_ssh(self, timeout_s: int = 240) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._qemu_proc and self._qemu_proc.poll() is not None:
                raise RuntimeError(f"Proxmox QEMU exited unexpectedly with code {self._qemu_proc.returncode}")
            try:
                r = self.pve_ssh("echo pve-ssh-ok", check=False, timeout=10)
                if r.returncode == 0 and "pve-ssh-ok" in r.stdout:
                    return
            except subprocess.TimeoutExpired:
                pass
            time.sleep(3)
        raise TimeoutError("Timed out waiting for Proxmox VE SSH")

    def _wait_pve_services(self, timeout_s: int = 180) -> None:
        log.info("Waiting for Proxmox VE services (pve-cluster, pvedaemon, pveproxy)...")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            r = self.pve_ssh(
                "systemctl is-active pve-cluster pvedaemon pveproxy && ss -tln | grep -q ':8006'",
                check=False,
                timeout=15,
            )
            if r.returncode == 0:
                log.info("Proxmox VE services are active.")
                return
            time.sleep(3)
        raise TimeoutError("Timed out waiting for Proxmox VE services to become active")

    def _configure_random_password_and_auth(self) -> None:
        self.password = _generate_random_password(24)
        self.password_file.write_text(self.password + "\n", encoding="utf-8")
        os.chmod(self.password_file, 0o600)
        log.info("Saved random Proxmox PVE root password to %s", self.password_file)

        saved_password = self.password_file.read_text(encoding="utf-8").strip()
        assert saved_password == self.password and len(saved_password) >= 20

        subprocess.run(
            ["ssh", *self._ssh_base_args(), "-p", str(self.ssh_port), "root@127.0.0.1", "chpasswd"],
            input=f"root:{saved_password}\n",
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )

        deadline = time.monotonic() + 60
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                resp = requests.post(
                    f"{self.api_base}/access/ticket",
                    data={"username": "root@pam", "password": saved_password},
                    verify=False,
                    timeout=10,
                )
                resp.raise_for_status()
                data = resp.json()["data"]
                self.api_ticket = data["ticket"]
                self.api_csrf = data["CSRFPreventionToken"]
                ver = self.api_get("/version")
                log.info(
                    "Authenticated to Proxmox VE API with random password (PVE %s)",
                    ver.get("version", "unknown"),
                )
                return
            except Exception as exc:
                last_err = exc
                time.sleep(2)
        raise RuntimeError(f"Failed to authenticate to Proxmox VE API: {last_err}")

    def api_get(self, path: str) -> Any:
        resp = requests.get(
            f"{self.api_base}{path}",
            cookies={"PVEAuthCookie": self.api_ticket},
            verify=False,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["data"]

    def _configure_networking_and_http_server(self) -> None:
        log.info("Configuring vmbr0 DHCP (dnsmasq) and local Git + Airgap HTTP server on Proxmox...")
        http_script_local = self.session_dir / "mvc-git-http.py"
        http_script_local.write_text(GIT_AND_AIRGAP_HTTP_SERVER_SCRIPT, encoding="utf-8")
        self.pve_scp(http_script_local, "/usr/local/bin/mvc-git-http.py")

        setup_net = textwrap.dedent(
            f"""\
            set -euxo pipefail
            sysctl -w net.ipv4.ip_forward=1
            UPLINK=$(ip route show default | awk '{{print $5; exit}}' || true)

            ip link show {PVE_BRIDGE} >/dev/null 2>&1 || ip link add name {PVE_BRIDGE} type bridge
            ip addr show dev {PVE_BRIDGE} | grep -q '{PVE_BRIDGE_IP}/24' || ip addr add {PVE_BRIDGE_IP}/24 dev {PVE_BRIDGE}
            ip link set {PVE_BRIDGE} up

            if [ -n "$UPLINK" ]; then
              iptables -t nat -C POSTROUTING -s {PVE_SUBNET} -o "$UPLINK" -j MASQUERADE 2>/dev/null || \
                iptables -t nat -A POSTROUTING -s {PVE_SUBNET} -o "$UPLINK" -j MASQUERADE
              iptables -C FORWARD -i {PVE_BRIDGE} -o "$UPLINK" -j ACCEPT 2>/dev/null || \
                iptables -A FORWARD -i {PVE_BRIDGE} -o "$UPLINK" -j ACCEPT
              iptables -C FORWARD -i "$UPLINK" -o {PVE_BRIDGE} -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || \
                iptables -A FORWARD -i "$UPLINK" -o {PVE_BRIDGE} -m state --state RELATED,ESTABLISHED -j ACCEPT
            fi

            systemctl restart dnsmasq

            git config --system --add safe.directory '*' || true
            chmod +x /usr/local/bin/mvc-git-http.py
            mkdir -p /srv/git /srv/airgap/k3s /srv/airgap/snaps /srv/airgap/oci-images
            cat > /etc/systemd/system/mvc-git-http.service <<'UNIT'
            [Unit]
            Description=MVC Git and Airgap HTTP Server
            After=network.target

            [Service]
            Type=simple
            Environment=GIT_PORT={PVE_GIT_PORT}
            ExecStart=/usr/bin/python3 /usr/local/bin/mvc-git-http.py
            Restart=always

            [Install]
            WantedBy=multi-user.target
            UNIT
            systemctl daemon-reload
            systemctl restart mvc-git-http.service
            sleep 1
            ss -tln | grep -q ':{PVE_GIT_PORT}'

            # Enable Proxmox 'import' content on 'local' storage for Terraform disk import_from
            mkdir -p /var/lib/vz/import
            pvesm set local --content images,iso,vztmpl,snippets,backup,rootdir,import
            """
        )
        self.pve_ssh(setup_net, timeout=120)

    def _stage_airgap_artifacts_on_pve(self) -> None:
        """Stream k3s, snaps, OCI images, offline manifests, guest import images, and OCI registry onto Proxmox."""
        log.info("Staging airgap binary artifacts onto Proxmox internal HTTP server (/srv/airgap)...")
        bundle_root = BUNDLE_OCI_DIR.parent
        tar_proc = subprocess.Popen(
            ["tar", "-cf", "-", "-C", str(bundle_root), "k3s", "snaps", "oci-images", "manifests"],
            stdout=subprocess.PIPE,
        )
        ssh_proc = subprocess.Popen(
            [
                "ssh",
                *self._ssh_base_args(),
                "-p",
                str(self.ssh_port),
                "root@127.0.0.1",
                "tar -xf - -C /srv/airgap",
            ],
            stdin=tar_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert tar_proc.stdout is not None
        tar_proc.stdout.close()
        out, err = ssh_proc.communicate(timeout=300)
        tar_rc = tar_proc.wait(timeout=30)
        if tar_rc != 0 or ssh_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to stage airgap artifacts on Proxmox (tar_rc={tar_rc}, ssh_rc={ssh_proc.returncode}): "
                f"{err.decode('utf-8', errors='replace')} {out.decode('utf-8', errors='replace')}"
            )

        # Stage guest OS images into Proxmox `local:import` for Terraform `bpg/proxmox` import_from
        self.pve_scp(BUNDLE_VM_DIR / "fedora-coreos-qemu.qcow2", "/var/lib/vz/import/fedora-coreos.qcow2", cache_key="import-fcos")
        self.pve_scp(BUNDLE_VM_DIR / "ubuntu-core-24-amd64.img", "/var/lib/vz/import/ubuntu-core-24.raw", cache_key="import-ucore")

        # Install & start airgapped CNCF OCI Distribution v2 registry (for gitless Flux OCIRepository)
        self.pve_scp(BUNDLE_BIN_DIR / "registry", "/usr/local/bin/registry", cache_key="oci-registry-bin")
        reg_setup = textwrap.dedent(
            f"""\
            set -euxo pipefail
            chmod +x /usr/local/bin/registry
            mkdir -p /etc/mvc-registry /var/lib/mvc-registry
            cat > /etc/mvc-registry/config.yml <<'REGCFG'
            version: 0.1
            log:
              level: warn
            storage:
              filesystem:
                rootdirectory: /var/lib/mvc-registry
            http:
              addr: 0.0.0.0:{PVE_OCI_REGISTRY_PORT}
            REGCFG

            cat > /etc/systemd/system/mvc-oci-registry.service <<'REGUNIT'
            [Unit]
            Description=MVC Airgapped OCI Distribution Registry (Gitless Flux)
            After=network.target

            [Service]
            Type=simple
            ExecStart=/usr/local/bin/registry serve /etc/mvc-registry/config.yml
            Restart=always

            [Install]
            WantedBy=multi-user.target
            REGUNIT

            systemctl daemon-reload
            systemctl restart mvc-oci-registry.service
            sleep 1
            curl -fsS http://127.0.0.1:{PVE_OCI_REGISTRY_PORT}/v2/
            """
        )
        self.pve_ssh(reg_setup, timeout=60)
        log.info("Airgap artifacts staged at %s and OCI registry live at %s", self.airgap_http_base, self.oci_registry_addr)

    def _configure_ceph(self) -> None:
        log.info("Initializing Ceph cluster + OSD + RBD pool '%s' on Proxmox VE...", CEPH_POOL_NAME)
        ceph_setup = textwrap.dedent(
            f"""\
            set -euxo pipefail
            lsblk -o NAME,SIZE,TYPE
            test -b /dev/vdb

            pveceph init --network {PVE_SUBNET}
            # Configure single-node Ceph defaults directly in /etc/pve/ceph.conf before starting MON
            sed -i 's/osd_pool_default_size = .*/osd_pool_default_size = 1/' /etc/pve/ceph.conf
            sed -i 's/osd_pool_default_min_size = .*/osd_pool_default_min_size = 1/' /etc/pve/ceph.conf
            cat >> /etc/pve/ceph.conf <<'CEPHCONF'
            osd_pool_default_size = 1
            osd_pool_default_min_size = 1
            osd_crush_chooseleaf_type = 0
            mon_warn_on_pool_no_redundancy = false
            mon_allow_pool_size_one = true
            CEPHCONF

            pveceph mon create
            test -d /var/lib/ceph/mgr/ceph-{PVE_HOSTNAME} || pveceph mgr create
            sleep 2

            ceph config set global osd_pool_default_size 1
            ceph config set global osd_pool_default_min_size 1
            ceph config set global osd_crush_chooseleaf_type 0
            ceph config set global mon_warn_on_pool_no_redundancy false
            ceph config set global mon_allow_pool_size_one true

            pveceph osd create /dev/vdb

            for i in $(seq 1 60); do
              if ceph osd stat | grep -qE '1 up.*1 in'; then
                break
              fi
              sleep 2
            done
            ceph osd stat | grep -qE '1 up.*1 in'

            pveceph pool create {CEPH_POOL_NAME} --size 1 --min_size 1 --pg_num 32 --add_storages 1
            ceph osd pool set {CEPH_POOL_NAME} size 1 --yes-i-really-mean-it
            ceph osd pool set {CEPH_POOL_NAME} min_size 1
            pvesm status | grep -q '^{CEPH_STORAGE_ID} ' || \
              pvesm add rbd {CEPH_STORAGE_ID} --pool {CEPH_POOL_NAME} --content images,rootdir --krbd 0

            for i in $(seq 1 30); do
              if ceph -s | grep -q 'active+clean'; then
                break
              fi
              sleep 2
            done

            ceph -s
            pvesm status
            """
        )
        res = self.pve_ssh(ceph_setup, timeout=360)
        log.info("Ceph initialized successfully:\n%s", "\n".join(res.stdout.splitlines()[-20:]))

        storages = self.api_get(f"/nodes/{PVE_HOSTNAME}/storage")
        rbd_storages = [s for s in storages if s.get("storage") == CEPH_STORAGE_ID and s.get("type") == "rbd"]
        if not rbd_storages:
            raise RuntimeError(f"Expected Proxmox RBD storage '{CEPH_STORAGE_ID}' not found in API: {storages}")
        log.info("Verified Ceph RBD storage '%s' active via Proxmox API.", CEPH_STORAGE_ID)

    def publish_git_repo(self, repo_name: str, source_dir: Path) -> str:
        """Create a bare Git repository from source_dir and serve it via Proxmox Git HTTP server."""
        with tempfile.TemporaryDirectory(prefix=f"git_{repo_name}_") as td:
            td_path = Path(td)
            work_dir = td_path / "work"
            bare_dir = td_path / f"{repo_name}.git"
            tar_file = td_path / f"{repo_name}.git.tar"

            shutil.copytree(source_dir, work_dir)
            git_env = os.environ.copy()
            git_env.update(
                {
                    "GIT_AUTHOR_NAME": "mvc-pytest",
                    "GIT_AUTHOR_EMAIL": "mvc@local",
                    "GIT_COMMITTER_NAME": "mvc-pytest",
                    "GIT_COMMITTER_EMAIL": "mvc@local",
                }
            )
            subprocess.run(["git", "init", "-b", "main"], cwd=str(work_dir), env=git_env, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "add", "."], cwd=str(work_dir), env=git_env, check=True)
            subprocess.run(["git", "commit", "-m", f"Deploy {repo_name} via Flux"], cwd=str(work_dir), env=git_env, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "clone", "--bare", str(work_dir), str(bare_dir)], env=git_env, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", f"--git-dir={bare_dir}", "update-server-info"], check=True)
            subprocess.run(["tar", "-cf", str(tar_file), "-C", str(td_path), f"{repo_name}.git"], check=True)

            remote_tar = f"/tmp/{repo_name}.git.tar"
            self.pve_scp(tar_file, remote_tar)
            self.pve_ssh(
                f"rm -rf /srv/git/{repo_name}.git && tar -xf {remote_tar} -C /srv/git && "
                f"chown -R root:root /srv/git/{repo_name}.git && rm -f {remote_tar}"
            )

        url = f"http://{PVE_BRIDGE_IP}:{PVE_GIT_PORT}/{repo_name}.git"
        log.info("Published GitOps repository at %s", url)
        return url

    def destroy_vm(self, vmid: int) -> None:
        log.info("Cleaning up Proxmox VM %d...", vmid)
        self.pve_ssh(
            f"if qm status {vmid} >/dev/null 2>&1; then "
            f"qm stop {vmid} --skiplock 1 || true; "
            f"sleep 2; "
            f"qm destroy {vmid} --purge 1 --destroy-unreferenced-disks 1 || true; "
            f"fi",
            check=False,
            timeout=120,
        )
