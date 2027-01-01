"""Unit tests for the nested-Proxmox setup waits that flaked under host load.

* ``CEPH_WAIT_SH``: the Ceph bring-up wait must re-check PG/OSD state on a bounded cadence, not
  only when ``ceph -w`` prints a cluster-log line (PG state changes are not logged there).
  Exercised in real bash against a fake ``ceph`` whose watch stream stays silent or ends.
* ``_wait_pve_ssh``: bounded by its deadline, not by an attempt count a chatty serial console
  burns through early. Fake clock + fake SSH.
* ``start_port_forward``: an attempt whose local listener is gone (ConnectionRefused right after
  "Local forwarding listening") is torn down and retried on a fresh port within the deadline.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import textwrap
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from harness.config import CEPH_STORAGE_ID
from harness.proxmox import CEPH_RECHECK_S, CEPH_WAIT_SH, ProxmoxHarness

BASH = shutil.which("bash")

FAKE_CEPH = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    # Fake ceph CLI: `-w` is a watch stream that stays silent (or ends), `-s`/`osd stat` report
    # healthy only from the FAKE_CLEAN_AFTER-th status call on.
    d=$FAKE_CEPH_DIR
    status_call() {
      local n
      n=$(( $(cat "$d/calls" 2>/dev/null || echo 0) + 1 ))
      echo "$n" > "$d/calls"
      [ "$n" -ge "$FAKE_CLEAN_AFTER" ]
    }
    case "$1" in
      -w)
        echo $$ > "$d/watch.pid"
        [ "$FAKE_CEPH_W" = eof ] && exit 0
        exec 3<> <(:)
        read -r _ <&3
        ;;
      -s)
        if status_call; then echo "    pgs: 33 active+clean"; else echo "    pgs: 33 creating+peering"; fi
        ;;
      osd)
        if status_call; then echo "1 osds: 1 up (since 2s), 1 in (since 3s)"; else echo "1 osds: 0 up, 1 in"; fi
        ;;
    esac
    """
)


def _run_ceph_wait(
    tmp_path: Path,
    *,
    check: str = "ceph_pgs_clean",
    watch: str = "silent",
    clean_after: int = 3,
    timeout_s: int = 20,
    recheck_s: float = 0.05,
) -> tuple[subprocess.CompletedProcess[str], int, float]:
    assert BASH is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "ceph"
    fake.write_text(FAKE_CEPH, encoding="utf-8")
    fake.chmod(0o755)
    script = CEPH_WAIT_SH + f"set -euo pipefail\nceph_wait {timeout_s} {recheck_s} {check}\necho ceph-wait-ok\n"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_CEPH_DIR": str(tmp_path),
        "FAKE_CEPH_W": watch,
        "FAKE_CLEAN_AFTER": str(clean_after),
    }
    start = time.monotonic()
    res = subprocess.run([BASH, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    elapsed = time.monotonic() - start
    calls_file = tmp_path / "calls"
    calls = int(calls_file.read_text()) if calls_file.exists() else 0
    return res, calls, elapsed


def _assert_watcher_reaped(tmp_path: Path) -> None:
    pid = int((tmp_path / "watch.pid").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.unit
def test_ceph_wait_rechecks_when_watch_stream_is_silent(tmp_path: Path) -> None:
    # Regression: PGs go active+clean while `ceph -w` prints nothing. The old loop re-checked only
    # per watch line and timed out (rc=124) on a healthy cluster.
    res, calls, elapsed = _run_ceph_wait(tmp_path, clean_after=3)
    assert res.returncode == 0, res.stderr
    assert "ceph-wait-ok" in res.stdout
    assert calls == 3
    assert elapsed < 10
    _assert_watcher_reaped(tmp_path)


@pytest.mark.unit
def test_ceph_wait_times_out_with_nonzero_status(tmp_path: Path) -> None:
    res, calls, elapsed = _run_ceph_wait(tmp_path, clean_after=10**9, timeout_s=1)
    assert res.returncode != 0
    assert "ceph-wait-ok" not in res.stdout
    assert "ceph_pgs_clean not satisfied within 1s" in res.stderr
    assert calls >= 2
    assert elapsed < 10
    _assert_watcher_reaped(tmp_path)


@pytest.mark.unit
def test_ceph_wait_keeps_cadence_after_watch_stream_ends(tmp_path: Path) -> None:
    res, calls, _ = _run_ceph_wait(tmp_path, watch="eof", clean_after=4)
    assert res.returncode == 0, res.stderr
    assert calls == 4

    # A dead watch stream must not turn the wait into a busy loop: checks stay on the cadence.
    again = tmp_path / "again"
    again.mkdir()
    res, calls, _ = _run_ceph_wait(again, watch="eof", clean_after=10**9, timeout_s=1, recheck_s=0.1)
    assert res.returncode != 0
    assert calls <= 40


@pytest.mark.unit
def test_ceph_wait_returns_without_watching_when_already_ready(tmp_path: Path) -> None:
    res, calls, _ = _run_ceph_wait(tmp_path, check="ceph_osd_up", clean_after=1)
    assert res.returncode == 0, res.stderr
    assert calls == 1
    assert not (tmp_path / "watch.pid").exists()


@pytest.mark.unit
def test_ceph_wait_osd_check(tmp_path: Path) -> None:
    res, calls, _ = _run_ceph_wait(tmp_path, check="ceph_osd_up", clean_after=2)
    assert res.returncode == 0, res.stderr
    assert calls == 2


def _bare_harness(tmp_path: Path) -> ProxmoxHarness:
    h = object.__new__(ProxmoxHarness)
    h.session_dir = tmp_path
    h.ssh_key_path = tmp_path / "id_ed25519"
    h.ssh_port = 22222
    h._qemu_proc = None
    h._port_forwards = []
    h._uploaded_files = set()
    return h


@pytest.mark.unit
def test_configure_ceph_script_uses_cadence_wait(tmp_path: Path) -> None:
    assert BASH is not None
    h = _bare_harness(tmp_path)
    sent: list[str] = []

    def fake_ssh(cmd: str, **_: object) -> subprocess.CompletedProcess[str]:
        sent.append(cmd)
        return subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="HEALTH_OK\n", stderr="")

    storage = [{"storage": CEPH_STORAGE_ID, "type": "rbd"}]
    with patch.object(h, "pve_ssh", side_effect=fake_ssh), patch.object(h, "api_get", return_value=storage):
        h._configure_ceph()
    (script,) = sent
    assert f"ceph_wait 120 {CEPH_RECHECK_S} ceph_osd_up" in script
    assert f"ceph_wait 120 {CEPH_RECHECK_S} ceph_pgs_clean" in script
    assert "while read -r _line <&3; do\n                  ceph -s" not in script
    subprocess.run([BASH, "-n", "-c", script], check=True)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _ssh_result(ok: bool) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["ssh"], returncode=0 if ok else 255, stdout="pve-ssh-ok\n" if ok else "", stderr=""
    )


@pytest.mark.unit
def test_wait_pve_ssh_survives_chatty_console_past_old_attempt_cap(tmp_path: Path) -> None:
    # Regression: 20 attempts gated on new serial output were used up in ~13 s by a chatty console.
    h = _bare_harness(tmp_path)
    serial = tmp_path / "pve-serial.log"
    serial.write_text("pve login: \n", encoding="utf-8")
    clock = _FakeClock()
    calls = 0

    def fake_ssh(cmd: str, **_: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        clock.now += 0.65
        with serial.open("a", encoding="utf-8") as f:
            f.write(f"[ {calls}.000] console chatter\n")
        return _ssh_result(calls > 30)

    with patch.object(h, "pve_ssh", side_effect=fake_ssh):
        h._wait_pve_ssh(timeout_s=240, clock=clock)
    assert calls == 31


@pytest.mark.unit
def test_wait_pve_ssh_is_bounded_by_deadline(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    serial = tmp_path / "pve-serial.log"
    serial.write_text("pve login: \n", encoding="utf-8")
    clock = _FakeClock()
    timeouts: list[int] = []

    def fake_ssh(cmd: str, *, timeout: int, **_: object) -> subprocess.CompletedProcess[str]:
        timeouts.append(timeout)
        clock.now += 1.0
        with serial.open("a", encoding="utf-8") as f:
            f.write("chatter\n")
        return _ssh_result(False)

    with (
        patch.object(h, "pve_ssh", side_effect=fake_ssh),
        pytest.raises(TimeoutError, match=r"within 30s \(30 attempts\)"),
    ):
        h._wait_pve_ssh(timeout_s=30, clock=clock)
    assert len(timeouts) == 30
    assert max(timeouts) <= 10
    assert timeouts[-1] == 1  # the last attempt's SSH timeout is clipped to the remaining time


@pytest.mark.unit
def test_wait_pve_ssh_rechecks_on_quiet_console(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    (tmp_path / "pve-serial.log").write_text("pve login: \n", encoding="utf-8")
    results = iter([_ssh_result(False), subprocess.TimeoutExpired("ssh", 10), _ssh_result(True)])

    def fake_ssh(cmd: str, **_: object) -> subprocess.CompletedProcess[str]:
        r = next(results)
        if isinstance(r, BaseException):
            raise r
        return r

    with patch.object(h, "pve_ssh", side_effect=fake_ssh) as ssh:
        h._wait_pve_ssh(timeout_s=30, recheck_s=0.01)
    assert ssh.call_count == 3


def _forward_proc(stderr: bytes, poll: int | None = None) -> MagicMock:
    proc = MagicMock()
    proc.stderr = io.BytesIO(stderr)
    proc.poll.return_value = poll
    return proc


LISTENING = b"debug1: Local forwarding listening on 127.0.0.1 port {port}.\n"


@pytest.mark.unit
def test_port_forward_retries_fresh_port_when_listener_is_gone(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    h = _bare_harness(tmp_path)
    gone = _forward_proc(LISTENING.replace(b"{port}", b"41001") + b"debug1: channel 0: free\n")
    good = _forward_proc(LISTENING.replace(b"{port}", b"41002"))

    def connect(addr: tuple[str, int], timeout: float) -> MagicMock:
        if addr[1] == 41001:
            raise ConnectionRefusedError(111, "Connection refused")
        return MagicMock()

    with (
        patch("harness.proxmox.pick_free_port", side_effect=[41001, 41002]),
        patch("harness.proxmox.subprocess.Popen", side_effect=[gone, good]),
        patch("harness.proxmox.socket.create_connection", side_effect=connect),
    ):
        port, proc = h.start_port_forward("10.20.0.30", 30300)
    assert (port, proc) == (41002, good)
    gone.terminate.assert_called_once()
    assert h._port_forwards == [good]
    assert "127.0.0.1:41001: ConnectionRefusedError probing the local listener" in caplog.text
    assert "channel 0: free" in caplog.text  # ssh stderr tail is kept for diagnosis


@pytest.mark.unit
def test_port_forward_retries_on_bind_race_then_times_out(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    clock = _FakeClock()
    ports = iter(range(42000, 42100))

    def next_port() -> int:
        clock.now += 10.0
        return next(ports)

    def busy(*_: object, **__: object) -> MagicMock:
        return _forward_proc(
            b"bind [127.0.0.1]:42000: Address already in use\nCould not request local forwarding.\n", poll=255
        )

    with (
        patch("harness.proxmox.pick_free_port", side_effect=next_port),
        patch("harness.proxmox.subprocess.Popen", side_effect=busy),
        pytest.raises(TimeoutError, match=r"30300 within 45.0s; attempts: .*Address already in use") as err,
    ):
        h.start_port_forward("10.20.0.30", 30300, clock=clock)
    # Attempts start at t=0,10,20,30,40 (each pick advances the fake clock 10 s); t=50 is past 45 s.
    assert str(err.value).count("127.0.0.1:420") == 5
    assert h._port_forwards == []


@pytest.mark.unit
def test_port_forward_auth_failure_is_not_retried(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    denied = _forward_proc(b"root@127.0.0.1: Permission denied (publickey).\n", poll=255)
    with (
        patch("harness.proxmox.pick_free_port", return_value=43000),
        patch("harness.proxmox.subprocess.Popen", return_value=denied) as popen,
        pytest.raises(RuntimeError, match="SSH port forward failed: .*Permission denied"),
    ):
        h.start_port_forward("10.20.0.30", 30300)
    assert popen.call_count == 1
