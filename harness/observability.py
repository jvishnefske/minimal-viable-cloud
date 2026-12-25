"""Istio mTLS Connect RPC verification, OpenTelemetry span assertion in Tempo, and Grafana screenshot capture."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import sync_playwright

from harness.config import OUTPUT_DIR
from harness.guest import GuestCluster
from harness.proxmox import ProxmoxHarness

log = logging.getLogger(__name__)


def verify_client_connect_rpc_over_istio(cluster: GuestCluster, timeout_s: int = 120) -> str:
    """Confirm that time-interval-client successfully calls time-interval-server -> time-server over Istio STRICT mTLS."""
    env = os.environ.copy()
    env["KUBECONFIG"] = str(cluster.kubeconfig_path)
    expected_marker = f"GetInterval OK os={cluster.distro}"
    deadline = time.monotonic() + timeout_s

    last_logs = ""
    while time.monotonic() < deadline:
        res = subprocess.run(
            ["kubectl", "-n", "mvc", "logs", "deployment/time-interval-client", "-c", "time-interval-client", "--tail=30"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            last_logs = res.stdout
            if expected_marker in last_logs:
                for line in reversed(last_logs.splitlines()):
                    if expected_marker in line:
                        log.info("Verified Connect RPC over Istio mTLS (%s): %s", cluster.distro, line)
                        return line
        time.sleep(3)

    raise TimeoutError(
        f"Timed out waiting for '{expected_marker}' in time-interval-client logs:\n{last_logs}"
    )


def _extract_trace_details(trace_json: dict[str, Any]) -> tuple[set[str], set[str], set[str], bool]:
    services: set[str] = set()
    span_names: set[str] = set()
    distros: set[str] = set()
    has_istio_span = False

    for batch in trace_json.get("batches", []):
        for attr in batch.get("resource", {}).get("attributes", []):
            key = attr.get("key")
            val = attr.get("value", {}).get("stringValue")
            if key == "service.name" and val:
                services.add(val)
            elif key == "os.distro" and val:
                distros.add(val)
            elif key == "istio.mesh_id" and val:
                has_istio_span = True
        for scope_spans in batch.get("scopeSpans", []):
            for span in scope_spans.get("spans", []):
                name = span.get("name")
                if name:
                    span_names.add(name)
                for sattr in span.get("attributes", []):
                    k = sattr.get("key")
                    v = sattr.get("value", {}).get("stringValue")
                    if (k == "component" and v == "proxy") or (k == "upstream_cluster" and v):
                        has_istio_span = True
    return services, span_names, distros, has_istio_span


def wait_for_otel_trace(tempo_port: int, distro: str, timeout_s: int = 180) -> tuple[str, dict[str, Any]]:
    """Wait until Tempo has a complete distributed trace across client -> Istio -> interval-server -> Istio -> time-server."""
    expected_services = {
        f"time-interval-client-{distro}",
        f"time-interval-server-{distro}",
        f"time-server-{distro}",
    }
    search_url = f"http://127.0.0.1:{tempo_port}/api/search?limit=25"
    deadline = time.monotonic() + timeout_s

    while time.monotonic() < deadline:
        try:
            r = requests.get(search_url, timeout=10)
            if r.status_code == 200:
                traces = r.json().get("traces", [])
                for t in traces:
                    trace_id = t.get("traceID")
                    if not trace_id:
                        continue
                    tr = requests.get(f"http://127.0.0.1:{tempo_port}/api/traces/{trace_id}", timeout=10)
                    if tr.status_code != 200:
                        continue
                    trace_data = tr.json()
                    services, span_names, distros, has_istio = _extract_trace_details(trace_data)
                    if expected_services.issubset(services) and distro in distros and has_istio:
                        log.info(
                            "Found complete Istio + Connect RPC OTel trace %s for %s: services=%s spans=%s",
                            trace_id,
                            distro,
                            sorted(services),
                            sorted(span_names),
                        )
                        return trace_id, trace_data
        except requests.RequestException as exc:
            log.debug("Waiting for Tempo trace (%s): %s", distro, exc)
        time.sleep(3)

    raise TimeoutError(f"Timed out waiting for complete Istio + Connect RPC OTel trace for {distro} in Tempo")


def capture_grafana_trace_screenshot(grafana_port: int, trace_id: str, distro: str) -> Path:
    """Open Grafana Explore showing the specific OTel trace in Tempo and save a PNG screenshot."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"grafana-{distro}.png"

    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            r = requests.get(f"http://127.0.0.1:{grafana_port}/api/health", timeout=5)
            if r.status_code == 200:
                break
        except requests.RequestException:
            pass
        time.sleep(2)
    else:
        raise TimeoutError(f"Grafana did not become healthy on port {grafana_port}")

    panes = {
        "a": {
            "datasource": "tempo",
            "queries": [
                {
                    "refId": "A",
                    "datasource": {"type": "tempo", "uid": "tempo"},
                    "queryType": "traceql",
                    "query": trace_id,
                }
            ],
            "range": {"from": "now-1h", "to": "now"},
        }
    }
    explore_url = (
        f"http://127.0.0.1:{grafana_port}/explore?schemaVersion=1&orgId=1&panes="
        + urllib.parse.quote(json.dumps(panes, separators=(",", ":")))
    )
    log.info("Opening Grafana Explore for %s trace %s: %s", distro, trace_id, explore_url)

    chromium_bin = os.environ.get("CHROMIUM_EXECUTABLE") or shutil.which("chromium") or shutil.which("google-chrome")
    if not chromium_bin:
        raise RuntimeError("No Chromium executable found (expected CHROMIUM_EXECUTABLE or chromium in PATH)")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=chromium_bin,
            headless=True,
            args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        )
        try:
            context = browser.new_context(viewport={"width": 1600, "height": 1100})
            page = context.new_page()
            page.goto(explore_url, wait_until="domcontentloaded", timeout=60000)

            page.get_by_text(f"time-server-{distro}", exact=False).first.wait_for(timeout=60000)
            page.get_by_text(f"time-interval-server-{distro}", exact=False).first.wait_for(timeout=30000)
            page.get_by_text(f"time-interval-client-{distro}", exact=False).first.wait_for(timeout=30000)

            page.wait_for_timeout(2000)
            page.screenshot(path=str(screenshot_path), full_page=True)
        finally:
            browser.close()

    size_bytes = screenshot_path.stat().st_size
    log.info("Saved Grafana OTel span screenshot: %s (%d bytes)", screenshot_path, size_bytes)
    assert size_bytes > 20_000, f"Grafana screenshot unexpectedly small ({size_bytes} bytes)"
    return screenshot_path


def verify_and_screenshot_cluster(pve: ProxmoxHarness, cluster: GuestCluster) -> tuple[str, Path]:
    """Verify Istio mTLS Connect RPC calls, assert OTel spans in Tempo, and capture Grafana screenshot."""
    # 1. Verify in-mesh client -> time-interval-server -> time-server succeeds over Istio STRICT mTLS
    verify_client_connect_rpc_over_istio(cluster, timeout_s=120)

    tempo_port, tempo_fwd = pve.start_port_forward(cluster.ip, 30320)
    grafana_port, grafana_fwd = pve.start_port_forward(cluster.ip, 30300)
    try:
        # 2. Verify full distributed OTel trace (Connect RPC + Istio Envoy spans) in Tempo
        trace_id, _ = wait_for_otel_trace(tempo_port, cluster.distro, timeout_s=180)

        # 3. Capture Grafana screenshot displaying the OTel spans
        screenshot_path = capture_grafana_trace_screenshot(grafana_port, trace_id, cluster.distro)
        return trace_id, screenshot_path
    finally:
        pve.stop_port_forward(grafana_fwd)
        pve.stop_port_forward(tempo_fwd)
