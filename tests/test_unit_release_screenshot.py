"""Offline unit tests for release Grafana dashboard screenshots, README asset link, and workflows."""

from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from PIL import Image

from harness import observability as obs
from harness.config import REPO_ROOT
from minimal_viable_cloud import __version__

pytestmark = pytest.mark.unit

LATEST_SCREENSHOT_URL = (
    "https://github.com/jvishnefske/minimal-viable-cloud/releases/latest/download/mvc-dashboard.webp"
)
PYPI_BADGE_URL = "https://img.shields.io/pypi/v/minimal-viable-cloud"


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


def _write_test_png(path: Path, width: int = 1440, height: int = 900) -> None:
    """Write a dashboard-like PNG (> 20 KB) that compresses cleanly under the 300 KB WebP budget."""
    from PIL import ImageDraw

    img = Image.new("RGB", (width, height), color=(17, 18, 23))
    draw = ImageDraw.Draw(img)
    for idx in range(6):
        left = 24 + (idx % 3) * (width // 3)
        top = 24 + (idx // 3) * (height // 2)
        draw.rectangle([left, top, left + (width // 3) - 48, top + (height // 2) - 48], fill=(31, 34, 44))
        for step in range(95):
            x0 = left + 16 + step * 4
            y0 = top + 40 + ((step * 23 + idx * 37) % 240)
            draw.line([x0, y0, x0 + 10, y0 + 24], fill=(80 + idx * 25, 180, 120 + (step % 90)), width=2)
    img.save(path, format="PNG")


def test_readme_references_latest_release_screenshot_and_pypi_badge() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    img_tags = re.findall(r"<img\b[^>]*>", readme)
    assert any(LATEST_SCREENSHOT_URL in tag for tag in img_tags), (
        f"README.md must render {LATEST_SCREENSHOT_URL} inside an <img> tag"
    )
    assert PYPI_BADGE_URL in readme, f"README.md must include PyPI shields.io badge {PYPI_BADGE_URL}"

    # Ensure no dashboard screenshot binary is duplicated into the git tree.
    tracked_images = [
        p
        for p in REPO_ROOT.rglob("mvc-dashboard.*")
        if ".git" not in p.parts and "output" not in p.parts and ".venv" not in p.parts
    ]
    assert not tracked_images, f"Dashboard screenshot must not be duplicated into git: {tracked_images}"


def test_release_screenshot_workflow_permissions_and_backfill_dispatch() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "release-screenshot.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    # PyYAML parses unquoted YAML `on:` as boolean True.
    triggers = wf.get("on", wf.get(True))
    assert "v*" in triggers["push"]["tags"]
    assert "tag" in triggers["workflow_dispatch"]["inputs"]
    assert wf["permissions"] == {}

    jobs = wf["jobs"]
    assert jobs["resolve"]["permissions"] == {"contents": "read"}
    assert jobs["screenshot"]["permissions"] == {"contents": "read", "packages": "write"}
    assert jobs["attach-release"]["permissions"] == {"contents": "write"}

    # Ensure id-token is never granted in release-screenshot.yml (belongs only on release.yml publish).
    raw_text = wf_path.read_text(encoding="utf-8")
    assert "id-token" not in raw_text
    assert "--clobber" in raw_text
    assert "mvc-dashboard.webp" in raw_text
    assert "mvc-dashboard-${TAG}.webp" in raw_text
    assert "mvc-dashboard-${TAG}.png" in raw_text


def test_get_package_version_uses_metadata_and_falls_back() -> None:
    with patch("harness.observability.importlib.metadata.version", return_value="9.9.9"):
        assert obs.get_package_version() == "9.9.9"

    with patch(
        "harness.observability.importlib.metadata.version",
        side_effect=importlib.metadata.PackageNotFoundError("minimal-viable-cloud"),
    ):
        assert obs.get_package_version() == __version__


def test_query_and_wait_for_dashboard_metrics() -> None:
    build_ok = MagicMock(status_code=200)
    build_ok.json.return_value = {"data": {"result": [{"metric": {"version": "0.1.0"}, "value": [1700000000, "1"]}]}}
    build_empty = MagicMock(status_code=200)
    build_empty.json.return_value = {"data": {"result": []}}
    scalar_ok = MagicMock(status_code=200)
    scalar_ok.json.return_value = {"data": {"result": [{"value": [1700000000, "3"]}]}}

    with patch("harness.observability.requests.get", return_value=build_empty):
        assert obs.query_prometheus_build_info_version(30300) is None

    clock = _FakeClock(0.0)
    responses = [build_empty, build_ok] + [scalar_ok] * len(obs.DASHBOARD_READY_PROMQL)
    with patch("harness.observability.requests.get", side_effect=responses):
        ver = obs.wait_for_dashboard_metrics(
            30300,
            "0.1.0",
            timeout_s=20,
            wait_next=lambda _r: clock.advance(1.0),
            clock=clock,
        )
    assert ver == "0.1.0"

    clock_fail = _FakeClock(0.0)
    with (
        patch("harness.observability.requests.get", return_value=build_empty),
        pytest.raises(TimeoutError, match="Dashboard metrics never became ready"),
    ):
        obs.wait_for_dashboard_metrics(
            30300,
            "0.1.0",
            timeout_s=4,
            wait_next=lambda _r: clock_fail.advance(2.5),
            clock=clock_fail,
        )


def test_convert_png_to_webp_validates_width_and_size(tmp_path: Path) -> None:
    png_path = tmp_path / "mvc-dashboard.png"
    webp_path = tmp_path / "mvc-dashboard.webp"
    _write_test_png(png_path, width=1440, height=900)

    width, height, webp_bytes = obs.convert_png_to_webp(png_path, webp_path)
    assert width == 1440
    assert height == 900
    assert 0 < webp_bytes < obs.MAX_DASHBOARD_WEBP_BYTES

    # Reject narrow image
    narrow_png = tmp_path / "narrow.png"
    _write_test_png(narrow_png, width=800, height=600)
    with pytest.raises(AssertionError, match="width 800px outside expected range"):
        obs.convert_png_to_webp(narrow_png, tmp_path / "narrow.webp")

    # Reject WebP exceeding budget
    with pytest.raises(AssertionError, match="WebP size"):
        obs.convert_png_to_webp(png_path, tmp_path / "tiny-budget.webp", max_webp_bytes=10)


def test_capture_release_dashboard_screenshot_with_mock_playwright(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHROMIUM_EXECUTABLE", "/usr/bin/fake-chromium")

    page = MagicMock()
    page.expect_response.return_value.__enter__ = MagicMock(return_value=None)
    page.expect_response.return_value.__exit__ = MagicMock(return_value=False)
    page.evaluate.return_value = "0.1.0"
    page.screenshot.side_effect = lambda *, path, full_page=True: _write_test_png(Path(path))

    context = MagicMock()
    context.new_page.return_value = page
    browser = MagicMock()
    browser.new_context.return_value = context
    pw = MagicMock()
    pw.chromium.launch.return_value = browser
    cm = MagicMock()
    cm.__enter__.return_value = pw
    cm.__exit__.return_value = False

    health_ok = MagicMock(status_code=200)
    build_ok = MagicMock(status_code=200)
    build_ok.json.return_value = {"data": {"result": [{"metric": {"version": "0.1.0"}, "value": [1700000000, "1"]}]}}
    scalar_ok = MagicMock(status_code=200)
    scalar_ok.json.return_value = {"data": {"result": [{"value": [1700000000, "4"]}]}}

    responses = [health_ok, build_ok] + [scalar_ok] * len(obs.DASHBOARD_READY_PROMQL)
    with (
        patch("playwright.sync_api.sync_playwright", return_value=cm),
        patch("harness.observability.requests.get", side_effect=responses),
    ):
        png_path, webp_path, rendered_ver = obs.capture_release_dashboard_screenshot(
            30300,
            expected_version="0.1.0",
            output_dir=tmp_path,
        )

    assert rendered_ver == "0.1.0"
    assert png_path == tmp_path / "mvc-dashboard.png"
    assert webp_path == tmp_path / "mvc-dashboard.webp"
    assert png_path.stat().st_size > 20_000
    assert 0 < webp_path.stat().st_size < obs.MAX_DASHBOARD_WEBP_BYTES

    # Version mismatch must fail explicitly
    page.evaluate.return_value = "0.0.0"
    responses_mismatch = [health_ok, build_ok] + [scalar_ok] * len(obs.DASHBOARD_READY_PROMQL)
    with (
        patch("playwright.sync_api.sync_playwright", return_value=cm),
        patch("harness.observability.requests.get", side_effect=responses_mismatch),
        pytest.raises(AssertionError, match="mvc version"),
    ):
        obs.capture_release_dashboard_screenshot(30300, expected_version="0.1.0", output_dir=tmp_path)
