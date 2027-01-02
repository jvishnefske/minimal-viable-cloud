"""Fast unit tests for rolling failure metrics, classification, and audit reporting."""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from harness.rolling import (
    HA_LB_SCRIPT,
    ContinuousLoadTester,
    RequestSample,
    RollingEvent,
    _etcd_probe_script,
    _probe_etcd_member,
    build_rolling_audit,
    classify_error,
    format_audit_markdown,
    percentile,
    query_etcd_member_health,
    save_rolling_audit,
    summarize_samples,
    wait_for_etcd_quorum_and_stability,
)


@pytest.mark.unit
def test_percentile_and_error_classification() -> None:
    assert percentile([], 50) == 0.0
    assert percentile([10.0], 95) == 10.0
    assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50) == 30.0
    assert percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95) == pytest.approx(48.0)

    assert classify_error(RequestSample(1.0, "p", 503, 5.0, None, "unavailable")) == "http_503"
    assert classify_error(RequestSample(1.0, "p", None, 3000.0, None, "Read timed out")) == "io_timeout"
    assert classify_error(RequestSample(1.0, "p", None, 2.0, None, "Connection refused")) == "connection_refused"
    assert classify_error(RequestSample(1.0, "p", None, 2.0, None, "Connection reset by peer")) == "connection_reset"
    assert classify_error(RequestSample(1.0, "p", None, 2.0, None, "unexpected eof")) == "other_error"


@pytest.mark.unit
def test_continuous_load_tester_reactive_wait_for_samples() -> None:
    counter = {"n": 0}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            counter["n"] += 1
            if counter["n"] == 1:
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b"busy")
                return
            self.send_response(200)
            self.send_header("X-LB-Backend", "10.20.0.11" if counter["n"] % 2 == 0 else "10.20.0.12")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, *args: object) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    tester = ContinuousLoadTester(
        f"http://127.0.0.1:{srv.server_port}/rpc",
        concurrency=2,
        request_timeout_s=2.0,
        pause_between_requests_s=0.0,
    )
    try:
        tester.start()
        tester.set_phase("p1", "reactive load")
        samples = tester.wait_for_samples(
            "p1",
            min_total=5,
            min_ok=4,
            required_backends={"10.20.0.11", "10.20.0.12"},
            timeout_s=5.0,
        )
        assert len(samples) >= 5
        assert len(tester.phase_samples("p1")) >= 5
        tester.stop()
        all_samples, events = tester.snapshot()
        assert len(all_samples) >= 5
        assert any(e.name == "p1" for e in events)
        # Stopped tester times out immediately if requirements are unmet
        with pytest.raises(TimeoutError, match="phase 'empty'"):
            tester.wait_for_samples("empty", min_total=1, timeout_s=1.0)
    finally:
        tester.stop()
        srv.shutdown()
        srv.server_close()


@pytest.mark.unit
def test_etcd_probe_query_and_reactive_stability_wait() -> None:
    script = _etcd_probe_script()
    assert "127.0.0.1:2382/health" in script

    pve = MagicMock()
    leader_out = '{"health":"true"}\netcd_server_is_leader 1\netcd_server_leader_changes_seen_total 2\n'
    follower_out = '{"health":"true"}\netcd_server_is_leader 0\netcd_server_leader_changes_seen_total 2\n'
    pve.guest_ssh.side_effect = [
        subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=leader_out, stderr=""),
        subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=follower_out, stderr=""),
        subprocess.CompletedProcess(args=["ssh"], returncode=1, stdout="", stderr="down"),
    ]
    info = query_etcd_member_health(pve, ["10.20.0.11", "10.20.0.12", "10.20.0.13"])
    assert info["healthy_count"] == 2
    assert info["leader"] == "10.20.0.11"
    assert info["raft_term"] == 2

    pve_err = MagicMock()
    pve_err.guest_ssh.side_effect = subprocess.TimeoutExpired("ssh", 15)
    assert "TimeoutExpired" in str(_probe_etcd_member(pve_err, "10.20.0.11", "core", script))

    # wait_for_etcd_quorum_and_stability with fake clock & fake waiter (zero real sleep)
    now = {"t": 0.0}
    healthy = {"healthy_count": 3, "leader": "10.20.0.11", "raft_term": 4}
    degraded = {"healthy_count": 2, "leader": "10.20.0.11", "raft_term": 4}

    def advance(_rem: float) -> None:
        now["t"] += 1.0

    with patch(
        "harness.rolling.query_etcd_member_health",
        side_effect=[RuntimeError("transient"), degraded, healthy, healthy],
    ):
        stable = wait_for_etcd_quorum_and_stability(
            pve,
            ["10.20.0.11", "10.20.0.12", "10.20.0.13"],
            timeout_s=20,
            wait_next=advance,
            clock=lambda: now["t"],
        )
    assert stable == healthy

    now2 = {"t": 0.0}
    with (
        patch("harness.rolling.query_etcd_member_health", return_value=degraded),
        pytest.raises(TimeoutError, match="healthy stable etcd cluster"),
    ):
        wait_for_etcd_quorum_and_stability(
            pve,
            ["10.20.0.11", "10.20.0.12", "10.20.0.13"],
            timeout_s=3,
            wait_next=lambda _r: now2.__setitem__("t", now2["t"] + 2.0),
            clock=lambda: now2["t"],
        )


@pytest.mark.unit
def test_ha_lb_script_is_valid_python_with_reactive_endpoints() -> None:
    compile(HA_LB_SCRIPT, "mvc-ha-lb.py", "exec")
    assert "/_lb/events" in HA_LB_SCRIPT
    assert 'sd_notify("READY=1")' in HA_LB_SCRIPT


@pytest.mark.unit
def test_ha_lb_events_stream_delivers_each_snapshot_without_more_state_changes() -> None:
    """A quiet LB (no backend transitions) must still deliver its current snapshot line.

    An unframed (Connection: close) body makes requests' iter_lines block on a 512-byte read, so a
    snapshot shorter than that never arrives while the backends stay stable.
    """
    ns: dict[str, object] = {"__name__": "mvc_ha_lb"}
    with patch.dict("os.environ", {"LB_BACKENDS": "10.20.0.11,10.20.0.12,10.20.0.13"}):
        exec(compile(HA_LB_SCRIPT, "mvc-ha-lb.py", "exec"), ns)  # noqa: S102 - our own embedded script
    srv = ns["ThreadedTCPServer"](("127.0.0.1", 0), ns["LBHandler"])  # type: ignore[operator]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        with requests.get(f"http://127.0.0.1:{port}/_lb/events", stream=True, timeout=(2, 3)) as resp:
            first = next(resp.iter_lines(decode_unicode=True))
        assert set(json.loads(first)["backends"]) == {"10.20.0.11", "10.20.0.12", "10.20.0.13"}
    finally:
        ns["stop_event"].set()  # type: ignore[attr-defined]
        with ns["state_cond"]:  # type: ignore[attr-defined]
            ns["state_cond"].notify_all()  # type: ignore[attr-defined]
        srv.shutdown()
        srv.server_close()


@pytest.mark.unit
def test_build_and_save_rolling_audit(tmp_path: Path) -> None:
    samples = [
        RequestSample(100.0, "step1_baseline", 200, 30.0, "10.20.0.11", None),
        RequestSample(100.5, "step1_baseline", 200, 35.0, "10.20.0.12", None),
        RequestSample(101.0, "step1_baseline", 200, 40.0, "10.20.0.13", None),
        RequestSample(110.0, "step2_host1_off", 502, 50.0, None, "bad gateway"),
        RequestSample(111.5, "step2_host1_off", None, 3000.0, None, "Read timed out"),
        RequestSample(112.0, "step2_host1_off", 200, 38.0, "10.20.0.12", None),
        RequestSample(112.5, "step2_host1_off", 200, 39.0, "10.20.0.13", None),
    ]
    events = [
        RollingEvent(100.0, "step1_baseline", "baseline"),
        RollingEvent(110.0, "step2_host1_off", "power off host 1"),
    ]

    stats = summarize_samples(samples)
    assert stats["total"] == 7
    assert stats["ok"] == 5
    assert stats["errors"] == 2
    assert stats["error_types"] == {"http_502": 1, "io_timeout": 1}
    assert stats["error_burst_duration_s"] == 1.5
    assert stats["error_examples"] == ["1x -: bad gateway", "1x -: Read timed out"]

    audit = build_rolling_audit(samples, events)
    assert set(audit["phases"].keys()) == {"step1_baseline", "step2_host1_off"}
    assert audit["phases"]["step1_baseline"]["errors"] == 0
    assert audit["phases"]["step2_host1_off"]["errors"] == 2

    md = format_audit_markdown(audit)
    assert "# Rolling Host Power-Off Audit Report" in md
    assert "step1_baseline" in md
    assert "step2_host1_off" in md

    json_path, md_path = save_rolling_audit(audit, tmp_path)
    assert json.loads(json_path.read_text(encoding="utf-8"))["overall"]["ok"] == 5
    assert "Rolling Host Power-Off Audit Report" in md_path.read_text(encoding="utf-8")
