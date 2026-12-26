"""OpenTelemetry trace verification (Connect RPC + per-hop Istio Envoy spans) and evidence screenshots."""

from __future__ import annotations

import html
import importlib.metadata
import json
import logging
import math
import os
import shutil
import subprocess
import time
import urllib.parse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from harness.config import OUTPUT_DIR
from harness.waiting import wait_until, wait_with_process_stream

log = logging.getLogger(__name__)

ISTIO_RATE_PROMQL = 'sum(rate(istio_requests_total{reporter="destination",destination_workload=~"time-.*"}[1m]))'
MVC_BUILD_INFO_PROMQL = "mvc_build_info"
DASHBOARD_VIEWPORT_WIDTH = 1440
DASHBOARD_VIEWPORT_HEIGHT = 960
MIN_DASHBOARD_WIDTH = 1280
MAX_DASHBOARD_WIDTH = 1600
MAX_DASHBOARD_WEBP_BYTES = 300_000
DASHBOARD_REQUIRED_TITLES: tuple[str, ...] = (
    "mvc version",
    "mTLS STRICT",
    "Flux Ready",
    "Capabilities",
    "Sidecar-injected pods",
    "Request rate",
    "p99 latency",
    "Traces (Tempo)",
    "Request rate by destination",
)
DASHBOARD_DATA_PANELS: tuple[str, ...] = (
    "mTLS STRICT",
    "Flux Ready",
    "Sidecar-injected pods",
    "Request rate",
    "p99 latency",
    "Traces (Tempo)",
)
DASHBOARD_READY_PROMQL: tuple[tuple[str, str], ...] = (
    ("request rate", ISTIO_RATE_PROMQL),
    (
        "mTLS STRICT",
        '100 * sum(istio_requests_total{reporter="destination",destination_workload=~"time-.*",connection_security_policy="mutual_tls"}) / sum(istio_requests_total{reporter="destination",destination_workload=~"time-.*"})',
    ),
    ("sidecar-injected pods", 'sum(up{job="istio-proxies"} == 1)'),
    (
        "p99 latency",
        'histogram_quantile(0.99, sum by (le) (rate(istio_request_duration_milliseconds_bucket{reporter="destination",destination_workload=~"time-.*"}[1m])))',
    ),
    ("Tempo traces", "sum(tempo_ingester_traces_created_total) or sum(tempo_distributor_spans_received_total)"),
    (
        "Flux controllers",
        'count(gotk_reconcile_condition{job="flux-controllers",type="Ready",status="True"} == 1) or count(gotk_reconcile_duration_seconds_count{job="flux-controllers"} > 0) or sum(up{job="flux-controllers"} == 1)',
    ),
)
_CLIENT_DEPLOYMENT = "deployment/time-interval-client"
_CLIENT_LOG_STREAM_CMD: tuple[str, ...] = (
    "kubectl",
    "-n",
    "mvc",
    "logs",
    "-f",
    _CLIENT_DEPLOYMENT,
    "-c",
    "time-interval-client",
    "--tail=0",
)
_CHROMIUM_ARGS: list[str] = ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"]
_GRAFANA_HEALTH_DESC = "Grafana /api/health"
_PROM_METRICS_DESC = "Istio Prometheus metrics"
_PANEL_TEXT_JS = """
const readPanelText = (title) => {
    const header = document.querySelector(`[data-testid="data-testid Panel header ${title}"]`);
    let panel = header ? header.closest('section, .react-grid-item, [data-viz-panel-key]') : null;
    if (!panel) {
        const candidates = Array.from(document.querySelectorAll('section, .react-grid-item'));
        panel = candidates.find((el) => {
            const h = el.querySelector('h2, [data-testid*="Panel header"]');
            return h && h.textContent && h.textContent.trim() === title;
        }) || null;
    }
    if (!panel) return null;
    const content = panel.querySelector('[data-testid="data-testid panel content"], .panel-content') || panel;
    let text = (content.innerText || content.textContent || '').trim();
    if (content === panel && text.startsWith(title)) {
        text = text.slice(title.length).trim();
    }
    return text;
};
"""

DEFAULT_LOG_TARGETS: tuple[tuple[str, str], ...] = (
    ("deployment/time-server", "time-server"),
    ("deployment/time-server", "istio-proxy"),
    ("deployment/time-interval-server", "time-interval-server"),
    ("deployment/time-interval-server", "istio-proxy"),
    (_CLIENT_DEPLOYMENT, "time-interval-client"),
)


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
    """Deadline-bounded Tempo check state shared by the exact-ID and TraceQL search strategies."""

    RETRY_UNMATCHED_S = 10.0

    def __init__(
        self,
        tempo_port: int,
        distro: str,
        timeout_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.base = f"http://127.0.0.1:{tempo_port}/api"
        self.distro = distro
        self.clock = clock
        self.deadline = clock() + timeout_s
        self.last_summary: TraceSummary | None = None
        self.seen_unmatched: dict[str, float] = {}

    def remaining(self) -> float:
        return self.deadline - self.clock()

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
            now = self.clock()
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
    timeout_s: float = 180,
    k8s_env: dict[str, str] | None = None,
    wait_next: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str, dict[str, Any]]:
    """Wait until Tempo has the exact distributed trace (or a matching TraceQL trace) with all
    Connect RPC and per-hop Istio Envoy spans.

    When ``k8s_env`` is supplied, blocks reactively on the live ``time-interval-client`` log
    stream so every completed cluster RPC triggers a Tempo re-check with zero sleeping.
    """
    waiter = _TraceWait(tempo_port, distro, timeout_s, clock=clock)

    def _check() -> tuple[str, dict[str, Any]] | None:
        return waiter.poll_once(trace_id)

    try:
        if wait_next is not None:
            return wait_until(_check, wait_next, timeout_s, clock=clock, description=f"Tempo trace {trace_id}")
        if k8s_env is not None:
            return wait_with_process_stream(
                [
                    "kubectl",
                    "-n",
                    "mvc",
                    "logs",
                    "-f",
                    _CLIENT_DEPLOYMENT,
                    "-c",
                    "time-interval-client",
                    "--tail=0",
                ],
                _check,
                timeout_s,
                env=k8s_env,
                clock=clock,
                description=f"Tempo trace {trace_id}",
            )
        return wait_until(_check, None, timeout_s, clock=clock, description=f"Tempo trace {trace_id}")
    except TimeoutError as exc:
        raise TimeoutError(
            f"Timed out waiting for complete Istio + Connect RPC OTel trace (trace_id={trace_id}) "
            f"for {distro} in Tempo; last_summary={waiter.last_summary}"
        ) from exc


def _find_chromium() -> str:
    chromium_bin = os.environ.get("CHROMIUM_EXECUTABLE") or shutil.which("chromium") or shutil.which("google-chrome")
    if not chromium_bin:
        raise RuntimeError("No Chromium executable found (expected CHROMIUM_EXECUTABLE or chromium in PATH)")
    return chromium_bin


def _wait_for_grafana_health(
    grafana_port: int,
    *,
    timeout_s: float = 120,
    k8s_env: dict[str, str] | None = None,
    wait_next: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Wait reactively until Grafana `/api/health` responds HTTP 200."""
    deadline = clock() + timeout_s

    def _check() -> bool | None:
        remaining = deadline - clock()
        try:
            r = requests.get(
                f"http://127.0.0.1:{grafana_port}/api/health",
                timeout=min(5.0, max(1.0, remaining)),
            )
            if r.status_code == 200:
                return True
        except requests.RequestException:
            pass
        return None

    try:
        if wait_next is not None:
            wait_until(_check, wait_next, timeout_s, clock=clock, description=_GRAFANA_HEALTH_DESC)
        elif k8s_env is not None:
            wait_with_process_stream(
                ["kubectl", "-n", "mvc", "logs", "-f", "deployment/grafana", "--tail=20"],
                _check,
                timeout_s,
                env=k8s_env,
                clock=clock,
                description=_GRAFANA_HEALTH_DESC,
            )
        else:
            wait_until(_check, None, timeout_s, clock=clock, description=_GRAFANA_HEALTH_DESC)
    except TimeoutError as exc:
        raise TimeoutError(f"Grafana did not become healthy on port {grafana_port}") from exc


def _wait_for_grafana_render_settled(page: Any, *, timeout_ms: int = 30000) -> None:
    """Wait reactively for Grafana network activity, spinners, and animation frames to settle."""
    page.wait_for_load_state("networkidle", timeout=timeout_ms)
    page.wait_for_function(
        """() => {
            const spinners = document.querySelectorAll('[data-testid="Spinner"], .panel-loading');
            return Array.from(spinners).every((el) => el.offsetParent === null);
        }""",
        timeout=timeout_ms,
    )
    page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def _wait_for_canvases(page: Any, min_count: int = 1, *, timeout_ms: int = 45000) -> None:
    """Wait reactively until at least ``min_count`` chart canvases have rendered with non-zero dimensions."""
    page.wait_for_function(
        f"""() => {{
            const canvases = Array.from(document.querySelectorAll('canvas'));
            return canvases.filter((c) => c.width > 0 && c.height > 0).length >= {min_count};
        }}""",
        timeout=timeout_ms,
    )


def capture_grafana_trace_screenshot(
    grafana_port: int,
    trace_id: str,
    distro: str,
    *,
    k8s_env: dict[str, str] | None = None,
) -> Path:
    """Open Grafana Explore showing the specific OTel trace in Tempo and save a PNG screenshot."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"grafana-{distro}.png"
    _wait_for_grafana_health(grafana_port, k8s_env=k8s_env)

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

    chromium_bin = _find_chromium()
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
            page.get_by_text("GetTime", exact=False).first.wait_for(timeout=30000)
            _wait_for_grafana_render_settled(page)
            page.screenshot(path=str(screenshot_path), full_page=True)
        finally:
            browser.close()

    size_bytes = screenshot_path.stat().st_size
    log.info("Saved Grafana OTel span screenshot: %s (%d bytes)", screenshot_path, size_bytes)
    assert size_bytes > 20_000, f"Grafana screenshot unexpectedly small ({size_bytes} bytes)"
    return screenshot_path


def query_prometheus_scalar(
    grafana_port: int,
    query: str = ISTIO_RATE_PROMQL,
    *,
    timeout_s: float = 5.0,
    prometheus_port: int | None = None,
) -> float:
    """Execute an instant PromQL query (directly on Prometheus or via Grafana proxy) and return its float value."""
    if prometheus_port is not None:
        url = f"http://127.0.0.1:{prometheus_port}/api/v1/query"
    else:
        url = f"http://127.0.0.1:{grafana_port}/api/datasources/proxy/uid/prometheus/api/v1/query"
    r = requests.get(url, params={"query": query}, timeout=timeout_s)
    r.raise_for_status()
    result = r.json().get("data", {}).get("result", [])
    if not result:
        return 0.0
    return float(result[0]["value"][1])


def wait_for_istio_metrics(
    grafana_port: int,
    generate_traffic: Callable[[], object] | None = None,
    timeout_s: float = 240,
    *,
    query: str = ISTIO_RATE_PROMQL,
    k8s_env: dict[str, str] | None = None,
    wait_next: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> float:
    """Block reactively until the PromQL rate() query returns > 0 via Grafana's Prometheus proxy.

    When ``k8s_env`` is supplied, blocks on the ``time-interval-client`` log stream so each
    completed cluster RPC cycle triggers the next Prometheus check with zero sleeping.
    Returns the observed positive query value.
    """
    last = "no response"

    def _check() -> float | None:
        nonlocal last
        if generate_traffic is not None:
            generate_traffic()
        try:
            val = query_prometheus_scalar(grafana_port, query, timeout_s=5.0)
            if val > 0:
                log.info("Prometheus query returned positive value %.6f for %s", val, query)
                return val
            last = f"value={val}"
        except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
            last = str(exc)
        return None

    try:
        if wait_next is not None:
            return wait_until(_check, wait_next, timeout_s, clock=clock, description=_PROM_METRICS_DESC)
        if k8s_env is not None:
            return wait_with_process_stream(
                [
                    "kubectl",
                    "-n",
                    "mvc",
                    "logs",
                    "-f",
                    _CLIENT_DEPLOYMENT,
                    "-c",
                    "time-interval-client",
                    "--tail=0",
                ],
                _check,
                timeout_s,
                env=k8s_env,
                clock=clock,
                description=_PROM_METRICS_DESC,
            )
        return wait_until(_check, None, timeout_s, clock=clock, description=_PROM_METRICS_DESC)
    except TimeoutError as exc:
        raise TimeoutError(f"Istio request rate never appeared in Prometheus: {last}") from exc


def capture_grafana_dashboard_screenshot(
    grafana_port: int,
    distro: str,
    *,
    k8s_env: dict[str, str] | None = None,
) -> Path:
    """Open the provisioned 'MVC Istio mesh' dashboard (Prometheus metrics) and save a PNG screenshot."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"grafana-dashboard-{distro}.png"
    _wait_for_grafana_health(grafana_port, k8s_env=k8s_env)
    url = f"http://127.0.0.1:{grafana_port}/d/mvc-istio-mesh/mvc-istio-mesh?orgId=1&from=now-15m&to=now&kiosk"
    chromium_bin = _find_chromium()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=chromium_bin,
            headless=True,
            args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_context(viewport={"width": 1600, "height": 1000}).new_page()
            with page.expect_response(
                lambda resp: "/api/ds/query" in resp.url and resp.status == 200,
                timeout=60000,
            ):
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.get_by_text("Request rate by destination").first.wait_for(timeout=60000)
            page.get_by_text("p95 request duration").first.wait_for(timeout=30000)
            _wait_for_canvases(page, min_count=1, timeout_ms=45000)
            _wait_for_grafana_render_settled(page)
            page.screenshot(path=str(screenshot_path), full_page=True)
        finally:
            browser.close()
    size_bytes = screenshot_path.stat().st_size
    log.info("Saved Grafana dashboard screenshot: %s (%d bytes)", screenshot_path, size_bytes)
    assert size_bytes > 20_000, f"Grafana dashboard screenshot unexpectedly small ({size_bytes} bytes)"
    return screenshot_path


def get_package_version(distribution: str = "minimal-viable-cloud") -> str:
    """Return the installed package version from importlib.metadata (falling back to source __version__)."""
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        from minimal_viable_cloud import __version__

        return __version__


def query_prometheus_build_info_version(
    grafana_port: int,
    *,
    timeout_s: float = 5.0,
) -> str | None:
    """Read the `version` label from `mvc_build_info` via Grafana's Prometheus datasource proxy."""
    url = f"http://127.0.0.1:{grafana_port}/api/datasources/proxy/uid/prometheus/api/v1/query"
    resp = requests.get(url, params={"query": MVC_BUILD_INFO_PROMQL}, timeout=timeout_s)
    resp.raise_for_status()
    results = resp.json().get("data", {}).get("result", [])
    if not results:
        return None
    version = results[0].get("metric", {}).get("version")
    return str(version).strip() if isinstance(version, str) and version.strip() else None


def wait_for_dashboard_metrics(
    grafana_port: int,
    expected_version: str,
    *,
    timeout_s: float = 240,
    k8s_env: dict[str, str] | None = None,
    wait_next: Callable[[float], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Wait reactively until `mvc_build_info` and every capability PromQL query return live data."""
    last = "no response"

    def _check() -> str | None:
        nonlocal last
        try:
            observed_ver = query_prometheus_build_info_version(grafana_port, timeout_s=5.0)
            if observed_ver != expected_version:
                last = f"mvc_build_info version={observed_ver!r} (expected {expected_version!r})"
                return None
            for label, promql in DASHBOARD_READY_PROMQL:
                val = query_prometheus_scalar(grafana_port, promql, timeout_s=5.0)
                if val <= 0 or math.isnan(val):
                    last = f"{label} returned {val}"
                    return None
            return observed_ver
        except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
            last = str(exc)
            return None

    desc = "Grafana dashboard Prometheus metrics"
    try:
        if wait_next is not None:
            return wait_until(_check, wait_next, timeout_s, clock=clock, description=desc)
        if k8s_env is not None:
            return wait_with_process_stream(
                _CLIENT_LOG_STREAM_CMD,
                _check,
                timeout_s,
                env=k8s_env,
                clock=clock,
                description=desc,
            )
        return wait_until(_check, None, timeout_s, clock=clock, description=desc)
    except TimeoutError as exc:
        raise TimeoutError(f"Dashboard metrics never became ready in Prometheus: {last}") from exc


def convert_png_to_webp(
    png_path: Path,
    webp_path: Path,
    *,
    quality: int = 80,
    min_width: int = MIN_DASHBOARD_WIDTH,
    max_width: int = MAX_DASHBOARD_WIDTH,
    max_webp_bytes: int = MAX_DASHBOARD_WEBP_BYTES,
) -> tuple[int, int, int]:
    """Convert a captured dashboard PNG to WebP and validate its dimensions and byte budget."""
    from PIL import Image

    with Image.open(png_path) as img:
        width, height = img.size
        if not (min_width <= width <= max_width):
            raise AssertionError(f"Dashboard width {width}px outside expected range {min_width}..{max_width}px")
        img.save(webp_path, format="WEBP", quality=quality, method=6)

    webp_bytes = webp_path.stat().st_size
    if webp_bytes <= 0 or webp_bytes >= max_webp_bytes:
        raise AssertionError(f"Dashboard WebP size {webp_bytes} bytes outside expected (0, {max_webp_bytes}) bytes")
    return width, height, webp_bytes


def _wait_for_dashboard_panels(page: Any, *, expected_version: str, timeout_ms: int = 60000) -> str:
    """Wait reactively until the version panel and capability panels have live data, returning the version string."""
    for title in DASHBOARD_REQUIRED_TITLES:
        page.get_by_text(title, exact=False).first.wait_for(timeout=timeout_ms)

    page.wait_for_function(
        f"""([expectedVersion, dataPanels]) => {{
            {_PANEL_TEXT_JS}
            const emptyRe = /^(no data|loading|n\\/a|-)$/i;
            const verText = readPanelText("mvc version");
            if (!verText || emptyRe.test(verText) || verText !== expectedVersion) {{
                return false;
            }}
            for (const title of dataPanels) {{
                const text = readPanelText(title);
                if (!text || emptyRe.test(text) || !/\\d/.test(text)) {{
                    return false;
                }}
            }}
            return true;
        }}""",
        arg=[expected_version, list(DASHBOARD_DATA_PANELS)],
        timeout=timeout_ms,
    )
    rendered = page.evaluate(
        f"""() => {{
            {_PANEL_TEXT_JS}
            return readPanelText("mvc version") || "";
        }}"""
    )
    return str(rendered).strip()


def capture_release_dashboard_screenshot(
    grafana_port: int,
    *,
    expected_version: str | None = None,
    output_dir: Path | None = None,
    k8s_env: dict[str, str] | None = None,
    webp_quality: int = 80,
) -> tuple[Path, Path, str]:
    """Capture the release Grafana dashboard as PNG + WebP after reactively verifying version and live metrics."""
    version = expected_version or get_package_version()
    target_dir = output_dir or OUTPUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    png_path = target_dir / "mvc-dashboard.png"
    webp_path = target_dir / "mvc-dashboard.webp"

    _wait_for_grafana_health(grafana_port, k8s_env=k8s_env)
    wait_for_dashboard_metrics(grafana_port, version, k8s_env=k8s_env)

    url = f"http://127.0.0.1:{grafana_port}/d/mvc-istio-mesh/mvc-istio-mesh?orgId=1&from=now-15m&to=now&kiosk"
    chromium_bin = _find_chromium()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=chromium_bin,
            headless=True,
            args=_CHROMIUM_ARGS,
        )
        try:
            page = browser.new_context(
                viewport={"width": DASHBOARD_VIEWPORT_WIDTH, "height": DASHBOARD_VIEWPORT_HEIGHT}
            ).new_page()
            with page.expect_response(
                lambda resp: "/api/ds/query" in resp.url and resp.status == 200,
                timeout=60000,
            ):
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            rendered_version = _wait_for_dashboard_panels(page, expected_version=version, timeout_ms=60000)
            _wait_for_canvases(page, min_count=1, timeout_ms=45000)
            _wait_for_grafana_render_settled(page)
            page.screenshot(path=str(png_path), full_page=True)
        finally:
            browser.close()

    if rendered_version != version:
        raise AssertionError(f"Dashboard 'mvc version' panel rendered {rendered_version!r}, expected {version!r}")

    png_bytes = png_path.stat().st_size
    if png_bytes <= 20_000:
        raise AssertionError(f"Grafana release screenshot unexpectedly small ({png_bytes} bytes)")

    width, height, webp_bytes = convert_png_to_webp(png_path, webp_path, quality=webp_quality)
    log.info(
        "Saved release Grafana dashboard screenshots: %s (%d bytes), %s (%d bytes, %dx%d, version=%s)",
        png_path,
        png_bytes,
        webp_path,
        webp_bytes,
        width,
        height,
        rendered_version,
    )
    return png_path, webp_path, rendered_version


def capture_prometheus_query_screenshot(
    grafana_port: int,
    distro: str,
    *,
    query: str = ISTIO_RATE_PROMQL,
    k8s_env: dict[str, str] | None = None,
    prometheus_port: int | None = None,
) -> tuple[Path, float]:
    """Verify the PromQL query returns > 0 and screenshot the Prometheus expression browser (or Grafana Explore)."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"evidence-prometheus-{distro}.png"
    if prometheus_port is None:
        _wait_for_grafana_health(grafana_port, k8s_env=k8s_env)

    observed = query_prometheus_scalar(grafana_port, query, prometheus_port=prometheus_port)
    assert observed > 0, f"Expected Prometheus query result > 0 before screenshot, got {observed} for {query}"

    if prometheus_port is not None:
        params = urllib.parse.urlencode(
            {
                "g0.expr": query,
                "g0.tab": "0",
                "g0.stacked": "0",
                "g0.show_exemplars": "0",
                "g0.range_input": "15m",
            }
        )
        target_url = f"http://127.0.0.1:{prometheus_port}/graph?{params}"
        query_endpoint = "/api/v1/query_range"
    else:
        panes = {
            "a": {
                "datasource": "prometheus",
                "queries": [
                    {
                        "refId": "A",
                        "datasource": {"type": "prometheus", "uid": "prometheus"},
                        "editorMode": "code",
                        "expr": query,
                        "legendFormat": "__auto",
                        "range": True,
                        "instant": False,
                    }
                ],
                "range": {"from": "now-15m", "to": "now"},
            }
        }
        target_url = f"http://127.0.0.1:{grafana_port}/explore?schemaVersion=1&orgId=1&panes=" + urllib.parse.quote(
            json.dumps(panes, separators=(",", ":"))
        )
        query_endpoint = "/api/ds/query"
    log.info("Opening Prometheus query view for %s (rate=%.4f): %s", distro, observed, target_url)

    chromium_bin = _find_chromium()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=chromium_bin,
            headless=True,
            args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_context(viewport={"width": 1600, "height": 1000}).new_page()
            with page.expect_response(
                lambda resp: query_endpoint in resp.url and resp.status == 200,
                timeout=60000,
            ):
                page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            _wait_for_canvases(page, min_count=1, timeout_ms=45000)
            _wait_for_grafana_render_settled(page)
            page.screenshot(path=str(screenshot_path), full_page=True)
        finally:
            browser.close()

    size_bytes = screenshot_path.stat().st_size
    log.info("Saved Prometheus query screenshot: %s (%d bytes, value=%.4f)", screenshot_path, size_bytes, observed)
    assert size_bytes > 20_000, f"Prometheus screenshot unexpectedly small ({size_bytes} bytes)"
    return screenshot_path, observed


def collect_mvc_logs(
    k8s_env: dict[str, str],
    *,
    targets: Sequence[tuple[str, str]] = DEFAULT_LOG_TARGETS,
    tail_lines: int = 40,
) -> list[tuple[str, str]]:
    """Collect recent container logs from mvc workloads and their Istio Envoy sidecars via kubectl."""
    sections: list[tuple[str, str]] = []
    for workload, container in targets:
        res = subprocess.run(
            ["kubectl", "-n", "mvc", "logs", workload, "-c", container, f"--tail={tail_lines}"],
            env=k8s_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        body = res.stdout.strip()
        if res.returncode != 0 and not body:
            body = f"[kubectl rc={res.returncode}] {res.stderr.strip()}"
        sections.append((f"{workload} / {container}", body))
    return sections


def render_logs_html(
    sections: Sequence[tuple[str, str]],
    *,
    distro: str,
    trace_id: str | None = None,
) -> str:
    """Render collected Kubernetes workload and Istio sidecar logs into a self-contained dark-mode HTML page."""
    blocks: list[str] = []
    for title, text in sections:
        lines = text.splitlines() if text else []
        escaped_title = html.escape(title)
        escaped_body = html.escape(text or "(no log lines)")
        blocks.append(
            f'<section class="card">'
            f'<div class="card-head"><span class="badge">{escaped_title}</span>'
            f'<span class="meta">{len(lines)} lines</span></div>'
            f"<pre>{escaped_body}</pre>"
            f"</section>"
        )
    trace_badge = f" | trace_id: <code>{html.escape(trace_id)}</code>" if trace_id else ""
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>MVC Container Logs</title>"
        "<style>"
        "body{margin:0;padding:24px;background:#0f1419;color:#e6edf3;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;}"
        "h1{margin:0 0 8px 0;font-size:20px;color:#58a6ff;}"
        ".sub{margin:0 0 18px 0;font-size:13px;color:#8b949e;}"
        ".card{background:#161b22;border:1px solid #30363d;border-radius:8px;margin-bottom:16px;overflow:hidden;}"
        ".card-head{display:flex;justify-content:space-between;align-items:center;padding:8px 12px;"
        "background:#1f2630;border-bottom:1px solid #30363d;}"
        ".badge{font-weight:700;font-size:13px;color:#79c0ff;}"
        ".meta{font-size:12px;color:#8b949e;}"
        "pre{margin:0;padding:12px;font-size:11.5px;line-height:1.45;white-space:pre-wrap;word-break:break-all;color:#c9d1d9;}"
        "</style></head><body>"
        f"<h1 id='logs-ready'>MVC Workload &amp; Istio Sidecar Logs ({html.escape(distro)})</h1>"
        f"<p class='sub'>Namespace: <code>mvc</code>{trace_badge}</p>" + "".join(blocks) + "</body></html>"
    )


def capture_logs_evidence_screenshot(
    k8s_env: dict[str, str],
    distro: str,
    *,
    trace_id: str | None = None,
    tail_lines: int = 40,
) -> Path:
    """Collect time-server, time-interval-server, and Envoy sidecar logs and render them to a PNG screenshot."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    screenshot_path = OUTPUT_DIR / f"evidence-logs-{distro}.png"

    sections = collect_mvc_logs(k8s_env, tail_lines=tail_lines)
    non_empty = [title for title, body in sections if body and not body.startswith("[kubectl rc=")]
    assert len(non_empty) >= 3, f"Expected live logs from mvc containers and sidecars; got sections={sections}"

    html_doc = render_logs_html(sections, distro=distro, trace_id=trace_id)
    chromium_bin = _find_chromium()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=chromium_bin,
            headless=True,
            args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_context(viewport={"width": 1600, "height": 1100}).new_page()
            page.set_content(html_doc, wait_until="load")
            page.locator("#logs-ready").wait_for(state="visible", timeout=15000)
            page.screenshot(path=str(screenshot_path), full_page=True)
        finally:
            browser.close()

    size_bytes = screenshot_path.stat().st_size
    log.info("Saved container logs evidence screenshot: %s (%d bytes)", screenshot_path, size_bytes)
    assert size_bytes > 20_000, f"Logs evidence screenshot unexpectedly small ({size_bytes} bytes)"
    return screenshot_path
