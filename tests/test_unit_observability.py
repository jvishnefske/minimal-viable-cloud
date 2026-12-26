"""Fast unit tests for harness/observability.py (trace parsing, reactive waits, evidence screenshots)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from harness import observability as obs
from tests.test_unit_helpers import _sample_complete_trace


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


@pytest.mark.unit
def test_extract_trace_details_tolerates_malformed_and_detects_upstream_cluster_proxy() -> None:
    malformed = {
        "batches": [
            "not-a-dict",
            {
                "resource": {"attributes": ["bad", {"key": "service.name", "value": {"stringValue": ""}}]},
                "scopeSpans": "not-a-list",
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "edge-proxy.mvc"}},
                        {"key": "os.distro", "value": {"stringValue": "nixos"}},
                    ]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "outbound-hop",
                                "attributes": [
                                    {"key": "upstream_cluster", "value": {"stringValue": "outbound|8080||time-server"}}
                                ],
                            }
                        ]
                    }
                ],
            },
        ]
    }
    summary = obs.extract_trace_details(malformed)
    assert summary.services == frozenset({"edge-proxy.mvc"})
    assert summary.proxy_services == frozenset({"edge-proxy.mvc"})
    assert summary.span_names == frozenset({"outbound-hop"})
    assert summary.distros == frozenset({"nixos"})


@pytest.mark.unit
def test_wait_for_otel_trace_search_mode_and_timeout() -> None:
    clock = _FakeClock(0.0)
    search_resp = MagicMock(status_code=200)
    search_resp.json.return_value = {"traces": [{"traceID": "t-bad"}, {"traceID": "t-good"}]}

    bad_trace = MagicMock(status_code=200)
    bad_trace.json.return_value = {"batches": []}

    good_trace = MagicMock(status_code=200)
    good_trace.json.return_value = _sample_complete_trace("nixos")

    with patch("harness.observability.requests.get", side_effect=[search_resp, bad_trace, good_trace]):
        tid, data = obs.wait_for_otel_trace(
            30320,
            "nixos",
            trace_id=None,
            timeout_s=30,
            wait_next=lambda _r: clock.advance(1.0),
            clock=clock,
        )
    assert tid == "t-good"
    assert data == good_trace.json.return_value

    # Timeout path when Tempo keeps returning 404
    not_found = MagicMock(status_code=404)
    clock2 = _FakeClock(0.0)
    with (
        patch("harness.observability.requests.get", return_value=not_found),
        pytest.raises(TimeoutError, match="Timed out waiting for complete Istio"),
    ):
        obs.wait_for_otel_trace(
            30320,
            "nixos",
            trace_id="abcd" * 8,
            timeout_s=5,
            wait_next=lambda _r: clock2.advance(3.0),
            clock=clock2,
        )


@pytest.mark.unit
def test_wait_for_grafana_health_and_prometheus_metrics() -> None:
    clock = _FakeClock(0.0)
    resp_503 = MagicMock(status_code=503)
    resp_200 = MagicMock(status_code=200)
    with patch(
        "harness.observability.requests.get", side_effect=[requests.ConnectionError("down"), resp_503, resp_200]
    ):
        obs._wait_for_grafana_health(
            30300,
            timeout_s=20,
            wait_next=lambda _r: clock.advance(1.0),
            clock=clock,
        )

    clock_fail = _FakeClock(0.0)
    with (
        patch("harness.observability.requests.get", side_effect=requests.ConnectionError("down")),
        pytest.raises(TimeoutError, match="Grafana did not become healthy"),
    ):
        obs._wait_for_grafana_health(
            30300,
            timeout_s=5,
            wait_next=lambda _r: clock_fail.advance(3.0),
            clock=clock_fail,
        )

    # query_prometheus_scalar empty vs positive
    empty_resp = MagicMock(status_code=200)
    empty_resp.json.return_value = {"data": {"result": []}}
    pos_resp = MagicMock(status_code=200)
    pos_resp.json.return_value = {"data": {"result": [{"value": [1700000000, "0.42"]}]}}

    traffic_calls = 0

    def gen_traffic() -> None:
        nonlocal traffic_calls
        traffic_calls += 1

    clock_m = _FakeClock(0.0)
    with patch("harness.observability.requests.get", side_effect=[empty_resp, pos_resp]):
        rate = obs.wait_for_istio_metrics(
            30300,
            generate_traffic=gen_traffic,
            timeout_s=20,
            wait_next=lambda _r: clock_m.advance(2.0),
            clock=clock_m,
        )
    assert rate == pytest.approx(0.42)
    assert traffic_calls == 2

    clock_m_fail = _FakeClock(0.0)
    with (
        patch("harness.observability.requests.get", return_value=empty_resp),
        pytest.raises(TimeoutError, match="Istio request rate never appeared"),
    ):
        obs.wait_for_istio_metrics(
            30300,
            timeout_s=4,
            wait_next=lambda _r: clock_m_fail.advance(2.5),
            clock=clock_m_fail,
        )


@pytest.mark.unit
def test_collect_and_render_mvc_logs() -> None:
    ok_proc = MagicMock(returncode=0, stdout="line1\nline2\n", stderr="")
    err_proc = MagicMock(returncode=1, stdout="", stderr="pod missing")
    with patch("harness.observability.subprocess.run", side_effect=[ok_proc, err_proc]):
        sections = obs.collect_mvc_logs(
            {"KUBECONFIG": "/tmp/kc"},
            targets=(("deployment/time-server", "time-server"), ("deployment/time-server", "istio-proxy")),
            tail_lines=10,
        )
    assert sections == [
        ("deployment/time-server / time-server", "line1\nline2"),
        ("deployment/time-server / istio-proxy", "[kubectl rc=1] pod missing"),
    ]

    html_doc = obs.render_logs_html(
        [("deployment/time-server / time-server", "GET /time <ok>"), ("empty", "")],
        distro="nixos",
        trace_id="abcd1234",
    )
    assert "id='logs-ready'" in html_doc
    assert "abcd1234" in html_doc
    assert "&lt;ok&gt;" in html_doc
    assert "(no log lines)" in html_doc


def _fake_playwright(png_size: int = 25_000):
    """Build a minimal sync_playwright() context manager mock that writes a PNG file on screenshot()."""
    page = MagicMock()
    page.expect_response.return_value.__enter__ = MagicMock(return_value=None)
    page.expect_response.return_value.__exit__ = MagicMock(return_value=False)

    def _write_png(*, path: str, full_page: bool = True) -> None:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * png_size)

    page.screenshot.side_effect = _write_png
    context = MagicMock()
    context.new_page.return_value = page
    browser = MagicMock()
    browser.new_context.return_value = context
    pw = MagicMock()
    pw.chromium.launch.return_value = browser

    cm = MagicMock()
    cm.__enter__.return_value = pw
    cm.__exit__.return_value = False
    return cm, page


@pytest.mark.unit
def test_evidence_screenshot_helpers_with_mock_playwright(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(obs, "OUTPUT_DIR", tmp_path)
    monkeypatch.setenv("CHROMIUM_EXECUTABLE", "/usr/bin/fake-chromium")

    health_ok = MagicMock(status_code=200)
    prom_ok = MagicMock(status_code=200)
    prom_ok.json.return_value = {"data": {"result": [{"value": [1700000000, "1.25"]}]}}

    cm, page = _fake_playwright()
    with (
        patch("playwright.sync_api.sync_playwright", return_value=cm),
        patch("harness.observability.requests.get", return_value=health_ok),
    ):
        trace_png = obs.capture_grafana_trace_screenshot(30300, "a" * 32, "nixos")
        dash_png = obs.capture_grafana_dashboard_screenshot(30300, "nixos")
    assert trace_png == tmp_path / "grafana-nixos.png"
    assert dash_png == tmp_path / "grafana-dashboard-nixos.png"
    assert trace_png.stat().st_size > 20_000
    assert dash_png.stat().st_size > 20_000

    cm2, _ = _fake_playwright()
    with (
        patch("playwright.sync_api.sync_playwright", return_value=cm2),
        patch("harness.observability.requests.get", side_effect=[health_ok, prom_ok]),
    ):
        prom_png, val = obs.capture_prometheus_query_screenshot(30300, "nixos")
    assert prom_png == tmp_path / "evidence-prometheus-nixos.png"
    assert val == pytest.approx(1.25)

    cm2b, _ = _fake_playwright()
    with (
        patch("playwright.sync_api.sync_playwright", return_value=cm2b),
        patch("harness.observability.requests.get", return_value=prom_ok),
    ):
        prom_direct_png, val_direct = obs.capture_prometheus_query_screenshot(30300, "nixos", prometheus_port=19090)
    assert prom_direct_png == tmp_path / "evidence-prometheus-nixos.png"
    assert val_direct == pytest.approx(1.25)

    cm3, _ = _fake_playwright()
    ok_logs = MagicMock(returncode=0, stdout="2026-12-26T00:00:00Z POST /time.v1.TimeService/GetTime 200\n", stderr="")
    with (
        patch("playwright.sync_api.sync_playwright", return_value=cm3),
        patch("harness.observability.subprocess.run", return_value=ok_logs),
    ):
        logs_png = obs.capture_logs_evidence_screenshot({"KUBECONFIG": "/tmp/kc"}, "nixos", trace_id="a" * 32)
    assert logs_png == tmp_path / "evidence-logs-nixos.png"
    assert logs_png.stat().st_size > 20_000

    # Missing chromium binary error
    monkeypatch.delenv("CHROMIUM_EXECUTABLE", raising=False)
    with patch("harness.observability.shutil.which", return_value=None), pytest.raises(RuntimeError, match="Chromium"):
        obs._find_chromium()
