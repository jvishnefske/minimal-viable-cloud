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

from harness.config import OUTPUT_DIR

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TraceSummary:
    services: frozenset[str]
    span_names: frozenset[str]
    distros: frozenset[str]
    proxy_services: frozenset[str]


def _string_attrs(attrs: Any) -> list[tuple[Any, str | None]]:
    """(key, stringValue) pairs of an OTLP attribute list; malformed entries are skipped."""
    if not isinstance(attrs, list):
        return []
    pairs: list[tuple[Any, str | None]] = []
    for attr in attrs:
        if not isinstance(attr, dict):
            continue
        value = attr.get("value")
        text = value.get("stringValue") if isinstance(value, dict) else None
        pairs.append((attr.get("key"), text if isinstance(text, str) else None))
    return pairs


def _dict_list(container: Any, key: str) -> list[dict[str, Any]]:
    """The dict items of container[key] when it is a list, else an empty list."""
    items = container.get(key) if isinstance(container, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _batch_spans(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """All span dicts across a batch's scopeSpans."""
    return [span for scope_spans in _dict_list(batch, "scopeSpans") for span in _dict_list(scope_spans, "spans")]


def _span_is_proxy(span: dict[str, Any]) -> bool:
    for key, text in _string_attrs(span.get("attributes")):
        if (key == "component" and text == "proxy") or (key == "upstream_cluster" and text):
            return True
    return False


def _batch_resource(batch: dict[str, Any]) -> tuple[str | None, set[str], bool]:
    """(service.name, os.distro values, is-Istio) from a batch's resource attributes."""
    svc_name: str | None = None
    distros: set[str] = set()
    is_istio = False
    resource = batch.get("resource")
    for key, text in _string_attrs(resource.get("attributes") if isinstance(resource, dict) else None):
        if not text:
            continue
        if key == "service.name":
            svc_name = text
        elif key == "os.distro":
            distros.add(text)
        elif key == "istio.mesh_id":
            is_istio = True
    return svc_name, distros, is_istio


def extract_trace_details(trace_json: dict[str, Any]) -> TraceSummary:
    """Extract service names, span names, os.distro labels, and Istio Envoy proxy services from a Tempo trace.

    Tolerates malformed or partial Tempo JSON: anything that is not the expected shape is ignored.
    """
    services: set[str] = set()
    span_names: set[str] = set()
    distros: set[str] = set()
    proxy_services: set[str] = set()

    for batch in _dict_list(trace_json, "batches"):
        svc_name, batch_distros, batch_is_istio = _batch_resource(batch)
        distros |= batch_distros
        spans = _batch_spans(batch)
        span_names.update(name for span in spans if isinstance(name := span.get("name"), str) and name)
        if not svc_name:
            continue
        services.add(svc_name)
        if spans and (batch_is_istio or any(_span_is_proxy(span) for span in spans)):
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


class _TraceWait:
    """Deadline-bounded Tempo polling state shared by the exact-ID and TraceQL search strategies."""

    RETRY_UNMATCHED_S = 10.0

    def __init__(self, tempo_port: int, distro: str, timeout_s: int) -> None:
        self.base = f"http://127.0.0.1:{tempo_port}/api"
        self.distro = distro
        self.deadline = time.monotonic() + timeout_s
        self.last_summary: TraceSummary | None = None
        self.seen_unmatched: dict[str, float] = {}

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def request_timeout(self) -> float:
        return min(10.0, max(1.0, self.remaining()))

    def fetch_matching(self, trace_id: str) -> dict[str, Any] | None:
        """Fetch one trace; return its JSON if it has every expected span, else None."""
        tr = requests.get(f"{self.base}/traces/{trace_id}", timeout=self.request_timeout())
        if tr.status_code != 200:
            return None
        trace_data = tr.json()
        summary = extract_trace_details(trace_data)
        self.last_summary = summary
        if not trace_matches_istio_and_rpc(summary, self.distro):
            return None
        log.info(
            "Verified Istio + Connect RPC OTel trace %s for %s: services=%s spans=%s",
            trace_id,
            self.distro,
            sorted(summary.services),
            sorted(summary.span_names),
        )
        return trace_data

    def _search_candidates(self) -> list[str]:
        q = urllib.parse.quote(f'{{resource.service.name="time-server-{self.distro}"}}')
        r = requests.get(f"{self.base}/search?q={q}&limit=20", timeout=self.request_timeout())
        if r.status_code != 200:
            return []
        found = r.json().get("traces", [])
        return [t["traceID"] for t in found if isinstance(t, dict) and isinstance(t.get("traceID"), str)]

    def search_matching(self) -> tuple[str, dict[str, Any]] | None:
        """TraceQL search for the distro's traces; return the first complete one, retrying incomplete ones slowly."""
        for tid in self._search_candidates():
            if self.remaining() <= 0:
                return None
            now = time.monotonic()
            if now - self.seen_unmatched.get(tid, float("-inf")) < self.RETRY_UNMATCHED_S:
                continue
            trace_data = self.fetch_matching(tid)
            if trace_data is not None:
                return tid, trace_data
            self.seen_unmatched[tid] = now
        return None

    def poll_once(self, trace_id: str | None) -> tuple[str, dict[str, Any]] | None:
        try:
            if trace_id is None:
                return self.search_matching()
            trace_data = self.fetch_matching(trace_id)
            return None if trace_data is None else (trace_id, trace_data)
        except (requests.RequestException, ValueError) as exc:
            log.debug("Waiting for Tempo trace %s (%s): %s", trace_id or "search", self.distro, exc)
            return None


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
    waiter = _TraceWait(tempo_port, distro, timeout_s)
    while waiter.remaining() > 0:
        found = waiter.poll_once(trace_id)
        if found is not None:
            return found
        remaining = waiter.remaining()
        if remaining <= 0:
            break
        time.sleep(min(2.0, remaining))

    raise TimeoutError(
        f"Timed out waiting for complete Istio + Connect RPC OTel trace (trace_id={trace_id}) "
        f"for {distro} in Tempo; last_summary={waiter.last_summary}"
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

    # Imported here so trace parsing (unit tests, fuzzing) does not need a browser stack installed.
    from playwright.sync_api import sync_playwright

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
    from playwright.sync_api import sync_playwright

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
