"""OpenTelemetry trace verification (Connect RPC + per-hop Istio Envoy spans) and Grafana screenshots."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from playwright.sync_api import sync_playwright

from harness.config import OUTPUT_DIR

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TraceSummary:
    services: frozenset[str]
    span_names: frozenset[str]
    distros: frozenset[str]
    proxy_services: frozenset[str]


def extract_trace_details(trace_json: dict[str, Any]) -> TraceSummary:
    """Extract service names, span names, os.distro labels, and Istio Envoy proxy services from a Tempo trace."""
    services: set[str] = set()
    span_names: set[str] = set()
    distros: set[str] = set()
    proxy_services: set[str] = set()

    for batch in trace_json.get("batches", []):
        svc_name: str | None = None
        batch_is_istio = False
        for attr in batch.get("resource", {}).get("attributes", []):
            key = attr.get("key")
            val = attr.get("value", {}).get("stringValue")
            if key == "service.name" and val:
                svc_name = val
                services.add(val)
            elif key == "os.distro" and val:
                distros.add(val)
            elif key == "istio.mesh_id" and val:
                batch_is_istio = True

        for scope_spans in batch.get("scopeSpans", []):
            for span in scope_spans.get("spans", []):
                name = span.get("name")
                if name:
                    span_names.add(name)
                span_is_proxy = batch_is_istio
                for sattr in span.get("attributes", []):
                    k = sattr.get("key")
                    v = sattr.get("value", {}).get("stringValue")
                    if (k == "component" and v == "proxy") or (k == "upstream_cluster" and v):
                        span_is_proxy = True
                if span_is_proxy and svc_name:
                    proxy_services.add(svc_name)

    return TraceSummary(
        services=frozenset(services),
        span_names=frozenset(span_names),
        distros=frozenset(distros),
        proxy_services=frozenset(proxy_services),
    )


def trace_matches_istio_and_rpc(summary: TraceSummary, distro: str) -> bool:
    """Verify full end-to-end Connect RPC spans AND per-hop Istio Envoy proxy spans."""
    expected_app_services = {
        f"time-interval-client-{distro}",
        f"time-interval-server-{distro}",
        f"time-server-{distro}",
    }
    expected_app_spans = {
        "request-time-interval",
        "interval.v1.TimeIntervalService/GetInterval",
        "wait-interval",
        "time.v1.TimeService/GetTime",
    }
    # Per-hop Istio Envoy sidecar verification: client -> interval-server AND interval-server -> time-server
    expected_proxy_services = {
        "time-interval-client.mvc",
        "time-interval-server.mvc",
        "time-server.mvc",
    }
    expected_hop_spans = {
        "time-interval-server.mvc.svc.cluster.local:8081/*",
        "time-server.mvc.svc.cluster.local:8080/*",
    }

    return (
        expected_app_services.issubset(summary.services)
        and expected_app_spans.issubset(summary.span_names)
        and distro in summary.distros
        and expected_proxy_services.issubset(summary.proxy_services)
        and expected_hop_spans.issubset(summary.span_names)
    )


def wait_for_otel_trace(
    tempo_port: int,
    distro: str,
    *,
    trace_id: str | None = None,
    timeout_s: int = 180,
) -> tuple[str, dict[str, Any]]:
    """Wait until Tempo has the exact distributed trace (or a matching TraceQL trace) with all
    Connect RPC and per-hop Istio Envoy spans.
    """
    deadline = time.monotonic() + timeout_s
    last_summary: TraceSummary | None = None
    seen_unmatched: dict[str, float] = {}

    def _remaining_timeout() -> float:
        return min(10.0, max(1.0, deadline - time.monotonic()))

    while time.monotonic() < deadline:
        if trace_id is not None:
            try:
                tr = requests.get(
                    f"http://127.0.0.1:{tempo_port}/api/traces/{trace_id}",
                    timeout=_remaining_timeout(),
                )
                if tr.status_code == 200:
                    trace_data = tr.json()
                    summary = extract_trace_details(trace_data)
                    last_summary = summary
                    if trace_matches_istio_and_rpc(summary, distro):
                        log.info(
                            "Verified exact Istio + Connect RPC OTel trace %s for %s: services=%s spans=%s",
                            trace_id,
                            distro,
                            sorted(summary.services),
                            sorted(summary.span_names),
                        )
                        return trace_id, trace_data
            except (requests.RequestException, ValueError) as exc:
                log.debug("Waiting for Tempo trace %s (%s): %s", trace_id, distro, exc)
        else:
            q = urllib.parse.quote(f'{{resource.service.name="time-server-{distro}"}}')
            search_url = f"http://127.0.0.1:{tempo_port}/api/search?q={q}&limit=20"
            try:
                r = requests.get(search_url, timeout=_remaining_timeout())
                if r.status_code == 200:
                    for t in r.json().get("traces", []):
                        if time.monotonic() >= deadline:
                            break
                        tid = t.get("traceID")
                        if not tid:
                            continue
                        # Avoid re-fetching incomplete traces every second; retry at most every 10s
                        now = time.monotonic()
                        if tid in seen_unmatched and (now - seen_unmatched[tid]) < 10.0:
                            continue
                        tr = requests.get(
                            f"http://127.0.0.1:{tempo_port}/api/traces/{tid}",
                            timeout=_remaining_timeout(),
                        )
                        if tr.status_code != 200:
                            continue
                        trace_data = tr.json()
                        summary = extract_trace_details(trace_data)
                        last_summary = summary
                        if trace_matches_istio_and_rpc(summary, distro):
                            log.info(
                                "Found complete Istio + Connect RPC OTel trace %s for %s: services=%s spans=%s",
                                tid,
                                distro,
                                sorted(summary.services),
                                sorted(summary.span_names),
                            )
                            return tid, trace_data
                        seen_unmatched[tid] = now
            except (requests.RequestException, ValueError) as exc:
                log.debug("Waiting for Tempo TraceQL search (%s): %s", distro, exc)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(2.0, remaining))

    raise TimeoutError(
        f"Timed out waiting for complete Istio + Connect RPC OTel trace (trace_id={trace_id}) "
        f"for {distro} in Tempo; last_summary={last_summary}"
    )


def capture_grafana_trace_screenshot(grafana_port: int, trace_id: str, distro: str) -> Path:
    """Open Grafana Explore showing the specific OTel trace in Tempo and save a PNG screenshot."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"grafana-{distro}.png"

    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            r = requests.get(
                f"http://127.0.0.1:{grafana_port}/api/health",
                timeout=min(5.0, max(1.0, deadline - time.monotonic())),
            )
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
    explore_url = f"http://127.0.0.1:{grafana_port}/explore?schemaVersion=1&orgId=1&panes=" + urllib.parse.quote(
        json.dumps(panes, separators=(",", ":"))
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


def wait_for_istio_metrics(
    grafana_port: int,
    generate_traffic: Callable[[], object] | None = None,
    timeout_s: float = 240,
) -> None:
    """Block until the dashboard's rate() query returns data (Prometheus via Grafana's datasource proxy).

    ``generate_traffic`` is called each poll so rate() over its 1m window sees successive increases.
    """
    url = f"http://127.0.0.1:{grafana_port}/api/datasources/proxy/uid/prometheus/api/v1/query"
    query = 'sum(rate(istio_requests_total{reporter="destination",destination_workload=~"time-.*"}[1m]))'
    deadline = time.monotonic() + timeout_s
    last = "no response"
    while time.monotonic() < deadline:
        if generate_traffic is not None:
            generate_traffic()
        try:
            r = requests.get(url, params={"query": query}, timeout=5)
            result = r.json().get("data", {}).get("result", []) if r.status_code == 200 else []
            if result and float(result[0]["value"][1]) > 0:
                return
            last = f"HTTP {r.status_code} result={result}"
        except (requests.RequestException, ValueError, KeyError) as exc:
            last = str(exc)
        time.sleep(5)
    raise TimeoutError(f"Istio request rate never appeared in Prometheus: {last}")


def capture_grafana_dashboard_screenshot(grafana_port: int, distro: str) -> Path:
    """Open the provisioned 'MVC Istio mesh' dashboard (Prometheus metrics) and save a PNG screenshot."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"grafana-dashboard-{distro}.png"
    url = f"http://127.0.0.1:{grafana_port}/d/mvc-istio-mesh/mvc-istio-mesh?orgId=1&from=now-15m&to=now&kiosk"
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
            page = browser.new_context(viewport={"width": 1600, "height": 1000}).new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.get_by_text("Request rate by destination").first.wait_for(timeout=60000)
            page.get_by_text("p95 request duration").first.wait_for(timeout=30000)
            page.wait_for_timeout(4000)  # let panels finish querying
            page.screenshot(path=str(screenshot_path), full_page=True)
        finally:
            browser.close()
    size_bytes = screenshot_path.stat().st_size
    log.info("Saved Grafana dashboard screenshot: %s (%d bytes)", screenshot_path, size_bytes)
    assert size_bytes > 20_000, f"Grafana dashboard screenshot unexpectedly small ({size_bytes} bytes)"
    return screenshot_path
