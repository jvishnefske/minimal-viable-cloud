#!/usr/bin/env python3
"""HTTPS server for airgapped static artifacts (/airgap/* -> AIRGAP_ROOT/*).

Runs on the Proxmox VE node (stdlib only) and serves k3s, snaps and OCI image tarballs to the
nested guest VMs on the bridge. The harness copies this file to the node, so it must not import
anything outside the Python standard library.

Environment:
  AIRGAP_ROOT      directory to serve (default /srv/airgap)
  AIRGAP_PORT      TCP port (default 8090)
  AIRGAP_BIND      address to listen on (default: all interfaces)
  AIRGAP_TLS_CERT  PEM server certificate chain (required)
  AIRGAP_TLS_KEY   PEM private key (required)
"""

from __future__ import annotations

import http.server
import os
import shutil
import socket
import socketserver
import ssl
import sys
import urllib.parse

URL_PREFIX = "/airgap/"
DEFAULT_ROOT = "/srv/airgap"
CHUNK = 1024 * 1024


def resolve_artifact(root: str, request_path: str) -> str | None:
    """Map a request path to a regular file inside root, or None.

    Only paths under /airgap/ are served. The result is the real path of the file and always lies
    inside the real path of root, so `..`, encoded separators and symlinks cannot escape it.
    """
    parsed = urllib.parse.urlsplit(request_path)
    if not parsed.path.startswith(URL_PREFIX):
        return None
    rel = urllib.parse.unquote(parsed.path[len(URL_PREFIX) :])
    if not rel or "\x00" in rel:
        return None
    real_root = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(real_root, rel.lstrip("/")))
    if os.path.commonpath([real_root, candidate]) != real_root or candidate == real_root:
        return None
    if not os.path.isfile(candidate):
        return None
    return candidate


class AirgapHandler(http.server.BaseHTTPRequestHandler):
    root = DEFAULT_ROOT

    def do_GET(self) -> None:
        full_path = resolve_artifact(self.root, self.path)
        if full_path is None:
            self.send_error(404, "Airgap artifact not found")
            return
        size = os.path.getsize(full_path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with open(full_path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, length=CHUNK)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the journal quiet: one line per request would flood it during image imports."""


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def server_tls_context(cert_file: str, key_file: str) -> ssl.SSLContext:
    """TLS 1.2+ server context for the given certificate chain and key."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
    return ctx


def make_server(root: str, bind: str, port: int, ctx: ssl.SSLContext) -> ThreadedTCPServer:
    handler = type("BoundAirgapHandler", (AirgapHandler,), {"root": root})
    srv = ThreadedTCPServer((bind, port), handler)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


def _sd_notify(state: str) -> bool:
    """Notify systemd (Type=notify) via NOTIFY_SOCKET using stdlib only."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    sock_addr = "\0" + addr[1:] if addr.startswith("@") else addr
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(state.encode("utf-8"), sock_addr)
    return True


def main() -> int:
    cert = os.environ.get("AIRGAP_TLS_CERT")
    key = os.environ.get("AIRGAP_TLS_KEY")
    if not cert or not key:
        print("AIRGAP_TLS_CERT and AIRGAP_TLS_KEY must be set", file=sys.stderr)
        return 2
    root = os.environ.get("AIRGAP_ROOT", DEFAULT_ROOT)
    bind = os.environ.get("AIRGAP_BIND", "")
    port = int(os.environ.get("AIRGAP_PORT", "8090"))
    with make_server(root, bind, port, server_tls_context(cert, key)) as srv:
        _sd_notify("READY=1")
        srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
