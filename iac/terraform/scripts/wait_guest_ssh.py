#!/usr/bin/env python3
"""Reactive SSH readiness waiter for nested Proxmox guest VMs (zero sleeps).

Streams guest serial console output (`/var/run/qemu-server/<vmid>.serial0`) and Proxmox
`dnsmasq` DHCP logs over a single SSH connection to Proxmox, probing guest SSH whenever
DHCP lease assignment or user-space boot / SSH / login markers appear.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import selectors
import shlex
import subprocess
import textwrap
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

_BOOT_TRIGGER_RE = re.compile(
    r"(login:|OpenSSH|sshd|ssh\.service|cloud-init|Multi-User|Reached target|k3s|snapd|systemd-networkd)",
    re.IGNORECASE,
)
_HOST_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9.-]{0,251}[a-zA-Z0-9])?$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class _WaitConfig:
    pve_host: str
    pve_port: int
    ssh_key: str
    vm_id: int
    vm_ip: str
    user: str
    timeout: float


def _validate_host(raw: str) -> str:
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        pass
    if not _HOST_RE.fullmatch(raw):
        raise ValueError(f"Invalid Proxmox host: {raw!r}")
    return raw


def _validate_ip(raw: str) -> str:
    return str(ipaddress.ip_address(raw))


def _validate_port(raw: int) -> int:
    if not 1 <= raw <= 65535:
        raise ValueError(f"Invalid TCP port: {raw}")
    return raw


def _validate_vm_id(raw: int) -> int:
    if not 100 <= raw <= 999_999_999:
        raise ValueError(f"Invalid Proxmox VM ID: {raw}")
    return raw


def _validate_user(raw: str) -> str:
    if not _USER_RE.fullmatch(raw):
        raise ValueError(f"Invalid SSH user: {raw!r}")
    return raw


def _validate_ssh_key(raw: str) -> str:
    resolved = os.path.realpath(raw)
    if resolved.startswith("-") or not os.path.isfile(resolved):
        raise ValueError(f"Invalid SSH key path: {raw!r}")
    return resolved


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
    quoted = [shlex.quote(arg) for arg in _ssh_base_args(ssh_key)]
    return f"ssh {' '.join(quoted)} -p {int(pve_port)} -W %h:%p -- root@{shlex.quote(pve_host)}"


def _probe_guest_ssh(cfg: _WaitConfig) -> bool:
    proxy = _proxy_command(cfg.pve_host, cfg.pve_port, cfg.ssh_key)
    try:
        res = subprocess.run(
            [
                "ssh",
                *_ssh_base_args(cfg.ssh_key),
                "-o",
                f"ProxyCommand={proxy}",
                "--",
                f"{cfg.user}@{cfg.vm_ip}",
                "echo ready",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return res.returncode == 0 and "ready" in res.stdout
    except subprocess.TimeoutExpired:
        return False


def _remote_event_mux_script(vm_id: int) -> str:
    """Python snippet run on Proxmox that multiplexes VM serial0 + dnsmasq journal onto stdout."""
    safe_vm_id = _validate_vm_id(vm_id)
    return textwrap.dedent(
        f"""\
        import os, selectors, socket, subprocess, sys
        sel = selectors.DefaultSelector()
        sock_path = "/var/run/qemu-server/{safe_vm_id}.serial0"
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
        if dhcp_seen or _BOOT_TRIGGER_RE.search(body):
            return True, dhcp_seen
    return False, dhcp_seen


def _extract_fd(lines: object) -> int | None:
    fileno_fn = getattr(lines, "fileno", None)
    if not callable(fileno_fn):
        return None
    try:
        fd = fileno_fn()
    except OSError:
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _iter_fd_lines(fd: int, deadline: float, clock: Callable[[], float]) -> Iterable[str]:
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    buf = b""
    try:
        while True:
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                yield raw.decode("utf-8", errors="replace").strip()
            remaining = deadline - clock()
            if remaining <= 0 or not sel.select(timeout=remaining):
                return
            chunk = os.read(fd, 4096)
            if not chunk:
                return
            buf += chunk
    finally:
        sel.close()


def _iter_memory_lines(lines: Iterable[str | bytes], deadline: float, clock: Callable[[], float]) -> Iterable[str]:
    for raw_line in lines:
        if clock() >= deadline:
            return
        if isinstance(raw_line, bytes):
            yield raw_line.decode("utf-8", errors="replace").strip()
        else:
            yield raw_line.strip()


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
    fd = _extract_fd(lines)
    stream = _iter_fd_lines(fd, deadline, clock) if fd is not None else _iter_memory_lines(lines, deadline, clock)  # type: ignore[arg-type]

    dhcp_seen = False
    for line in stream:
        do_probe, dhcp_seen = should_probe_on_event(line, vm_ip, dhcp_seen)
        if do_probe and probe():
            return
        if clock() >= deadline:
            break

    if probe():
        return
    raise TimeoutError(f"Timed out waiting for SSH on {vm_ip} after {timeout_s}s")


def _parse_config(argv: list[str] | None) -> _WaitConfig:
    parser = argparse.ArgumentParser(description="Wait reactively for Proxmox guest VM SSH readiness.")
    parser.add_argument("--pve-host", required=True)
    parser.add_argument("--pve-port", type=int, required=True)
    parser.add_argument("--ssh-key", required=True)
    parser.add_argument("--vm-id", type=int, required=True)
    parser.add_argument("--vm-ip", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--timeout", type=float, default=360.0)
    args = parser.parse_args(argv)
    return _WaitConfig(
        pve_host=_validate_host(args.pve_host),
        pve_port=_validate_port(args.pve_port),
        ssh_key=_validate_ssh_key(args.ssh_key),
        vm_id=_validate_vm_id(args.vm_id),
        vm_ip=_validate_ip(args.vm_ip),
        user=_validate_user(args.user),
        timeout=max(1.0, float(args.timeout)),
    )


def main(argv: list[str] | None = None) -> int:
    cfg = _parse_config(argv)

    def probe() -> bool:
        return _probe_guest_ssh(cfg)

    if probe():
        return 0

    remote_script = _remote_event_mux_script(cfg.vm_id)
    mux_proc = subprocess.Popen(
        [
            "ssh",
            *_ssh_base_args(cfg.ssh_key),
            "-p",
            str(cfg.pve_port),
            "--",
            f"root@{cfg.pve_host}",
            "python3",
            "-u",
            "-",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert mux_proc.stdin is not None and mux_proc.stdout is not None
        mux_proc.stdin.write(remote_script.encode("utf-8"))
        mux_proc.stdin.close()
        wait_for_guest_ssh_stream(mux_proc.stdout, cfg.vm_ip, probe, cfg.timeout)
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
