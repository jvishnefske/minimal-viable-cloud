"""Fast unit tests for rolling failure metrics, classification, and audit reporting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.rolling import (
    RequestSample,
    RollingEvent,
    build_rolling_audit,
    classify_error,
    format_audit_markdown,
    percentile,
    save_rolling_audit,
    summarize_samples,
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
