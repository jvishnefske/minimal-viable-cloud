"""Pure-stdlib airgap bundle verifier, stager, and read-only OCI v2 registry server.

Runs both in unit tests and inside the minimal NixOS USB image using `python3Minimal`
(no third-party imports).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
from collections.abc import Sequence
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_MANIFEST_PATH_RE = re.compile(r"^/v2/([a-z0-9][a-z0-9._/-]*)/manifests/([^/]+)$")
_BLOB_PATH_RE = re.compile(r"^/v2/([a-z0-9][a-z0-9._/-]*)/blobs/(sha256:[0-9a-f]{64})$")
_TAGS_PATH_RE = re.compile(r"^/v2/([a-z0-9][a-z0-9._/-]*)/tags/list$")
_OCI_TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz")
_IMAGE_TAR_SUFFIXES = (".tar", ".tar.zst", ".tar.gz", ".tgz")
_DEFAULT_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"


class AirgapVerificationError(ValueError):
    """Raised when an airgap bundle manifest is malformed, missing files, or fails SHA-256 checks."""


def sha256_file(path: Path) -> str:
    """Compute the lowercase SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def discover_airgap_bundle(search_roots: Sequence[Path]) -> Path | None:
    """Return the first candidate directory containing `bundle-manifest.json`, or `None`."""
    for root in search_roots:
        for candidate in (root / "airgap", root):
            if (candidate / "bundle-manifest.json").is_file():
                return candidate
    return None


def _safe_bundle_member(bundle_root: Path, rel_path: str) -> Path:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise AirgapVerificationError(f"Unsafe manifest path: {rel_path!r}")
    rel = Path(rel_path)
    if ".." in rel.parts:
        raise AirgapVerificationError(f"Manifest path escapes bundle directory: {rel_path!r}")
    candidate = bundle_root / rel
    resolved_root = bundle_root.resolve()
    resolved_target = candidate.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise AirgapVerificationError(f"Manifest path escapes bundle directory via symlink: {rel_path!r}") from exc
    return candidate


def verify_bundle_manifest(bundle_dir: Path) -> dict[str, Any]:
    """Verify every file listed in `bundle-manifest.json`'s `sha256` table.

    Fails closed on malformed JSON, unsafe paths, missing files, or any SHA-256 mismatch.
    """
    manifest_path = bundle_dir / "bundle-manifest.json"
    if not manifest_path.is_file():
        raise AirgapVerificationError(f"Airgap manifest not found: {manifest_path}")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AirgapVerificationError(f"Invalid JSON in {manifest_path}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise AirgapVerificationError(f"Manifest root must be a JSON object: {manifest_path}")

    checksums = manifest.get("sha256")
    if not isinstance(checksums, dict) or not checksums:
        raise AirgapVerificationError(f"Manifest {manifest_path} must contain a non-empty 'sha256' object")

    for rel_path, expected_raw in sorted(checksums.items()):
        if not isinstance(rel_path, str) or not isinstance(expected_raw, str):
            raise AirgapVerificationError(f"Invalid sha256 entry in {manifest_path}: {rel_path!r}")
        if not _SHA256_HEX_RE.match(expected_raw):
            raise AirgapVerificationError(f"Invalid SHA-256 hex digest for {rel_path}: {expected_raw!r}")
        target = _safe_bundle_member(bundle_dir, rel_path)
        if not target.is_file():
            raise AirgapVerificationError(f"Missing file listed in bundle-manifest.json: {rel_path}")
        actual = sha256_file(target)
        expected = expected_raw.lower()
        if actual != expected:
            raise AirgapVerificationError(
                f"SHA-256 mismatch for {rel_path}: expected {expected}, got {actual} (refusing tampered bundle)"
            )
    return manifest


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk():
                raise AirgapVerificationError(
                    f"Refusing symlink/hardlink in OCI archive {tar_path.name}: {member.name}"
                )
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise AirgapVerificationError(f"Unsafe tar member in {tar_path.name}: {member.name}")
            target = (dest_dir / member.name).resolve()
            try:
                target.relative_to(resolved_dest)
            except ValueError as exc:
                raise AirgapVerificationError(f"Tar member escapes destination: {member.name}") from exc
        tf.extractall(dest_dir, members=members)


def _strip_oci_tar_suffix(filename: str) -> str:
    for suffix in (".tar.gz", ".tgz", ".tar"):
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return filename


def _stage_oci_layouts(src_oci_dir: Path, oci_dest: Path, verified_paths: set[str], bundle_dir: Path) -> list[str]:
    repos: list[str] = []
    if not src_oci_dir.is_dir():
        return repos
    oci_dest.mkdir(parents=True, exist_ok=True)

    for entry in sorted(src_oci_dir.iterdir()):
        if entry.is_dir() and (entry / "oci-layout").is_file() and (entry / "index.json").is_file():
            files = [p for p in entry.rglob("*") if p.is_file()]
            unverified = [
                p.relative_to(bundle_dir).as_posix()
                for p in files
                if p.relative_to(bundle_dir).as_posix() not in verified_paths
            ]
            if unverified:
                raise AirgapVerificationError(
                    f"Unverified file(s) in airgap OCI layout {entry.name}: {', '.join(sorted(unverified)[:5])}"
                )
            target = oci_dest / entry.name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(entry, target)
            repos.append(entry.name)
        elif entry.is_file() and entry.name.endswith(_OCI_TAR_SUFFIXES):
            rel = entry.relative_to(bundle_dir).as_posix()
            if rel not in verified_paths:
                raise AirgapVerificationError(f"Unverified OCI archive in airgap bundle: {rel}")
            repo_name = _strip_oci_tar_suffix(entry.name)
            target = oci_dest / repo_name
            if target.exists():
                shutil.rmtree(target)
            _safe_extract_tar(entry, target)
            if (target / "oci-layout").is_file() and (target / "index.json").is_file():
                repos.append(repo_name)
    return sorted(set(repos))


def stage_airgap_bundle(
    bundle_dir: Path,
    *,
    images_dest: Path,
    manifests_dest: Path,
    bin_dest: Path,
    oci_dest: Path,
    is_server: bool = True,
) -> dict[str, Any]:
    """Verify an airgap bundle against `bundle-manifest.json` and stage its artifacts."""
    manifest = verify_bundle_manifest(bundle_dir)
    verified_paths = set(manifest["sha256"].keys())

    k3s_binary_installed = False
    k3s_bin = bundle_dir / "k3s" / "k3s"
    if "k3s/k3s" in verified_paths and k3s_bin.is_file():
        bin_dest.mkdir(parents=True, exist_ok=True)
        dest_bin = bin_dest / "k3s"
        shutil.copy2(k3s_bin, dest_bin)
        os.chmod(dest_bin, 0o755)
        k3s_binary_installed = True

    images_staged: list[str] = []
    images_dest.mkdir(parents=True, exist_ok=True)
    for sub in ("k3s", "oci-images"):
        sub_dir = bundle_dir / sub
        if not sub_dir.is_dir():
            continue
        for item in sorted(sub_dir.iterdir()):
            rel = f"{sub}/{item.name}"
            if rel in verified_paths and item.is_file() and item.name.endswith(_IMAGE_TAR_SUFFIXES):
                shutil.copy2(item, images_dest / item.name)
                images_staged.append(item.name)

    manifests_staged: list[str] = []
    manifests_src = bundle_dir / "manifests"
    if is_server and manifests_src.is_dir():
        manifests_dest.mkdir(parents=True, exist_ok=True)
        ordered_names = {
            "flux-install.yaml": "10-flux-install.yaml",
            "istio-install.yaml": "20-istio-install.yaml",
        }
        for item in sorted(manifests_src.iterdir()):
            rel = f"manifests/{item.name}"
            if rel in verified_paths and item.is_file() and item.name.endswith(".yaml"):
                dest_name = ordered_names.get(item.name, f"25-{item.name}")
                shutil.copy2(item, manifests_dest / dest_name)
                manifests_staged.append(dest_name)

    oci_repos = _stage_oci_layouts(bundle_dir / "oci", oci_dest, verified_paths, bundle_dir)

    return {
        "bundle_dir": str(bundle_dir),
        "verified_files": len(verified_paths),
        "k3s_binary_installed": k3s_binary_installed,
        "images_staged": images_staged,
        "manifests_staged": manifests_staged,
        "oci_repos": oci_repos,
    }


class OciLayoutStore:
    """Read-only index over one or more OCI Image Layout directories under `root`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._repos: dict[str, Path] = {}
        self.reload()

    def reload(self) -> None:
        self._repos = {}
        if not self.root.is_dir():
            return
        for layout_file in sorted(self.root.rglob("oci-layout")):
            repo_dir = layout_file.parent
            if not (repo_dir / "index.json").is_file():
                continue
            rel = repo_dir.relative_to(self.root).as_posix()
            if rel and rel != ".":
                self._repos[rel] = repo_dir

    def repositories(self) -> list[str]:
        return sorted(self._repos)

    def _index_entries(self, repo: str) -> list[dict[str, Any]]:
        repo_dir = self._repos.get(repo)
        if repo_dir is None:
            return []
        data = json.loads((repo_dir / "index.json").read_text(encoding="utf-8"))
        manifests = data.get("manifests", [])
        return manifests if isinstance(manifests, list) else []

    def tags(self, repo: str) -> list[str] | None:
        if repo not in self._repos:
            return None
        found: list[str] = []
        entries = self._index_entries(repo)
        for entry in entries:
            annotations = entry.get("annotations") or {}
            ref_name = annotations.get("org.opencontainers.image.ref.name", "")
            if ref_name:
                tag = ref_name.rsplit(":", 1)[-1] if ":" in ref_name else ref_name
                found.append(tag)
        if not found and len(entries) == 1:
            found.append("latest")
        return sorted(set(found))

    def get_manifest(self, repo: str, reference: str) -> tuple[str, str, bytes] | None:
        """Return `(media_type, digest, payload)` for a repo tag or digest, or `None`."""
        repo_dir = self._repos.get(repo)
        if repo_dir is None:
            return None
        entries = self._index_entries(repo)

        matched: dict[str, Any] | None = None
        if _DIGEST_RE.match(reference):
            for entry in entries:
                if entry.get("digest") == reference:
                    matched = entry
                    break
            if matched is None:
                blob = self.get_blob_path(repo, reference)
                if blob is not None:
                    raw = blob.read_bytes()
                    return _DEFAULT_MANIFEST_MEDIA_TYPE, reference, raw
                return None
        else:
            for entry in entries:
                annotations = entry.get("annotations") or {}
                ref_name = annotations.get("org.opencontainers.image.ref.name", "")
                short_tag = ref_name.rsplit(":", 1)[-1] if ":" in ref_name else ref_name
                if reference in {ref_name, short_tag}:
                    matched = entry
                    break
            if matched is None and reference == "latest" and len(entries) == 1:
                matched = entries[0]

        if matched is None:
            return None
        digest = str(matched.get("digest", ""))
        blob = self.get_blob_path(repo, digest)
        if blob is None:
            return None
        media_type = str(matched.get("mediaType") or _DEFAULT_MANIFEST_MEDIA_TYPE)
        return media_type, digest, blob.read_bytes()

    def get_blob_path(self, repo: str, digest: str) -> Path | None:
        repo_dir = self._repos.get(repo)
        if repo_dir is None:
            return None
        match = _DIGEST_RE.match(digest)
        if not match:
            return None
        blob = repo_dir / "blobs" / "sha256" / match.group(1)
        return blob if blob.is_file() else None


def make_oci_registry_server(oci_root: Path, host: str = "127.0.0.1", port: int = 5000) -> ThreadingHTTPServer:
    """Create a read-only OCI Distribution v2 HTTP server backed by OCI layouts under `oci_root`."""
    store = OciLayoutStore(oci_root)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            sys.stderr.write(f"[mvc-oci-registry] {self.address_string()} - {format % args}\n")

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any], *, head_only: bool = False) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head_only:
                self.wfile.write(body)

        def _send_not_found(self, code: str, message: str, *, head_only: bool) -> None:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"errors": [{"code": code, "message": message}]},
                head_only=head_only,
            )

        def _handle(self, *, head_only: bool) -> None:
            path = unquote(self.path.split("?", 1)[0])
            if path in {"/v2", "/v2/"}:
                self._send_json(HTTPStatus.OK, {}, head_only=head_only)
                return

            if path == "/v2/_catalog":
                self._send_json(HTTPStatus.OK, {"repositories": store.repositories()}, head_only=head_only)
                return

            if m := _TAGS_PATH_RE.match(path):
                tags = store.tags(m.group(1))
                if tags is None:
                    self._send_not_found("NAME_UNKNOWN", f"repository {m.group(1)} not found", head_only=head_only)
                    return
                self._send_json(HTTPStatus.OK, {"name": m.group(1), "tags": tags}, head_only=head_only)
                return

            if m := _MANIFEST_PATH_RE.match(path):
                found = store.get_manifest(m.group(1), m.group(2))
                if found is None:
                    self._send_not_found("MANIFEST_UNKNOWN", f"manifest {m.group(2)} not found", head_only=head_only)
                    return
                media_type, digest, body = found
                self.send_response(HTTPStatus.OK)
                self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
                self.send_header("Content-Type", media_type)
                self.send_header("Docker-Content-Digest", digest)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
                return

            if m := _BLOB_PATH_RE.match(path):
                blob = store.get_blob_path(m.group(1), m.group(2))
                if blob is None:
                    self._send_not_found("BLOB_UNKNOWN", f"blob {m.group(2)} not found", head_only=head_only)
                    return
                size = blob.stat().st_size
                self.send_response(HTTPStatus.OK)
                self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Docker-Content-Digest", m.group(2))
                self.send_header("Content-Length", str(size))
                self.end_headers()
                if not head_only:
                    with blob.open("rb") as fh:
                        shutil.copyfileobj(fh, self.wfile)
                return

            self._send_not_found("UNSUPPORTED", f"unsupported path {path}", head_only=head_only)

        def do_GET(self) -> None:
            self._handle(head_only=False)

        def do_HEAD(self) -> None:
            self._handle(head_only=True)

    return ThreadingHTTPServer((host, port), _Handler)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for airgap verification, staging, and local OCI registry serving."""
    parser = argparse.ArgumentParser(description="Verify/stage MVC USB airgap bundles and serve local OCI layouts.")
    sub = parser.add_subparsers(dest="command", required=True)

    stage_p = sub.add_parser("stage", help="Discover, verify, and stage an airgap bundle")
    stage_p.add_argument("--search", type=Path, action="append", default=[], help="Search roots for airgap bundle")
    stage_p.add_argument("--bundle-dir", type=Path, default=None, help="Explicit airgap bundle directory")
    stage_p.add_argument("--images-dest", type=Path, default=Path("/var/lib/rancher/k3s/agent/images"))
    stage_p.add_argument("--manifests-dest", type=Path, default=Path("/var/lib/rancher/k3s/server/manifests"))
    stage_p.add_argument("--bin-dest", type=Path, default=Path("/persist/bin"))
    stage_p.add_argument("--oci-dest", type=Path, default=Path("/run/mvc-oci-registry"))
    stage_p.add_argument("--status-out", type=Path, default=Path("/run/mvc-usb/airgap-status.json"))
    stage_p.add_argument("--role", choices=["server", "agent"], default="server")

    serve_p = sub.add_parser("serve", help="Run the read-only local OCI Distribution v2 server")
    serve_p.add_argument("--oci-dir", type=Path, default=Path("/run/mvc-oci-registry"))
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=5000)

    args = parser.parse_args(argv)
    if args.command == "serve":
        server = make_oci_registry_server(args.oci_dir, host=args.host, port=args.port)
        print(f"[mvc-oci-registry] Serving OCI layouts from {args.oci_dir} on {args.host}:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    bundle_dir = args.bundle_dir or discover_airgap_bundle(args.search)
    if bundle_dir is None:
        print("[mvc-airgap] No airgap bundle detected; running in online mode.")
        args.status_out.parent.mkdir(parents=True, exist_ok=True)
        args.status_out.write_text(json.dumps({"detected": False}, indent=2) + "\n", encoding="utf-8")
        return 0

    try:
        summary = stage_airgap_bundle(
            bundle_dir,
            images_dest=args.images_dest,
            manifests_dest=args.manifests_dest,
            bin_dest=args.bin_dest,
            oci_dest=args.oci_dest,
            is_server=(args.role == "server"),
        )
    except AirgapVerificationError as exc:
        print("", file=sys.stderr)
        print("============================================================", file=sys.stderr)
        print("MVC AIRGAP VERIFICATION FAILED — refusing tampered/incomplete bundle", file=sys.stderr)
        print(f"Bundle: {bundle_dir}", file=sys.stderr)
        print(f"Reason: {exc}", file=sys.stderr)
        print("Re-copy the airgap bundle with prepare_airgap_bundle.py --usb and reboot.", file=sys.stderr)
        print("============================================================", file=sys.stderr)
        return 1

    args.status_out.parent.mkdir(parents=True, exist_ok=True)
    args.status_out.write_text(json.dumps({"detected": True, **summary}, indent=2) + "\n", encoding="utf-8")
    print(
        f"[mvc-airgap] Verified {summary['verified_files']} file(s) from {bundle_dir}: "
        f"k3s_bin={summary['k3s_binary_installed']} images={len(summary['images_staged'])} "
        f"manifests={len(summary['manifests_staged'])} oci_repos={summary['oci_repos']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
