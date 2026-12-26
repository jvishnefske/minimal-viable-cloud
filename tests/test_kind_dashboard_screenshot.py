"""Kind cluster Grafana dashboard screenshot test (version + capabilities).

Selected explicitly by `-m e2e_kind` in .github/workflows/kind-e2e.yml and excluded from `-m unit`.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Iterator

import pytest
from PIL import Image

from harness.config import OUTPUT_DIR
from harness.images import pick_free_port
from harness.observability import (
    MAX_DASHBOARD_WEBP_BYTES,
    MAX_DASHBOARD_WIDTH,
    MIN_DASHBOARD_WIDTH,
    capture_release_dashboard_screenshot,
    get_package_version,
)
from harness.waiting import drain_stream_async, wait_for_log

pytestmark = pytest.mark.e2e_kind


@contextlib.contextmanager
def _reactive_port_forward(namespace: str, target: str, remote_port: int) -> Iterator[int]:
    """Open `kubectl port-forward` and wait reactively on its stdout readiness line (zero sleeps)."""
    local_port = pick_free_port()
    proc = subprocess.Popen(
        ["kubectl", "-n", namespace, "port-forward", target, f"{local_port}:{remote_port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        assert proc.stdout is not None
        wait_for_log(proc.stdout, r"Forwarding from ", timeout_s=30.0)
        drain_stream_async(proc.stdout)
        yield local_port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()


def test_kind_grafana_dashboard_screenshot() -> None:
    """Load the MVC Grafana dashboard with Playwright, assert version + live metrics, and export PNG + WebP."""
    expected_version = get_package_version()
    with _reactive_port_forward("mvc", "svc/grafana", 3000) as grafana_port:
        png_path, webp_path, rendered_version = capture_release_dashboard_screenshot(
            grafana_port,
            expected_version=expected_version,
            output_dir=OUTPUT_DIR,
            k8s_env=dict(os.environ),
        )

    assert rendered_version == expected_version
    assert png_path == OUTPUT_DIR / "mvc-dashboard.png"
    assert webp_path == OUTPUT_DIR / "mvc-dashboard.webp"
    assert png_path.is_file()
    assert webp_path.is_file()
    assert webp_path.stat().st_size < MAX_DASHBOARD_WEBP_BYTES
    with Image.open(webp_path) as img:
        width, _height = img.size
    assert MIN_DASHBOARD_WIDTH <= width <= MAX_DASHBOARD_WIDTH
