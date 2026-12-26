#!/usr/bin/env python3
"""Reactive SSH readiness waiter for nested Proxmox guest VMs (zero sleeps).

Streams guest serial console output (`/var/run/qemu-server/<vmid>.serial0`) and Proxmox
`dnsmasq` DHCP logs over a single SSH connection to Proxmox, probing guest SSH whenever
DHCP lease assignment or user-space boot / SSH / login markers appear.
"""

from __future__ import annotations

import argparse
import os
import re
import selectors
import shlex
import subprocess
import textwrap
import time
from collections.abc import Callable

_BOOT_TRIGGER_RE = re.compile(
    r"(login:|OpenSSH|sshd|ssh\.service|cloud-init|Multi-User|Reached target|k3s|snapd|systemd-networkd)",
    re.IGNORECASE,
)


def _ssh_base_args(ssh_key: str) -> list[str]:
    return [
        "-F",
        "/dev/null",
        "-i",
        ssh_key,
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "BatchMode=yes",
        "-o",
        "LogLevel=ERROR",
    ]


def _proxy_command(pve_host: str, pve_port: int, ssh_key: str) -> str:
    base = " ".join(_ssh_base_args(ssh_key))
    return f"ssh {base} -p {pve_port} -W %h:%p root@{pve_host}"


def _probe_guest_ssh(
    *,
    pve_host: str,
    pve_port: int,
    ssh_key: str,
    user: str,
    vm_ip: str,
) -> bool:
    proxy = _proxy_command(pve_host, pve_port, ssh_key)
    try:
        res = subprocess.run(
            [
                "ssh",
                *_ssh_base_args(ssh_key),
                "-o",
                f"ProxyCommand={proxy}",
                f"{user}@{vm_ip}",
                "echo ready",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res.returncode == 0 and "ready" in res.stdout
    except subprocess.TimeoutExpired:
        return False


def _remote_event_mux_script(vm_id: int, vm_ip: str) -> str:
    """Python snippet run on Proxmox that multiplexes VM serial0 + dnsmasq journal onto stdout."""
    return textwrap.dedent(
        f"""\
        import os, selectors, socket, subprocess, sys
        sel = selectors.DefaultSelector()
        sock_path = "/var/run/qemu-server/{vm_id}.serial0"
        serial_sock = None
        if os.path.exists(sock_path):
            try:
                serial_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                serial_sock.connect(sock_path)
                serial_sock.setblocking(False)
                sel.register(serial_sock, selectors.EVENT_READ, "SERIAL")
            except OSError:
                if serial_sock is not None:
                    serial_sock.close()
                serial_sock = None
        dns = subprocess.Popen(
            ["journalctl", "-u", "dnsmasq", "-f", "-n", "20", "--no-pager"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        os.set_blocking(dns.stdout.fileno(), False)
        sel.register(dns.stdout, selectors.EVENT_READ, "DHCP")
        bufs = {{"SERIAL": b"", "DHCP": b""}}
        try:
            while sel.get_map():
                for key, _ in sel.select():
                    tag = key.data
                    try:
                        chunk = key.fileobj.recv(4096) if tag == "SERIAL" else os.read(key.fileobj.fileno(), 4096)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    bufs[tag] += chunk
                    while b"\\n" in bufs[tag]:
                        line, bufs[tag] = bufs[tag].split(b"\\n", 1)
                        text = line.decode("utf-8", errors="replace").strip()
                        if text:
                            sys.stdout.write(f"{{tag}}:{{text}}\\n")
                            sys.stdout.flush()
                    if tag == "SERIAL" and b"login:" in bufs[tag]:
                        text = bufs[tag].decode("utf-8", errors="replace").strip()
                        bufs[tag] = b""
                        sys.stdout.write(f"SERIAL:{{text}}\\n")
                        sys.stdout.flush()
        finally:
            if serial_sock is not None:
                serial_sock.close()
            dns.terminate()
        """
    )


def should_probe_on_event(line: str, vm_ip: str, dhcp_seen: bool) -> tuple[bool, bool]:
    """Decide whether an event line warrants an SSH probe; returns (should_probe, updated_dhcp_seen)."""
    if line.startswith("DHCP:"):
        if "DHCPACK" in line and vm_ip in line:
            return True, True
        return False, dhcp_seen
    if line.startswith("SERIAL:"):
        body = line[len("SERIAL:") :]
        if _BOOT_TRIGGER_RE.search(body):
            return True, dhcp_seen
        if dhcp_seen:
            return True, dhcp_seen
    return False, dhcp_seen


def wait_for_guest_ssh_stream(
    lines: object,
    vm_ip: str,
    probe: Callable[[], bool],
    timeout_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Wait reactively over an event stream (file descriptor or iterable) until ``probe()`` returns True."""
    if probe():
        return
    deadline = clock() + timeout_s
    dhcp_seen = False

    fileno_fn = getattr(lines, "fileno", None)
    fd: int | None = None
    if callable(fileno_fn):
        try:
            fd = fileno_fn()
        except OSError:
            fd = None

    if fd is not None:
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        buf = b""
        try:
            while True:
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode("utf-8", errors="replace").strip()
                    do_probe, dhcp_seen = should_probe_on_event(line, vm_ip, dhcp_seen)
                    if do_probe and probe():
                        return
                    if clock() >= deadline:
                        raise TimeoutError(f"Timed out waiting for SSH on {vm_ip} after {timeout_s}s")
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                if not sel.select(timeout=remaining):
                    break
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf += chunk
        finally:
            sel.close()
    else:
        for raw_line in lines:  # type: ignore[union-attr]
            if clock() >= deadline:
                break
            line = (
                raw_line.decode("utf-8", errors="replace").strip() if isinstance(raw_line, bytes) else raw_line.strip()
            )
            do_probe, dhcp_seen = should_probe_on_event(line, vm_ip, dhcp_seen)
            if do_probe and probe():
                return

    if probe():
        return
    raise TimeoutError(f"Timed out waiting for SSH on {vm_ip} after {timeout_s}s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wait reactively for Proxmox guest VM SSH readiness.")
    parser.add_argument("--pve-host", required=True)
    parser.add_argument("--pve-port", type=int, required=True)
    parser.add_argument("--ssh-key", required=True)
    parser.add_argument("--vm-id", type=int, required=True)
    parser.add_argument("--vm-ip", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--timeout", type=float, default=360.0)
    args = parser.parse_args(argv)

    def probe() -> bool:
        return _probe_guest_ssh(
            pve_host=args.pve_host,
            pve_port=args.pve_port,
            ssh_key=args.ssh_key,
            user=args.user,
            vm_ip=args.vm_ip,
        )

    if probe():
        return 0

    remote_script = _remote_event_mux_script(args.vm_id, args.vm_ip)
    mux_proc = subprocess.Popen(
        [
            "ssh",
            *_ssh_base_args(args.ssh_key),
            "-p",
            str(args.pve_port),
            f"root@{args.pve_host}",
            f"python3 -u -c {shlex.quote(remote_script)}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert mux_proc.stdout is not None
        wait_for_guest_ssh_stream(mux_proc.stdout, args.vm_ip, probe, args.timeout)
    except TimeoutError as exc:
        err = ""
        if mux_proc.poll() is not None and mux_proc.stderr is not None:
            err = mux_proc.stderr.read().decode("utf-8", errors="replace").strip()
        if err:
            raise RuntimeError(f"Guest SSH event mux failed on Proxmox (rc={mux_proc.returncode}): {err}") from exc
        raise
    finally:
        if mux_proc.poll() is None:
            mux_proc.terminate()
            try:
                mux_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mux_proc.kill()
                mux_proc.wait(timeout=5)
        if mux_proc.stdout is not None:
            mux_proc.stdout.close()
        if mux_proc.stderr is not None:
            mux_proc.stderr.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
