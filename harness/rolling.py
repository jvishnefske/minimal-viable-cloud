"""Rolling host power-off test utilities: active-health-checking LB, continuous load generator,
etcd quorum/health verification, and failure-window audit reporting (per rolling.md).
"""

from __future__ import annotations

import json
import logging
import math
import shlex
import subprocess
import textwrap
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import requests

from harness.proxmox import ProxmoxHarness

log = logging.getLogger(__name__)

# Active-health-checking L7 HTTP reverse proxy deployed on Proxmox (10.20.0.1:8088).
# Health-checks each node's Istio IngressGateway (/healthz/ready on port 30021) every 1s
# (fall=2, rise=2), marks failed hosts unhealthy within ~2s, retries across healthy backends,
# exposes /_lb/status JSON, and stamps X-LB-Backend on every response.
HA_LB_SCRIPT = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import http.client
    import http.server
    import json
    import os
    import socketserver
    import threading
    import time

    LB_PORT = int(os.environ.get("LB_PORT", "8088"))
    BACKENDS = [b.strip() for b in os.environ.get("LB_BACKENDS", "").split(",") if b.strip()]
    APP_PORT = int(os.environ.get("LB_APP_PORT", "30080"))
    HEALTH_PORT = int(os.environ.get("LB_HEALTH_PORT", "30021"))
    CHECK_INTERVAL = float(os.environ.get("LB_CHECK_INTERVAL", "1.0"))
    FALL_THRESHOLD = int(os.environ.get("LB_FALL", "2"))
    RISE_THRESHOLD = int(os.environ.get("LB_RISE", "2"))

    lock = threading.Lock()
    state = {
        ip: {
            "healthy": False,
            "consecutive_ok": 0,
            "consecutive_fail": 0,
            "last_change_ts": time.time(),
            "transitions": [],
        }
        for ip in BACKENDS
    }
    rr_index = 0


    def probe_backend(ip: str) -> bool:
        conn = None
        try:
            conn = http.client.HTTPConnection(ip, HEALTH_PORT, timeout=0.8)
            conn.request("GET", "/healthz/ready")
            resp = conn.getresponse()
            resp.read()
            return 200 <= resp.status < 300
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


    def health_loop() -> None:
        while True:
            results = {ip: probe_backend(ip) for ip in BACKENDS}
            now = time.time()
            with lock:
                for ip, ok in results.items():
                    s = state[ip]
                    if ok:
                        s["consecutive_ok"] += 1
                        s["consecutive_fail"] = 0
                        if not s["healthy"] and s["consecutive_ok"] >= RISE_THRESHOLD:
                            s["healthy"] = True
                            s["last_change_ts"] = now
                            s["transitions"].append({"ts": now, "healthy": True})
                    else:
                        s["consecutive_fail"] += 1
                        s["consecutive_ok"] = 0
                        if s["healthy"] and s["consecutive_fail"] >= FALL_THRESHOLD:
                            s["healthy"] = False
                            s["last_change_ts"] = now
                            s["transitions"].append({"ts": now, "healthy": False})
            time.sleep(CHECK_INTERVAL)


    def pick_healthy_order() -> list[str]:
        global rr_index
        with lock:
            healthy = [ip for ip in BACKENDS if state[ip]["healthy"]]
            if not healthy:
                return []
            start = rr_index % len(healthy)
            rr_index += 1
            return healthy[start:] + healthy[:start]


    class LBHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _proxy(self) -> None:
            if self.path == "/_lb/status":
                with lock:
                    payload = json.dumps(
                        {
                            "check_interval_s": CHECK_INTERVAL,
                            "fall": FALL_THRESHOLD,
                            "rise": RISE_THRESHOLD,
                            "backends": state,
                        }
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            content_len = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(content_len) if content_len > 0 else b""
            candidates = pick_healthy_order()
            if not candidates:
                msg = b"no healthy backends"
                self.send_response(503)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return

            fwd_headers = {}
            for k, v in self.headers.items():
                if k.lower() in ("host", "connection", "keep-alive", "transfer-encoding"):
                    continue
                fwd_headers[k] = v

            last_err = ""
            for ip in candidates:
                conn = None
                try:
                    conn = http.client.HTTPConnection(ip, APP_PORT, timeout=2.0)
                    conn.request(self.command, self.path, body=body, headers=fwd_headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    self.send_response(resp.status)
                    for hk, hv in resp.getheaders():
                        if hk.lower() in ("transfer-encoding", "connection", "content-length"):
                            continue
                        self.send_header(hk, hv)
                    self.send_header("X-LB-Backend", ip)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                except Exception as exc:
                    last_err = f"{ip}: {exc}"
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass

            msg = f"all backends failed: {last_err}".encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

        def do_GET(self) -> None:
            self._proxy()

        def do_POST(self) -> None:
            self._proxy()

        def log_message(self, fmt: str, *args) -> None:
            pass


    class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True


    if __name__ == "__main__":
        t = threading.Thread(target=health_loop, daemon=True)
        t.start()
        with ThreadedTCPServer(("0.0.0.0", LB_PORT), LBHandler) as srv:
            srv.serve_forever()
    """
)


@dataclass(frozen=True)
class RequestSample:
    ts: float
    phase: str
    status_code: int | None
    latency_ms: float
    backend: str | None
    error: str | None


@dataclass(frozen=True)
class RollingEvent:
    ts: float
    name: str
    detail: str


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0-100) for a non-empty list of floats."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def classify_error(sample: RequestSample) -> str:
    """Classify a failed sample into canonical rolling.md failure categories."""
    if sample.status_code is not None:
        return f"http_{sample.status_code}"
    err = (sample.error or "").lower()
    if "timed out" in err or "timeout" in err:
        return "io_timeout"
    if "connection refused" in err:
        return "connection_refused"
    if "reset" in err or "remotedisconnected" in err or "broken pipe" in err:
        return "connection_reset"
    return "other_error"


class ContinuousLoadTester:
    """Continuous multi-worker Connect RPC HTTP load generator with short request timeout."""

    def __init__(
        self,
        url: str,
        *,
        concurrency: int = 4,
        request_timeout_s: float = 3.0,
        delay_ms: int = 25,
        pause_between_requests_s: float = 0.05,
    ) -> None:
        self.url = url
        self.concurrency = concurrency
        self.request_timeout_s = request_timeout_s
        self.delay_ms = delay_ms
        self.pause_between_requests_s = pause_between_requests_s

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._phase = "baseline"
        self._samples: list[RequestSample] = []
        self._events: list[RollingEvent] = []
        self._threads: list[threading.Thread] = []

    def set_phase(self, phase: str, detail: str = "") -> None:
        now = time.time()
        with self._lock:
            self._phase = phase
            self._events.append(RollingEvent(ts=now, name=phase, detail=detail))
        log.info("Rolling test phase -> %s (%s)", phase, detail)

    def record_event(self, name: str, detail: str = "") -> None:
        now = time.time()
        with self._lock:
            self._events.append(RollingEvent(ts=now, name=name, detail=detail))

    def start(self) -> None:
        self._stop.clear()
        self.record_event("load_start", f"concurrency={self.concurrency} timeout={self.request_timeout_s}s")
        for idx in range(self.concurrency):
            t = threading.Thread(target=self._worker, name=f"load-worker-{idx}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=10)
        self._threads.clear()
        self.record_event("load_stop", f"total_samples={len(self._samples)}")

    def snapshot(self) -> tuple[list[RequestSample], list[RollingEvent]]:
        with self._lock:
            return list(self._samples), list(self._events)

    def phase_samples(self, phase: str) -> list[RequestSample]:
        with self._lock:
            return [s for s in self._samples if s.phase == phase]

    def _worker(self) -> None:
        session = requests.Session()
        payload = {"delayMs": self.delay_ms}
        headers = {"Content-Type": "application/json"}
        try:
            while not self._stop.is_set():
                with self._lock:
                    phase = self._phase
                start = time.monotonic()
                ts = time.time()
                status_code: int | None = None
                backend: str | None = None
                err_str: str | None = None
                try:
                    resp = session.post(
                        self.url,
                        json=payload,
                        headers=headers,
                        timeout=self.request_timeout_s,
                    )
                    status_code = resp.status_code
                    backend = resp.headers.get("X-LB-Backend")
                    if resp.status_code != 200:
                        err_str = resp.text[:120]
                except requests.RequestException as exc:
                    err_str = str(exc)[:160]
                elapsed_ms = (time.monotonic() - start) * 1000.0
                sample = RequestSample(
                    ts=ts,
                    phase=phase,
                    status_code=status_code,
                    latency_ms=elapsed_ms,
                    backend=backend,
                    error=err_str,
                )
                with self._lock:
                    self._samples.append(sample)
                if self.pause_between_requests_s > 0:
                    time.sleep(self.pause_between_requests_s)
        finally:
            session.close()


def summarize_samples(samples: list[RequestSample]) -> dict[str, Any]:
    """Compute status distribution, error breakdown, backend counts, and latency percentiles."""
    total = len(samples)
    ok_samples = [s for s in samples if s.status_code == 200]
    err_samples = [s for s in samples if s.status_code != 200]
    latencies = [s.latency_ms for s in ok_samples]

    status_counts = Counter(str(s.status_code) if s.status_code is not None else "error" for s in samples)
    error_types = Counter(classify_error(s) for s in err_samples)
    backends = Counter(s.backend for s in ok_samples if s.backend)

    error_burst_s = 0.0
    if err_samples:
        error_burst_s = max(s.ts for s in err_samples) - min(s.ts for s in err_samples)

    return {
        "total": total,
        "ok": len(ok_samples),
        "errors": len(err_samples),
        "error_rate": (len(err_samples) / total) if total else 0.0,
        "status_counts": dict(status_counts),
        "error_types": dict(error_types),
        "backends": dict(backends),
        "latency_ms": {
            "p50": round(percentile(latencies, 50), 2),
            "p95": round(percentile(latencies, 95), 2),
            "p99": round(percentile(latencies, 99), 2),
        },
        "error_burst_duration_s": round(error_burst_s, 3),
    }


def build_rolling_audit(
    samples: list[RequestSample],
    events: list[RollingEvent],
) -> dict[str, Any]:
    """Build a structured failure-window audit matching rolling.md Step 5."""
    by_phase: dict[str, list[RequestSample]] = {}
    for s in samples:
        by_phase.setdefault(s.phase, []).append(s)

    return {
        "overall": summarize_samples(samples),
        "phases": {phase: summarize_samples(ps) for phase, ps in by_phase.items()},
        "events": [asdict(e) for e in events],
    }


def format_audit_markdown(audit: dict[str, Any]) -> str:
    """Format the rolling failure audit into a concise Markdown report."""
    lines = [
        "# Rolling Host Power-Off Audit Report",
        "",
        "## Phase Summary",
        "| Phase | Total | 200 OK | Errors | Error Rate | p50 (ms) | p95 (ms) | p99 (ms) | Error Burst (s) | Backends Serving |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for phase, stats in audit["phases"].items():
        lat = stats["latency_ms"]
        backends_str = ", ".join(f"{k}:{v}" for k, v in sorted(stats["backends"].items())) or "-"
        lines.append(
            f"| {phase} | {stats['total']} | {stats['ok']} | {stats['errors']} | "
            f"{stats['error_rate'] * 100:.2f}% | {lat['p50']} | {lat['p95']} | {lat['p99']} | "
            f"{stats['error_burst_duration_s']} | {backends_str} |"
        )
    overall = audit["overall"]
    lines.extend(
        [
            "",
            "## Overall",
            f"- Total requests: **{overall['total']}** (200 OK: **{overall['ok']}**, Errors: **{overall['errors']}**, Rate: **{overall['error_rate'] * 100:.2f}%**)",
            f"- Status distribution: `{json.dumps(overall['status_counts'], sort_keys=True)}`",
            f"- Error breakdown: `{json.dumps(overall['error_types'], sort_keys=True)}`",
            "",
            "## Event Timeline",
        ]
    )
    t0 = audit["events"][0]["ts"] if audit["events"] else 0.0
    for ev in audit["events"]:
        rel = ev["ts"] - t0
        lines.append(f"- `+{rel:6.1f}s` **{ev['name']}** — {ev['detail']}")
    return "\n".join(lines) + "\n"


def save_rolling_audit(audit: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "rolling-failure-audit.json"
    md_path = out_dir / "rolling-failure-audit.md"
    json_path.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(format_audit_markdown(audit), encoding="utf-8")
    return json_path, md_path


def query_etcd_member_health(
    pve: ProxmoxHarness, probe_node_ip: str, member_ips: list[str], ssh_user: str = "core"
) -> dict[str, Any]:
    """Query k3s embedded etcd `/health` and `/metrics` on each member via the plain-HTTP metrics listener 127.0.0.1:2382.

    Uses only `curl` on the guest (Fedora CoreOS does not ship python3) and parses JSON on the test host.
    """
    # k3s serves only gRPC on :2379 (plain HTTP gets 415). etcd's HTTP /health and /metrics are on the
    # metrics listener 127.0.0.1:2382 (plain http), which needs no client certs.
    # 2382 is plain http on stock etcd but k3s may serve TLS there: try http, then https with the etcd client pair.
    d = "/var/lib/rancher/k3s/server/tls/etcd"
    tls = f"--cacert {d}/server-ca.crt --cert {d}/client.crt --key {d}/client.key"
    curl = "curl -sS --max-time 3"
    probe = (
        f"for u in http https; do o=$({curl} -k $([ $u = https ] && echo '{tls}') $u://127.0.0.1:2382/health 2>/dev/null) "
        f'&& [ -n "$o" ] && {{ echo "$o"; {curl} -k $([ $u = https ] && echo \'{tls}\') $u://127.0.0.1:2382/metrics; exit 0; }}; done; '
        f'o=$(k3s kubectl get --raw /readyz/etcd 2>/dev/null) && [ "$o" = ok ] && echo \'{{"health":"true"}}\''
    )
    health: dict[str, bool] = {}
    leaders: dict[str, bool] = {}
    changes: dict[str, int] = {}
    errors: dict[str, str] = {}
    for ip in member_ips:
        ok = False
        try:
            r = pve.guest_ssh(
                ip,
                ssh_user,
                f"sudo bash -c {shlex.quote(probe)}",
                check=False,
                timeout=15,
            )
            head, _, metrics = r.stdout.partition("\n")
            if r.returncode == 0 and head.strip():
                ok = str(json.loads(head.strip()).get("health", "")).lower() == "true"
                for line in metrics.splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[0] == "etcd_server_is_leader":
                        leaders[ip] = parts[1] == "1"
                    elif len(parts) == 2 and parts[0] == "etcd_server_leader_changes_seen_total":
                        changes[ip] = int(float(parts[1]))
            else:
                errors[ip] = f"rc={r.returncode} out={r.stdout.strip()[:120]!r} err={r.stderr.strip()[:200]!r}"
        except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
            errors[ip] = f"{type(exc).__name__}: {exc}"[:200]
        health[ip] = ok
    if errors:
        log.warning("etcd health probe errors: %s", errors)

    leader = next((ip for ip, is_leader in leaders.items() if is_leader), None)
    return {
        "health": health,
        "healthy_count": sum(1 for v in health.values() if v),
        "leader": leader,
        # leader-change counter stands in for the raft term: it only moves when an election happens.
        "raft_term": max(changes.values()) if changes else None,
    }


def wait_for_etcd_quorum_and_stability(
    pve: ProxmoxHarness,
    probe_node_ip: str,
    member_ips: list[str],
    *,
    ssh_user: str = "core",
    timeout_s: int = 300,
) -> dict[str, Any]:
    """Wait until all etcd members report healthy AND leader/raftTerm stay stable across consecutive probes."""
    deadline = time.monotonic() + timeout_s
    last_info: dict[str, Any] = {}
    stable_leader: str | None = None
    stable_term: str | None = None
    stable_checks = 0

    while time.monotonic() < deadline:
        try:
            info = query_etcd_member_health(pve, probe_node_ip, member_ips, ssh_user=ssh_user)
            last_info = info
            if info.get("healthy_count") == len(member_ips) and info.get("leader"):
                if info["leader"] == stable_leader and info.get("raft_term") == stable_term:
                    stable_checks += 1
                    if stable_checks >= 2:
                        log.info(
                            "etcd cluster healthy (%d/%d) with stable leader=%s term=%s",
                            info["healthy_count"],
                            len(member_ips),
                            info["leader"],
                            info.get("raft_term"),
                        )
                        return info
                else:
                    stable_leader = info["leader"]
                    stable_term = info.get("raft_term")
                    stable_checks = 1
            else:
                stable_checks = 0
        except Exception as exc:
            log.debug("Waiting for etcd health: %s", exc)
            stable_checks = 0
        time.sleep(3)

    raise TimeoutError(f"Timed out waiting for {len(member_ips)}/3 healthy stable etcd cluster; last={last_info}")
