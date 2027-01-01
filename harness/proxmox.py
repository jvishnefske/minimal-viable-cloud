"""Airgapped Proxmox VE + Ceph QEMU/KVM test harness reusable across independent OS tests."""

from __future__ import annotations

import atexit
import collections
import ctypes
import logging
import math
import os
import re
import secrets
import shutil
import signal
import socket
import string
import subprocess
import textwrap
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from harness.config import (
    AIRGAP_RESTRICT_NET,
    BUNDLE_BIN_DIR,
    BUNDLE_OCI_DIR,
    BUNDLE_SSH_DIR,
    BUNDLE_VM_DIR,
    CEPH_POOL_NAME,
    CEPH_STORAGE_ID,
    DNSMASQ_CONF_MARKER,
    OUTPUT_DIR,
    PVE_BRIDGE,
    PVE_BRIDGE_IP,
    PVE_CPUS,
    PVE_FQDN,
    PVE_GIT_PORT,
    PVE_HA_LB_PORT,
    PVE_HOSTNAME,
    PVE_OCI_REGISTRY_PORT,
    PVE_PASSWORD_FILE,
    PVE_PREFIX_LEN,
    PVE_RAM_MB,
    PVE_SUBNET,
    with_dnsmasq_conf,
)
from harness.images import ensure_ssh_keypair, load_airgap_manifest, pick_free_port
from harness.tls import SessionPki, create_session_pki
from harness.waiting import drain_stream_async, wait_for_file_log, wait_for_log
from services.build_oci import (
    IMAGE_REF,
    SERVICE_IMAGE_TAR,
    build_service_image_tar,
    read_docker_archive_repo_tags,
)

log = logging.getLogger(__name__)

# Real-path stdlib HTTPS server copied to the Proxmox node; serves /airgap/* -> /srv/airgap/* to nested VMs.
AIRGAP_SERVER_SOURCE = Path(__file__).resolve().parent / "airgap_http_server.py"
PVE_ROOT_SSH = "root@127.0.0.1"
PVE_TLS_DIR = "/etc/mvc-airgap"

# Bash helpers for the Ceph bring-up script. ``ceph_wait`` re-runs a check on every ``ceph -w``
# cluster-log line AND at least every RECHECK_S seconds: PG state changes (e.g. to active+clean)
# are not written to the cluster log, so a wait that re-checks only on new ``ceph -w`` lines can
# miss a healthy cluster and time out. The cadence is a ``read -t`` bound on the watch stream,
# not a sleep; if ``ceph -w`` ends, the cadence continues on an idle fd. The watcher is always
# killed and its fd closed so no orphan keeps the SSH channel open.
CEPH_RECHECK_S = 5
CEPH_WAIT_SH = textwrap.dedent(
    """\
    # Match captured output: `cmd | grep -q` under pipefail can fail on the producer's SIGPIPE.
    ceph_osd_up() { [[ $(ceph osd stat) =~ 1\\ up.*1\\ in ]]; }
    ceph_pgs_clean() { [[ $(ceph -s) == *active+clean* ]]; }
    # usage: ceph_wait TIMEOUT_S RECHECK_S CHECK_FN
    ceph_wait() {
      local -
      set +x
      local timeout_s=$1 recheck_s=$2 check=$3 end rc watch_fd watch_pid _line
      end=$((SECONDS + timeout_s))
      "$check" && return 0
      exec {watch_fd}< <(exec ceph -w 2>/dev/null)
      watch_pid=$!
      while :; do
        if "$check"; then rc=0; break; fi
        if [ "$SECONDS" -ge "$end" ]; then rc=1; break; fi
        if read -r -t "$recheck_s" _line <&"$watch_fd"; then
          :
        elif [ $? -le 128 ]; then
          # ceph -w ended (EOF): keep the re-check cadence on an fd that never delivers data.
          exec {watch_fd}<&-
          exec {watch_fd}<> <(:)
        fi
      done
      exec {watch_fd}<&-
      kill "$watch_pid" 2>/dev/null || true
      wait "$watch_pid" 2>/dev/null || true
      [ "$rc" -eq 0 ] || echo "ceph_wait: $check not satisfied within ${timeout_s}s" >&2
      return "$rc"
    }
    """
)


# ssh failures a fresh port cannot fix: raise at once instead of retrying until the deadline.
_FATAL_SSH_ERRORS = re.compile(
    r"Permission denied|Host key verification failed|Could not resolve|Bad (?:local|remote) forwarding"
)


class _RetryableForwardError(Exception):
    """One SSH port-forward attempt failed in a way a new port or connection may fix."""


def _generate_random_password(length: int = 24) -> str:
    alphabet = string.ascii_letters + string.digits + "-_@%+=:"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _write_secret_file(path: Path, secret_text: str) -> None:
    """Atomically create/overwrite a secret file with 0o600 permissions from creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (secret_text + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def _set_pdeathsig_sigterm() -> None:
    """Ask Linux kernel to SIGTERM child QEMU process if parent pytest process dies."""
    pr_set_pdeathsig = 1
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.prctl(pr_set_pdeathsig, signal.SIGTERM)
    except OSError:
        pass


def _terminate_proc(proc: subprocess.Popen[Any] | None, *, timeout: int = 10) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


class ProxmoxHarness:
    """Manages an airgapped nested-KVM Proxmox VE instance with Ceph storage."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.session_dir.mkdir(parents=True, exist_ok=True)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        self.bundle_manifest = load_airgap_manifest()
        oci_images = list(self.bundle_manifest.get("oci_images", []))
        if SERVICE_IMAGE_TAR not in oci_images:
            oci_images.append(SERVICE_IMAGE_TAR)
            self.bundle_manifest["oci_images"] = sorted(oci_images)
        self.ssh_key_path, self.ssh_pubkey = ensure_ssh_keypair(BUNDLE_SSH_DIR)
        self.ssh_port = pick_free_port()
        self.api_port = pick_free_port()
        self.password_file = PVE_PASSWORD_FILE
        self.password: str = ""
        self.api_ticket: str = ""

        self._qemu_proc: subprocess.Popen[bytes] | None = None
        self._port_forwards: list[subprocess.Popen[bytes]] = []
        self._uploaded_files: set[str] = set()
        self._pki: SessionPki | None = None
        self._service_image_tar: Path | None = None
        atexit.register(self._atexit_cleanup)

    @property
    def api_base(self) -> str:
        return f"https://127.0.0.1:{self.api_port}/api2/json"

    @property
    def airgap_http_base(self) -> str:
        return f"https://{PVE_BRIDGE_IP}:{PVE_GIT_PORT}/airgap"

    @property
    def ca_cert_path(self) -> Path:
        """Session CA that signed the airgap server and Proxmox API certificates."""
        return self.pki.ca_cert

    @property
    def airgap_ca_pem(self) -> str:
        return self.pki.ca_pem()

    @property
    def oci_registry_addr(self) -> str:
        return f"{PVE_BRIDGE_IP}:{PVE_OCI_REGISTRY_PORT}"

    @property
    def pki(self) -> SessionPki:
        if self._pki is None:
            raise RuntimeError("Session TLS material is created by start(); call it first")
        return self._pki

    def _atexit_cleanup(self) -> None:
        for pf in self._port_forwards:
            _terminate_proc(pf, timeout=3)
        self._port_forwards.clear()
        _terminate_proc(self._qemu_proc, timeout=5)
        self._qemu_proc = None

    def _prepare_session_service_image(self) -> Path:
        """Build the current checkout's service OCI tarball into session_dir and verify its tag."""
        svc_tar = self.session_dir / SERVICE_IMAGE_TAR
        build_service_image_tar(svc_tar, bin_dir=self.session_dir / "service-bin")
        tags = read_docker_archive_repo_tags(svc_tar)
        if IMAGE_REF not in tags:
            raise RuntimeError(f"Service OCI archive {svc_tar} missing expected ref {IMAGE_REF}; found {sorted(tags)}")
        log.info("Built session service OCI archive %s (%s)", svc_tar, IMAGE_REF)
        return svc_tar

    def start(self) -> None:
        self._service_image_tar = self._prepare_session_service_image()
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
        self._qemu_proc = subprocess.Popen(qemu_cmd, preexec_fn=_set_pdeathsig_sigterm)

        self._wait_pve_ssh(timeout_s=240)
        self._wait_pve_services(timeout_s=180)
        self._configure_tls()
        self._configure_random_password_and_auth()
        self._configure_networking_and_http_server()
        self._stage_airgap_artifacts_on_pve()
        self._configure_ceph()

    def stop(self) -> None:
        for pf in self._port_forwards:
            _terminate_proc(pf, timeout=5)
        self._port_forwards.clear()

        if self._qemu_proc is not None and self._qemu_proc.poll() is None:
            log.info("Shutting down Proxmox VE VM...")
            try:
                self.pve_ssh("systemctl poweroff --no-block", check=False, timeout=10)
                self._qemu_proc.wait(timeout=45)
            except Exception:
                _terminate_proc(self._qemu_proc, timeout=15)
        self._qemu_proc = None
        for disk in (
            self.session_dir / "pve-session.qcow2",
            self.session_dir / "ceph-osd1.qcow2",
            self.session_dir / SERVICE_IMAGE_TAR,
        ):
            if disk.exists():
                disk.unlink()
        shutil.rmtree(self.session_dir / "service-bin", ignore_errors=True)

    def _ssh_base_args(self) -> list[str]:
        return [
            "-F",
            "/dev/null",
            "-i",
            str(self.ssh_key_path),
            "-o",
            "IdentitiesOnly=yes",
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
            ["ssh", *self._ssh_base_args(), "-p", str(self.ssh_port), PVE_ROOT_SSH, cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and res.returncode != 0:
            raise RuntimeError(
                f"Proxmox SSH command failed (rc={res.returncode}): {cmd}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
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
                f"{PVE_ROOT_SSH}:{remote_path}",
            ],
            check=True,
        )
        if cache_key:
            self._uploaded_files.add(cache_key)

    def _proxy_jump_arg(self) -> str:
        return (
            f"ssh -F /dev/null -i {self.ssh_key_path} -p {self.ssh_port} "
            f"-o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "
            f"-W %h:%p {PVE_ROOT_SSH}"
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

    def start_port_forward(
        self,
        target_host: str,
        target_port: int,
        *,
        timeout_s: float = 45.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> tuple[int, subprocess.Popen[bytes]]:
        """Forward a free local port to ``target_host:target_port`` through the Proxmox node.

        ``pick_free_port`` releases its probe socket before ssh binds, and an ssh forwarder can die
        right after logging "Local forwarding listening" (seen under heavy host load as
        ConnectionRefused on the local port). Either way the attempt is torn down and retried on a
        fresh port until ``timeout_s``; failures that a retry cannot fix (e.g. auth) raise at once.
        """
        deadline = clock() + timeout_s
        failures: list[str] = []
        while True:
            remaining = deadline - clock()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out establishing SSH port forward to {target_host}:{target_port} "
                    f"within {timeout_s}s; attempts: {'; '.join(failures) or 'none'}"
                )
            local_port = pick_free_port()
            try:
                return local_port, self._start_port_forward_once(local_port, target_host, target_port, remaining)
            except _RetryableForwardError as exc:
                failures.append(f"127.0.0.1:{local_port}: {exc}")
                log.warning("SSH port forward attempt failed, retrying on a new port: %s", failures[-1])

    def _start_port_forward_once(
        self, local_port: int, target_host: str, target_port: int, timeout_s: float
    ) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            [
                "ssh",
                "-o",
                "LogLevel=DEBUG1",
                *self._ssh_base_args(),
                "-p",
                str(self.ssh_port),
                "-N",
                "-o",
                "ExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{local_port}:{target_host}:{target_port}",
                PVE_ROOT_SSH,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._port_forwards.append(proc)
        assert proc.stderr is not None
        seen: collections.deque[str] = collections.deque(maxlen=20)
        stage = "waiting for ssh to report the local listener"
        try:
            wait_for_log(
                proc.stderr,
                r"Local forwarding listening on|Entering interactive session",
                timeout_s=min(15.0, timeout_s),
                on_line=seen.append,
            )
            # The log line means ssh listened once; probe that the listener is still there.
            stage = "probing the local listener"
            with socket.create_connection(("127.0.0.1", local_port), timeout=5):
                pass
        except OSError as exc:  # TimeoutError, ConnectionRefusedError, ...
            self.stop_port_forward(proc)
            exit_code = proc.poll()
            rest = proc.stderr.read().decode("utf-8", errors="replace")
            detail = " | ".join([*seen, *rest.splitlines()][-10:])
            message = f"{type(exc).__name__} {stage} (ssh exit={exit_code}); ssh stderr: {detail}"
            if _FATAL_SSH_ERRORS.search(detail):
                raise RuntimeError(f"SSH port forward failed: {message}") from exc
            raise _RetryableForwardError(message) from exc
        drain_stream_async(proc.stderr)
        return proc

    def stop_port_forward(self, proc: subprocess.Popen[bytes]) -> None:
        if proc in self._port_forwards:
            self._port_forwards.remove(proc)
        _terminate_proc(proc, timeout=5)

    def _check_qemu_alive(self) -> None:
        if self._qemu_proc and self._qemu_proc.poll() is not None:
            raise RuntimeError(f"Proxmox QEMU exited unexpectedly with code {self._qemu_proc.returncode}")

    def _pve_ssh_ready(self, timeout_s: float) -> bool:
        try:
            r = self.pve_ssh("echo pve-ssh-ok", check=False, timeout=max(1, min(10, math.ceil(timeout_s))))
        except subprocess.TimeoutExpired:
            return False
        return r.returncode == 0 and "pve-ssh-ok" in r.stdout

    def _wait_pve_ssh(
        self,
        timeout_s: float = 240,
        *,
        recheck_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Wait for root SSH on the Proxmox VM, bounded only by ``timeout_s``.

        After the serial ``login:`` prompt, each failed SSH attempt is retried on the next serial
        console output or after ``recheck_s`` of console silence, whichever comes first. The
        deadline, not an attempt count, ends the wait, so a chatty console cannot exhaust it early.
        """
        serial_log = self.session_dir / "pve-serial.log"
        deadline = clock() + timeout_s
        wait_for_file_log(
            serial_log,
            r"login:",
            timeout_s=timeout_s,
            clock=clock,
            abort_check=self._check_qemu_alive,
        )
        attempts = 0
        while True:
            self._check_qemu_alive()
            offset = serial_log.stat().st_size if serial_log.exists() else 0
            attempts += 1
            if self._pve_ssh_ready(deadline - clock()):
                return
            remaining = deadline - clock()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for Proxmox VE SSH within {timeout_s}s ({attempts} attempts)")
            try:
                wait_for_file_log(
                    serial_log,
                    r".+",
                    timeout_s=min(recheck_s, remaining),
                    start_offset=offset,
                    clock=clock,
                    abort_check=self._check_qemu_alive,
                )
            except TimeoutError:
                pass  # quiet console: re-check SSH on the cadence

    def _wait_pve_services(self, timeout_s: int = 180) -> None:
        log.info("Waiting for Proxmox VE services (pve-cluster, pvedaemon, pveproxy)...")
        wait_script = textwrap.dedent(
            f"""\
            set -euo pipefail
            check_ready() {{
              systemctl is-active --quiet pve-cluster pvedaemon pveproxy && ss -tln | grep -q ':8006'
            }}
            if ! check_ready; then
              timeout {timeout_s} bash -c '
                exec 3< <(exec journalctl -u pve-cluster -u pvedaemon -u pveproxy -f -n 20 --no-pager)
                pid=$!
                trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
                while read -r _line <&3; do
                  if systemctl is-active --quiet pve-cluster pvedaemon pveproxy && ss -tln | grep -q ":8006"; then
                    exit 0
                  fi
                done
                exit 1
              '
            fi
            check_ready
            """
        )
        r = self.pve_ssh(wait_script, check=False, timeout=timeout_s + 15)
        if r.returncode == 0:
            log.info("Proxmox VE services are active.")
            return
        raise TimeoutError(f"Timed out waiting for Proxmox VE services to become active: {r.stderr.strip()}")

    def _configure_tls(self) -> None:
        """Issue session certificates and install them for pveproxy and the airgap artifact server."""
        self._pki = create_session_pki(
            self.session_dir / "tls",
            airgap_ip=PVE_BRIDGE_IP,
            pve_hostname=PVE_HOSTNAME,
            pve_fqdn=PVE_FQDN,
        )
        pki = self._pki
        self.pve_ssh(f"install -d -m 0700 {PVE_TLS_DIR}", timeout=30)
        uploads = {
            pki.ca_cert: f"{PVE_TLS_DIR}/ca.pem",
            pki.airgap_server.cert: f"{PVE_TLS_DIR}/airgap-server.pem",
            pki.airgap_server.key: f"{PVE_TLS_DIR}/airgap-server.key",
            pki.pve_api.cert: f"{PVE_TLS_DIR}/pve-api.pem",
            pki.pve_api.key: f"{PVE_TLS_DIR}/pve-api.key",
        }
        for local, remote in uploads.items():
            self.pve_scp(local, remote)
        # pveproxy serves /etc/pve/local/pveproxy-ssl.{pem,key} in preference to its self-signed default.
        install_api_cert = textwrap.dedent(
            f"""\
            set -euxo pipefail
            chmod 0600 {PVE_TLS_DIR}/*.key
            cat {PVE_TLS_DIR}/pve-api.pem {PVE_TLS_DIR}/ca.pem > /etc/pve/local/pveproxy-ssl.pem
            cp {PVE_TLS_DIR}/pve-api.key /etc/pve/local/pveproxy-ssl.key
            systemctl restart pveproxy
            if ! curl -fsS --cacert {PVE_TLS_DIR}/ca.pem https://127.0.0.1:8006/ >/dev/null 2>&1; then
              INVOC=$(systemctl show -p InvocationID --value pveproxy.service)
              timeout 60 bash -c '
                exec 3< <(exec journalctl _SYSTEMD_INVOCATION_ID="'"$INVOC"'" -f --no-pager)
                pid=$!
                trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
                while read -r _line <&3; do
                  curl -fsS --cacert {PVE_TLS_DIR}/ca.pem https://127.0.0.1:8006/ >/dev/null 2>&1 && exit 0
                done
                exit 1
              '
            fi
            curl -fsS --cacert {PVE_TLS_DIR}/ca.pem https://127.0.0.1:8006/ >/dev/null
            """
        )
        self.pve_ssh(install_api_cert, timeout=90)
        log.info("Installed session CA-signed certificates for pveproxy and the airgap artifact server")

    def _configure_random_password_and_auth(self) -> None:
        self.password = _generate_random_password(24)
        _write_secret_file(self.password_file, self.password)
        log.info("Saved random Proxmox PVE root password to %s", self.password_file)

        saved_password = self.password_file.read_text(encoding="utf-8").strip()
        assert saved_password == self.password and len(saved_password) >= 20

        subprocess.run(
            ["ssh", *self._ssh_base_args(), "-p", str(self.ssh_port), PVE_ROOT_SSH, "chpasswd"],
            input=f"root:{saved_password}\n",
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )

        try:
            resp = requests.post(
                f"{self.api_base}/access/ticket",
                data={"username": "root@pam", "password": saved_password},
                verify=str(self.ca_cert_path),
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()["data"]
            self.api_ticket = data["ticket"]
            ver = self.api_get("/version")
            log.info(
                "Authenticated to Proxmox VE API with random password (PVE %s)",
                ver.get("version", "unknown"),
            )
            return
        except (requests.RequestException, ValueError, KeyError) as exc:
            raise RuntimeError(f"Failed to authenticate to Proxmox VE API: {exc}") from exc

    def api_get(self, path: str) -> Any:
        resp = requests.get(
            f"{self.api_base}{path}",
            cookies={"PVEAuthCookie": self.api_ticket},
            verify=str(self.ca_cert_path),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["data"]

    def _configure_networking_and_http_server(self) -> None:
        log.info("Configuring vmbr0 DHCP (dnsmasq) and local Airgap HTTP server on Proxmox...")
        self.pve_scp(AIRGAP_SERVER_SOURCE, "/usr/local/bin/mvc-airgap-http.py")

        nat_block = ""
        if not AIRGAP_RESTRICT_NET:
            nat_block = textwrap.dedent(
                f"""\
                UPLINK=$(ip route show default | awk '{{print $5; exit}}' || true)
                if [ -n "$UPLINK" ]; then
                  iptables -t nat -C POSTROUTING -s {PVE_SUBNET} -o "$UPLINK" -j MASQUERADE 2>/dev/null || \
                    iptables -t nat -A POSTROUTING -s {PVE_SUBNET} -o "$UPLINK" -j MASQUERADE
                  iptables -C FORWARD -i {PVE_BRIDGE} -o "$UPLINK" -j ACCEPT 2>/dev/null || \
                    iptables -A FORWARD -i {PVE_BRIDGE} -o "$UPLINK" -j ACCEPT
                  iptables -C FORWARD -i "$UPLINK" -o {PVE_BRIDGE} -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || \
                    iptables -A FORWARD -i "$UPLINK" -o {PVE_BRIDGE} -m state --state RELATED,ESTABLISHED -j ACCEPT
                fi
                """
            )

        setup_net = textwrap.dedent(
            f"""\
            set -euxo pipefail
            sysctl -w net.ipv4.ip_forward=1

            ip link show {PVE_BRIDGE} >/dev/null 2>&1 || ip link add name {PVE_BRIDGE} type bridge
            ip addr show dev {PVE_BRIDGE} | grep -q '{PVE_BRIDGE_IP}/{PVE_PREFIX_LEN}' || ip addr add {PVE_BRIDGE_IP}/{PVE_PREFIX_LEN} dev {PVE_BRIDGE}
            ip link set {PVE_BRIDGE} up

            # Ensure dnsmasq only hands out internal bridge DNS (never external 1.1.1.1)
            cat > /etc/dnsmasq.d/mvc-vmbr0.conf <<'DNSMASQ'
            {DNSMASQ_CONF_MARKER}
            DNSMASQ
            systemctl restart dnsmasq

            {nat_block}

            chmod +x /usr/local/bin/mvc-airgap-http.py
            mkdir -p /srv/airgap/k3s /srv/airgap/snaps /srv/airgap/oci-images /srv/airgap/manifests
            cat > /etc/systemd/system/mvc-airgap-http.service <<'UNIT'
            [Unit]
            Description=MVC Airgap HTTPS Artifact Server
            After=network.target

            [Service]
            Type=notify
            Environment=AIRGAP_PORT={PVE_GIT_PORT}
            Environment=AIRGAP_ROOT=/srv/airgap
            Environment=AIRGAP_TLS_CERT={PVE_TLS_DIR}/airgap-server.pem
            Environment=AIRGAP_TLS_KEY={PVE_TLS_DIR}/airgap-server.key
            ExecStart=/usr/bin/python3 /usr/local/bin/mvc-airgap-http.py
            Restart=always

            [Install]
            WantedBy=multi-user.target
            UNIT
            systemctl daemon-reload
            systemctl restart mvc-airgap-http.service
            ss -tln | grep -q ':{PVE_GIT_PORT}'
            # The artifact server must present the session certificate for the bridge address.
            test "$(curl -sS --cacert {PVE_TLS_DIR}/ca.pem -o /dev/null -w '%{{http_code}}' \
              https://{PVE_BRIDGE_IP}:{PVE_GIT_PORT}/airgap/)" = 404

            # Enable Proxmox 'import' content on 'local' storage for Terraform disk import_from
            mkdir -p /var/lib/vz/import
            pvesm set local --content images,iso,vztmpl,snippets,backup,rootdir,import
            """
        )
        self.pve_ssh(with_dnsmasq_conf(setup_net), timeout=120)

    def _stage_airgap_artifacts_on_pve(self) -> None:
        """Stream k3s, snaps, OCI images, offline manifests, guest import images, and OCI registry onto Proxmox."""
        log.info("Staging airgap binary artifacts onto Proxmox internal HTTP server (/srv/airgap)...")
        svc_tar = self._service_image_tar or self._prepare_session_service_image()
        bundle_root = BUNDLE_OCI_DIR.parent
        tar_proc = subprocess.Popen(
            [
                "tar",
                f"--exclude=oci-images/{SERVICE_IMAGE_TAR}",
                "-cf",
                "-",
                "-C",
                str(bundle_root),
                "k3s",
                "snaps",
                "oci-images",
                "manifests",
            ],
            stdout=subprocess.PIPE,
        )
        ssh_proc: subprocess.Popen[bytes] | None = None
        try:
            ssh_proc = subprocess.Popen(
                [
                    "ssh",
                    *self._ssh_base_args(),
                    "-p",
                    str(self.ssh_port),
                    PVE_ROOT_SSH,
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
        finally:
            _terminate_proc(tar_proc, timeout=5)
            _terminate_proc(ssh_proc, timeout=5)

        self.pve_scp(svc_tar, f"/srv/airgap/oci-images/{SERVICE_IMAGE_TAR}")

        self.pve_scp(BUNDLE_BIN_DIR / "registry", "/usr/local/bin/registry", cache_key="oci-registry-bin")
        reg_setup = textwrap.dedent(
            f"""\
            set -euxo pipefail
            chmod +x /usr/local/bin/registry
            mkdir -p /etc/mvc-registry /var/lib/mvc-registry
            cat > /etc/mvc-registry/config.yml <<'REGCFG'
            version: 0.1
            log:
              level: info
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
            INVOC=$(systemctl show -p InvocationID --value mvc-oci-registry.service)
            timeout 30 bash -c '
              exec 3< <(exec journalctl _SYSTEMD_INVOCATION_ID="'"$INVOC"'" -f --no-pager)
              pid=$!
              trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
              grep -q -m 1 "listening on" <&3
            '
            curl -fsS http://127.0.0.1:{PVE_OCI_REGISTRY_PORT}/v2/
            """
        )
        self.pve_ssh(reg_setup, timeout=60)
        log.info(
            "Airgap artifacts staged at %s and OCI registry live at %s", self.airgap_http_base, self.oci_registry_addr
        )

    def _configure_ceph(self) -> None:
        log.info("Initializing Ceph cluster + OSD + RBD pool '%s' on Proxmox VE...", CEPH_POOL_NAME)
        ceph_setup = CEPH_WAIT_SH + textwrap.dedent(
            f"""\
            set -euxo pipefail
            lsblk -o NAME,SIZE,TYPE
            test -b /dev/vdb

            pveceph init --network {PVE_SUBNET}
            # Patch single-node Ceph defaults cleanly inside [global] before MON startup
            python3 - <<'PY'
            import configparser
            cfg = configparser.ConfigParser()
            cfg.read("/etc/pve/ceph.conf")
            if "global" not in cfg:
                cfg["global"] = {{}}
            cfg["global"]["osd_pool_default_size"] = "1"
            cfg["global"]["osd_pool_default_min_size"] = "1"
            cfg["global"]["osd_crush_chooseleaf_type"] = "0"
            cfg["global"]["mon_warn_on_pool_no_redundancy"] = "false"
            cfg["global"]["mon_allow_pool_size_one"] = "true"
            with open("/etc/pve/ceph.conf", "w") as f:
                cfg.write(f)
            PY

            pveceph mon create
            test -d /var/lib/ceph/mgr/ceph-{PVE_HOSTNAME} || pveceph mgr create
            timeout 60 bash -c '
              exec 3< <(exec ceph -w)
              pid=$!
              trap "exec 3<&-; kill $pid 2>/dev/null || true" EXIT
              grep -q -m 1 "HEALTH_" <&3
            '

            ceph config set global osd_pool_default_size 1
            ceph config set global osd_pool_default_min_size 1
            ceph config set global osd_crush_chooseleaf_type 0
            ceph config set global mon_warn_on_pool_no_redundancy false
            ceph config set global mon_allow_pool_size_one true

            pveceph osd create /dev/vdb

            ceph_wait 120 {CEPH_RECHECK_S} ceph_osd_up

            pveceph pool create {CEPH_POOL_NAME} --size 1 --min_size 1 --pg_num 32 --add_storages 1
            ceph osd pool set {CEPH_POOL_NAME} size 1 --yes-i-really-mean-it
            ceph osd pool set {CEPH_POOL_NAME} min_size 1
            pvesm status | grep -q '^{CEPH_STORAGE_ID} ' || \
              pvesm add rbd {CEPH_STORAGE_ID} --pool {CEPH_POOL_NAME} --content images,rootdir --krbd 0

            ceph_wait 120 {CEPH_RECHECK_S} ceph_pgs_clean

            ceph -s
            pvesm status
            """
        )
        res = self.pve_ssh(ceph_setup, timeout=480)
        log.info("Ceph initialized successfully:\n%s", "\n".join(res.stdout.splitlines()[-20:]))

        storages = self.api_get(f"/nodes/{PVE_HOSTNAME}/storage")
        rbd_storages = [s for s in storages if s.get("storage") == CEPH_STORAGE_ID and s.get("type") == "rbd"]
        if not rbd_storages:
            raise RuntimeError(f"Expected Proxmox RBD storage '{CEPH_STORAGE_ID}' not found in API: {storages}")
        log.info("Verified Ceph RBD storage '%s' active via Proxmox API.", CEPH_STORAGE_ID)

    def ensure_guest_template_in_ceph(self, distro: str) -> int:
        """Stream a compressed `.raw.zst` OS image directly over SSH into Ceph RBD (`rbd import -`)
        and register a Proxmox VM template for instant Copy-on-Write linked clones.

        Eliminates SCP and intermediate `/var/lib/vz/import/` filesystem copies entirely.
        """
        specs: dict[str, tuple[int, str, str, str]] = {
            "fedora-coreos": (901, "fcos-template", "fedora-coreos.raw.zst", ""),
            "fedora-coreos-ha": (901, "fcos-template", "fedora-coreos.raw.zst", ""),
            "ubuntu-core": (902, "ucore-template", "ubuntu-core-26.raw.zst", "--bios ovmf --machine q35"),
            "nixos": (903, "nixos-template", "nixos-mvc.raw.zst", "--bios ovmf --machine q35"),
        }
        if distro not in specs:
            raise ValueError(f"Unknown guest distro for Ceph RBD template: {distro}")

        tmpl_id, tmpl_name, filename, extra_qm_args = specs[distro]
        cache_key = f"ceph-tmpl-{tmpl_id}"
        if cache_key in self._uploaded_files:
            return tmpl_id

        src_path = BUNDLE_VM_DIR / filename
        disk_name = f"vm-{tmpl_id}-disk-0"
        log.info(
            "Streaming %s (%.0f MiB) directly into Ceph RBD %s/%s (template VM %d)...",
            filename,
            src_path.stat().st_size / (1024 * 1024),
            CEPH_POOL_NAME,
            disk_name,
            tmpl_id,
        )
        remote_cmd = (
            f"set -euo pipefail; "
            f"zstd -dc | rbd import --image-format 2 - {CEPH_POOL_NAME}/{disk_name}; "
            f"qm create {tmpl_id} --name {tmpl_name} --memory 1024 --cores 2 "
            f"--scsihw virtio-scsi-pci --scsi0 {CEPH_STORAGE_ID}:{disk_name} --boot order=scsi0 {extra_qm_args}; "
            f"qm template {tmpl_id}"
        )
        with src_path.open("rb") as src_f:
            res = subprocess.run(
                ["ssh", *self._ssh_base_args(), "-p", str(self.ssh_port), "root@127.0.0.1", remote_cmd],
                stdin=src_f,
                capture_output=True,
                timeout=300,
            )
        if res.returncode != 0:
            raise RuntimeError(
                f"Direct Ceph RBD stream failed for {filename} (rc={res.returncode}):\n"
                f"STDOUT:\n{res.stdout.decode('utf-8', errors='replace')}\n"
                f"STDERR:\n{res.stderr.decode('utf-8', errors='replace')}"
            )
        self._uploaded_files.add(cache_key)
        log.info("Ceph RBD template %d (%s) ready for instant CoW clones.", tmpl_id, tmpl_name)
        return tmpl_id

    def start_ha_load_balancer(
        self,
        backend_ips: list[str],
        *,
        app_port: int = 30080,
        health_port: int = 30021,
        lb_port: int = PVE_HA_LB_PORT,
    ) -> None:
        """Deploy and start an active-health-checking HTTP load balancer on Proxmox for HA tests."""
        from harness.rolling import HA_LB_SCRIPT

        lb_local = self.session_dir / "mvc-ha-lb.py"
        lb_local.write_text(HA_LB_SCRIPT, encoding="utf-8")
        self.pve_scp(lb_local, "/usr/local/bin/mvc-ha-lb.py")

        backends_env = ",".join(backend_ips)
        setup_lb = textwrap.dedent(
            f"""\
            set -euxo pipefail
            chmod +x /usr/local/bin/mvc-ha-lb.py
            cat > /etc/systemd/system/mvc-ha-lb.service <<'LBUNIT'
            [Unit]
            Description=MVC HA HTTP Load Balancer with Active Health Checks
            After=network.target

            [Service]
            Type=notify
            Environment=LB_PORT={lb_port}
            Environment=LB_BACKENDS={backends_env}
            Environment=LB_APP_PORT={app_port}
            Environment=LB_HEALTH_PORT={health_port}
            ExecStart=/usr/bin/python3 /usr/local/bin/mvc-ha-lb.py
            Restart=always

            [Install]
            WantedBy=multi-user.target
            LBUNIT
            systemctl daemon-reload
            systemctl restart mvc-ha-lb.service
            curl -fsS http://127.0.0.1:{lb_port}/_lb/status >/dev/null
            """
        )
        self.pve_ssh(setup_lb, timeout=60)
        log.info("Started Proxmox HA load balancer on %s:%d -> %s", PVE_BRIDGE_IP, lb_port, backend_ips)

    def stop_ha_load_balancer(self) -> None:
        self.pve_ssh("systemctl stop mvc-ha-lb.service || true", check=False, timeout=30)

    def power_off_vm(self, vmid: int) -> None:
        """Simulate hard host power-off (immediate QEMU stop)."""
        log.info("Hard powering off Proxmox VM %d (qm stop)...", vmid)
        self.pve_ssh(f"qm stop {vmid} --skiplock 1", timeout=60)

    def power_on_vm(self, vmid: int) -> None:
        """Restore power to a stopped Proxmox VM (qm start)."""
        log.info("Restoring power to Proxmox VM %d (qm start)...", vmid)
        self.pve_ssh(f"qm start {vmid}", timeout=60)

    def destroy_vm(self, vmid: int) -> None:
        log.info("Cleaning up Proxmox VM %d...", vmid)
        self.pve_ssh(
            f"if qm status {vmid} >/dev/null 2>&1; then "
            f"qm stop {vmid} --skiplock 1 || true; "
            f"qm wait {vmid} --timeout 30 || true; "
            f"qm destroy {vmid} --purge 1 --destroy-unreferenced-disks 1 || true; "
            f"fi",
            check=False,
            timeout=120,
        )
