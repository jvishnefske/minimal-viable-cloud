"""Fast unit tests for harness/waiting.py and iac/terraform/scripts/wait_guest_ssh.py (no real sleeps)."""

from __future__ import annotations

import importlib.util
import io
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

from harness.config import REPO_ROOT
from harness.waiting import (
    drain_stream_async,
    sd_notify,
    wait_for_file_log,
    wait_for_log,
    wait_for_process_condition,
    wait_for_process_log,
    wait_for_stream_condition,
    wait_until,
    wait_with_process_stream,
)


def _load_wait_guest_ssh():
    path = REPO_ROOT / "iac" / "terraform" / "scripts" / "wait_guest_ssh.py"
    spec = importlib.util.spec_from_file_location("wait_guest_ssh", path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


@pytest.mark.unit
def test_sd_notify_unset_and_unix_socket(tmp_path: Path) -> None:
    assert sd_notify("READY=1", env={}) is False

    sock_path = tmp_path / "notify.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(str(sock_path))
        server.settimeout(2.0)
        assert sd_notify("READY=1", env={"NOTIFY_SOCKET": str(sock_path)}) is True
        data = server.recv(64)
        assert data == b"READY=1"


@pytest.mark.unit
def test_wait_for_log_in_memory_stream_and_fake_clock() -> None:
    clock = _FakeClock(100.0)
    seen: list[str] = []

    def fake_stream():
        yield "booting kernel\n"
        clock.advance(1.5)
        yield b"Started sshd on port 22\n"
        yield "should not be read\n"

    match = wait_for_log(fake_stream(), r"Started (sshd)", 10.0, clock=clock, on_line=seen.append)
    assert match.group(1) == "sshd"
    assert seen == ["booting kernel", "Started sshd on port 22"]


@pytest.mark.unit
def test_wait_for_log_timeout_on_eof_and_deadline() -> None:
    clock = _FakeClock(50.0)
    eof_stream = io.StringIO("line1\nline2\n")
    with pytest.raises(TimeoutError, match="recent output"):
        wait_for_log(eof_stream, r"never-matches", 5.0, clock=clock)

    def advancing_stream():
        yield "first\n"
        clock.advance(10.0)
        yield "after-deadline\n"

    slow_stream = advancing_stream()
    with pytest.raises(TimeoutError, match="never-matches"):
        wait_for_log(slow_stream, r"never-matches", 5.0, clock=clock)


@pytest.mark.unit
def test_wait_for_stream_condition_over_real_pipe() -> None:
    r_fd, w_fd = os.pipe()
    with os.fdopen(r_fd, "rb", buffering=0) as reader:

        def writer() -> None:
            with os.fdopen(w_fd, "wb", buffering=0) as w:
                w.write(b"node-1 NotReady\nnode-1 Ready\n")

        t = threading.Thread(target=writer, daemon=True)
        t.start()
        result = wait_for_stream_condition(
            reader,
            lambda line: line if line.endswith(" Ready") else None,
            5.0,
            description="node Ready",
        )
        t.join(timeout=2)
    assert result == "node-1 Ready"


@pytest.mark.unit
def test_wait_for_process_log_and_condition() -> None:
    cmd = [sys.executable, "-u", "-c", "print('boot'); print('READY port=8080'); print('tail')"]
    match = wait_for_process_log(cmd, r"READY port=(\d+)", 10.0)
    assert match.group(1) == "8080"

    seen: list[str] = []
    val = wait_for_process_condition(
        [sys.executable, "-u", "-c", "print('a 1'); print('b 2')"],
        lambda line: int(line.split()[1]) if line.startswith("b ") else None,
        10.0,
        on_line=seen.append,
    )
    assert val == 2
    assert seen == ["a 1", "b 2"]


@pytest.mark.unit
def test_wait_until_and_wait_with_process_stream() -> None:
    clock = _FakeClock(0.0)
    attempts = 0

    def check() -> str | None:
        nonlocal attempts
        attempts += 1
        return "done" if attempts >= 3 else None

    waits: list[float] = []

    def fake_wait(rem: float) -> None:
        waits.append(rem)
        clock.advance(2.0)

    assert wait_until(check, fake_wait, 10.0, clock=clock) == "done"
    assert waits == [10.0, 8.0]

    clock2 = _FakeClock(0.0)
    with pytest.raises(TimeoutError, match="never ready"):
        wait_until(lambda: None, lambda _rem: clock2.advance(6.0), 10.0, clock=clock2, description="never ready")

    # Immediate ready avoids spawning child
    assert wait_with_process_stream(["false"], lambda: "instant", 5.0) == "instant"

    # Reactive match driven by child output lines
    counter = 0

    def check_after_two() -> int | None:
        nonlocal counter
        counter += 1
        return counter if counter >= 3 else None

    cmd = [sys.executable, "-u", "-c", "print('ev1'); print('ev2'); print('ev3')"]
    assert wait_with_process_stream(cmd, check_after_two, 10.0) >= 3


@pytest.mark.unit
def test_wait_for_file_log_inotify_offset_prompt_and_abort(tmp_path: Path) -> None:
    log_path = tmp_path / "serial.log"
    log_path.write_text("old login:\n", encoding="utf-8")
    offset = log_path.stat().st_size

    # Start watching from after old content, append prompt without trailing newline from another thread
    def append_later() -> None:
        with log_path.open("ab") as f:
            f.write(b"booting new kernel\n")
            f.flush()
            f.write(b"pve-node login: ")
            f.flush()

    t = threading.Thread(target=append_later, daemon=True)
    t.start()
    m = wait_for_file_log(log_path, r"pve-node login:", 5.0, start_offset=offset)
    t.join(timeout=2)
    assert m.group(0) == "pve-node login:"

    # File created after watcher starts
    new_log = tmp_path / "sub" / "delayed.log"

    def create_file() -> None:
        new_log.parent.mkdir(parents=True, exist_ok=True)
        new_log.write_text("line1\nMATCHED_OK\n", encoding="utf-8")

    t2 = threading.Thread(target=create_file, daemon=True)
    t2.start()
    assert wait_for_file_log(new_log, r"MATCHED_OK", 5.0).group(0) == "MATCHED_OK"
    t2.join(timeout=2)

    # Abort check propagates immediately
    with pytest.raises(RuntimeError, match="vm died"):
        wait_for_file_log(
            tmp_path / "never.log",
            r"never",
            5.0,
            abort_check=lambda: (_ for _ in ()).throw(RuntimeError("vm died")),
        )


@pytest.mark.unit
def test_drain_stream_async() -> None:
    assert drain_stream_async(None) is None
    buf = io.BytesIO(b"hello world" * 100)
    t = drain_stream_async(buf)
    assert t is not None
    t.join(timeout=2)
    assert buf.tell() == len(b"hello world" * 100)


@pytest.mark.unit
def test_wait_guest_ssh_event_matching_and_stream() -> None:
    mod = _load_wait_guest_ssh()
    assert mod.should_probe_on_event("DHCP:DHCPACK(vmbr0) 10.20.0.30", "10.20.0.30", False) == (True, True)
    assert mod.should_probe_on_event("DHCP:DHCPACK(vmbr0) 10.20.0.99", "10.20.0.30", False) == (False, False)
    assert mod.should_probe_on_event("SERIAL:kernel dmesg noise", "10.20.0.30", False) == (False, False)
    assert mod.should_probe_on_event("SERIAL:Started OpenSSH Daemon.", "10.20.0.30", False) == (True, False)
    assert mod.should_probe_on_event("SERIAL:any line after dhcp", "10.20.0.30", True) == (True, True)

    # Immediate probe
    mod.wait_for_guest_ssh_stream([], "10.20.0.30", lambda: True, 5.0)

    # Probe succeeds on DHCPACK event
    calls = 0

    def probe_second() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    mod.wait_for_guest_ssh_stream(
        ["SERIAL:early noise", "DHCP:DHCPACK(vmbr0) 10.20.0.30 nixos-node"],
        "10.20.0.30",
        probe_second,
        5.0,
    )
    assert calls == 2

    # Timeout when probe never succeeds
    with pytest.raises(TimeoutError, match="10.20.0.30"):
        mod.wait_for_guest_ssh_stream(["SERIAL:Started OpenSSH"], "10.20.0.30", lambda: False, 5.0)

    # Generated remote Proxmox event-mux script must be valid Python
    compile(mod._remote_event_mux_script(203), "remote_event_mux.py", "exec")

    # Argument validation rejects injection payloads
    for bad_host in ("-oProxyCommand=evil", "bad host"):
        with pytest.raises(ValueError, match="Invalid Proxmox host"):
            mod._validate_host(bad_host)
    with pytest.raises(ValueError, match="Invalid SSH user"):
        mod._validate_user("-oBad=1")
    with pytest.raises(ValueError, match="Invalid TCP port"):
        mod._validate_port(99999)
    with pytest.raises(ValueError, match="Invalid Proxmox VM ID"):
        mod._validate_vm_id(1)
    with pytest.raises(ValueError, match="Invalid SSH key path"):
        mod._validate_ssh_key("/nonexistent/key")
