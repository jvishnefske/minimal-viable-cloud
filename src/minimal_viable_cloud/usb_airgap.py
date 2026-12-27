"""Pure-stdlib airgap bundle verifier, stager, and read-only OCI v2 registry server.

Runs both in unit tests and inside the minimal NixOS USB image using `python3Minimal`
(no third-party imports).

Every filesystem location that originates from the command line is resolved with
`os.path.realpath` and must lie inside one of `ALLOWED_BASES` (checked with
`os.path.commonpath`) before it is used. Names derived from bundle contents or HTTP requests
are matched against strict patterns and re-confined to their parent directory.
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

# Directory trees command-line paths may point into on the USB image. Tests extend this tuple.
ALLOWED_BASES: tuple[str, ...] = (
    "/mnt",
    "/media",
    "/run",
    "/persist",
    "/etc/rancher",
    "/var/lib/rancher",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_MANIFEST_PATH_RE = re.compile(r"^/v2/([a-z0-9][a-z0-9._/-]*)/manifests/([^/]+)$")
_BLOB_PATH_RE = re.compile(r"^/v2/([a-z0-9][a-z0-9._/-]*)/blobs/(sha256:[0-9a-f]{64})$")
_TAGS_PATH_RE = re.compile(r"^/v2/([a-z0-9][a-z0-9._/-]*)/tags/list$")
_SAFE_NAME_RE = re.compile(r"^\w[\w.+@= -]{0,254}$", re.ASCII)
_TAG_RE = re.compile(r"^\w[\w.-]{0,127}$", re.ASCII)
_TAR_GZ = ".tar.gz"
_OCI_TAR_SUFFIXES = (".tar", _TAR_GZ, ".tgz")
_IMAGE_TAR_SUFFIXES = (".tar", ".tar.zst", _TAR_GZ, ".tgz")
_INDEX_JSON = "index.json"
_OCI_LAYOUT = "oci-layout"
_DEFAULT_MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
_MANIFEST_MEDIA_TYPES = frozenset(
    {
        _DEFAULT_MANIFEST_MEDIA_TYPE,
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)
_JSON_CONTENT_TYPE = "application/json"
_API_VERSION_HEADER = "Docker-Distribution-Api-Version"
_API_VERSION = "registry/2.0"
_ORDERED_MANIFEST_NAMES = {
    "flux-install.yaml": "10-flux-install.yaml",
    "istio-install.yaml": "20-istio-install.yaml",
}


class AirgapVerificationError(ValueError):
    """Raised when an airgap bundle manifest is malformed, missing files, or fails SHA-256 checks."""


def sha256_file(path: Path) -> str:
    """Compute the lowercase SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def confine_path(requested: str | os.PathLike[str]) -> Path:
    """Resolve `requested` with `os.path.realpath`; it must lie strictly inside one of `ALLOWED_BASES`."""
    real = os.path.realpath(requested)
    for base in ALLOWED_BASES:
        real_base = os.path.realpath(base)
        if os.path.commonpath([real_base, real]) == real_base and real != real_base:
            return Path(real)
    raise AirgapVerificationError(
        f"Path {str(requested)!r} is outside the permitted locations: {', '.join(ALLOWED_BASES)}"
    )


def _join_within(root: str, *parts: str) -> str:
    """Join strictly validated name components onto `root`, requiring the real path to stay inside it."""
    real_root = os.path.realpath(root)
    for part in parts:
        if not _SAFE_NAME_RE.match(part) or part in {".", ".."}:
            raise AirgapVerificationError(f"Unsafe file name: {part!r}")
    candidate = os.path.realpath(os.path.join(real_root, *parts))
    if os.path.commonpath([real_root, candidate]) != real_root:
        raise AirgapVerificationError(f"Path escapes {real_root}: {'/'.join(parts)!r}")
    return candidate


def _list_names(directory: str) -> list[str]:
    """Sorted entry names of `directory` that are safe to join (others are ignored)."""
    if not os.path.isdir(directory):
        return []
    return sorted(name for name in os.listdir(directory) if _SAFE_NAME_RE.match(name))


def _write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o640)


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


def _safe_extract_tar(tar_path: Path | str, dest_dir: Path | str) -> None:
    dest_real = str(confine_path(dest_dir))
    os.makedirs(dest_real, exist_ok=True)
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk():
                raise AirgapVerificationError(
                    f"Refusing symlink/hardlink in OCI archive {os.path.basename(tar_path)}: {member.name}"
                )
            if member.name.startswith("/") or ".." in Path(member.name).parts:
                raise AirgapVerificationError(f"Unsafe tar member in {os.path.basename(tar_path)}: {member.name}")
            target = os.path.realpath(os.path.join(dest_real, member.name))
            if os.path.commonpath([dest_real, target]) != dest_real:
                raise AirgapVerificationError(f"Tar member escapes destination: {member.name}")
        tf.extractall(dest_real, members=members)


def _strip_oci_tar_suffix(filename: str) -> str:
    for suffix in (_TAR_GZ, ".tgz", ".tar"):
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return filename


def _relative_posix(path: str, root: str) -> str:
    return os.path.relpath(path, root).replace(os.sep, "/")


def _is_oci_layout_dir(entry: str) -> bool:
    return (
        os.path.isdir(entry)
        and os.path.isfile(os.path.join(entry, _OCI_LAYOUT))
        and os.path.isfile(os.path.join(entry, _INDEX_JSON))
    )


def _stage_layout_dir(entry: str, name: str, bundle_root: str, oci_root: str, verified_paths: set[str]) -> None:
    unverified = sorted(
        rel
        for dirpath, _dirs, files in os.walk(entry)
        for rel in (_relative_posix(os.path.join(dirpath, f), bundle_root) for f in files)
        if rel not in verified_paths
    )
    if unverified:
        raise AirgapVerificationError(f"Unverified file(s) in airgap OCI layout {name}: {', '.join(unverified[:5])}")
    target = _join_within(oci_root, name)
    if os.path.exists(target):
        shutil.rmtree(target)
    shutil.copytree(entry, target)


def _stage_layout_tar(entry: str, name: str, bundle_root: str, oci_root: str, verified_paths: set[str]) -> str | None:
    rel = _relative_posix(entry, bundle_root)
    if rel not in verified_paths:
        raise AirgapVerificationError(f"Unverified OCI archive in airgap bundle: {rel}")
    repo_name = _strip_oci_tar_suffix(name)
    target = _join_within(oci_root, repo_name)
    if os.path.exists(target):
        shutil.rmtree(target)
    _safe_extract_tar(entry, target)
    if os.path.isfile(os.path.join(target, _OCI_LAYOUT)) and os.path.isfile(os.path.join(target, _INDEX_JSON)):
        return repo_name
    return None


def _stage_oci_layouts(bundle_root: str, oci_root: str, verified_paths: set[str]) -> list[str]:
    src_oci = _join_within(bundle_root, "oci")
    repos: list[str] = []
    if not os.path.isdir(src_oci):
        return repos
    os.makedirs(oci_root, exist_ok=True)

    for name in _list_names(src_oci):
        entry = _join_within(src_oci, name)
        if _is_oci_layout_dir(entry):
            _stage_layout_dir(entry, name, bundle_root, oci_root, verified_paths)
            repos.append(name)
        elif os.path.isfile(entry) and name.endswith(_OCI_TAR_SUFFIXES):
            repo = _stage_layout_tar(entry, name, bundle_root, oci_root, verified_paths)
            if repo is not None:
                repos.append(repo)
    return sorted(set(repos))


def _verified_files(bundle_root: str, sub: str, verified_paths: set[str], suffixes: tuple[str, ...]) -> list[str]:
    """Names of verified regular files directly inside `bundle_root/sub` ending with one of `suffixes`."""
    sub_dir = _join_within(bundle_root, sub)
    return [
        name
        for name in _list_names(sub_dir)
        if f"{sub}/{name}" in verified_paths and name.endswith(suffixes) and os.path.isfile(_join_within(sub_dir, name))
    ]


def _copy_verified(bundle_root: str, sub: str, name: str, dest_root: str, dest_name: str) -> None:
    src = _join_within(_join_within(bundle_root, sub), name)
    shutil.copy2(src, _join_within(dest_root, dest_name))


def _install_k3s_binary(bundle_root: str, bin_dest: str, verified_paths: set[str]) -> bool:
    if "k3s/k3s" not in verified_paths:
        return False
    src = _join_within(_join_within(bundle_root, "k3s"), "k3s")
    if not os.path.isfile(src):
        return False
    bin_root = str(confine_path(bin_dest))
    os.makedirs(bin_root, exist_ok=True)
    dest_bin = _join_within(bin_root, "k3s")
    shutil.copy2(src, dest_bin)
    os.chmod(dest_bin, 0o750)
    return True


def _stage_images(bundle_root: str, images_dest: str, verified_paths: set[str]) -> list[str]:
    images_root = str(confine_path(images_dest))
    os.makedirs(images_root, exist_ok=True)
    staged: list[str] = []
    for sub in ("k3s", "oci-images"):
        for name in _verified_files(bundle_root, sub, verified_paths, _IMAGE_TAR_SUFFIXES):
            _copy_verified(bundle_root, sub, name, images_root, name)
            staged.append(name)
    return staged


def _stage_manifests(bundle_root: str, manifests_dest: str, verified_paths: set[str]) -> list[str]:
    manifests_src = _join_within(bundle_root, "manifests")
    if not os.path.isdir(manifests_src):
        return []
    manifests_root = str(confine_path(manifests_dest))
    os.makedirs(manifests_root, exist_ok=True)
    staged: list[str] = []
    for name in _verified_files(bundle_root, "manifests", verified_paths, (".yaml",)):
        dest_name = _ORDERED_MANIFEST_NAMES.get(name, f"25-{name}")
        _copy_verified(bundle_root, "manifests", name, manifests_root, dest_name)
        staged.append(dest_name)
    return staged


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
    bundle_root = str(confine_path(bundle_dir))
    manifest = verify_bundle_manifest(Path(bundle_root))
    verified_paths = set(manifest["sha256"].keys())

    k3s_binary_installed = _install_k3s_binary(bundle_root, str(bin_dest), verified_paths)
    images_staged = _stage_images(bundle_root, str(images_dest), verified_paths)
    manifests_staged = _stage_manifests(bundle_root, str(manifests_dest), verified_paths) if is_server else []
    oci_repos = _stage_oci_layouts(bundle_root, str(confine_path(oci_dest)), verified_paths)

    return {
        "bundle_dir": bundle_root,
        "verified_files": len(verified_paths),
        "k3s_binary_installed": k3s_binary_installed,
        "images_staged": images_staged,
        "manifests_staged": manifests_staged,
        "oci_repos": oci_repos,
    }


def _entry_tag(entry: dict[str, Any]) -> str:
    annotations = entry.get("annotations") or {}
    ref_name = str(annotations.get("org.opencontainers.image.ref.name", ""))
    return ref_name.rsplit(":", 1)[-1]


class OciLayoutStore:
    """Read-only index over one or more OCI Image Layout directories under `root`."""

    def __init__(self, root: Path | str) -> None:
        self.root = str(confine_path(root))
        self._repos: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        self._repos = {}
        if not os.path.isdir(self.root):
            return
        for dirpath, _dirs, files in os.walk(self.root):
            if _OCI_LAYOUT in files and _INDEX_JSON in files:
                rel = _relative_posix(dirpath, self.root)
                if rel != ".":
                    self._repos[rel] = dirpath

    def repositories(self) -> list[str]:
        return sorted(self._repos)

    def canonical_name(self, repo: str) -> str | None:
        """Return the stored repository name equal to `repo` (never the caller-supplied string)."""
        return next((known for known in self._repos if known == repo), None)

    def _index_entries(self, repo: str) -> list[dict[str, Any]]:
        repo_dir = self._repos.get(repo)
        if repo_dir is None:
            return []
        with open(_join_within(repo_dir, _INDEX_JSON), encoding="utf-8") as fh:
            data = json.load(fh)
        manifests = data.get("manifests", [])
        return [m for m in manifests if isinstance(m, dict)] if isinstance(manifests, list) else []

    def tags(self, repo: str) -> list[str] | None:
        if repo not in self._repos:
            return None
        entries = self._index_entries(repo)
        found = [tag for tag in (_entry_tag(e) for e in entries) if _TAG_RE.match(tag)]
        if not found and len(entries) == 1:
            found.append("latest")
        return sorted(set(found))

    def _match_entry(self, entries: list[dict[str, Any]], reference: str) -> dict[str, Any] | None:
        if _DIGEST_RE.match(reference):
            return next((e for e in entries if e.get("digest") == reference), None)
        for entry in entries:
            ref_name = str((entry.get("annotations") or {}).get("org.opencontainers.image.ref.name", ""))
            if reference in {ref_name, _entry_tag(entry)}:
                return entry
        return entries[0] if reference == "latest" and len(entries) == 1 else None

    def get_manifest(self, repo: str, reference: str) -> tuple[str, str, bytes] | None:
        """Return `(media_type, digest, payload)` for a repo tag or digest, or `None`.

        The payload must be a JSON object whose SHA-256 equals the digest it is stored under.
        """
        if repo not in self._repos:
            return None
        matched = self._match_entry(self._index_entries(repo), reference)
        if matched is None:
            if not _DIGEST_RE.match(reference):
                return None
            digest, media_type = reference, _DEFAULT_MANIFEST_MEDIA_TYPE
        else:
            digest = str(matched.get("digest", ""))
            media_type = str(matched.get("mediaType") or _DEFAULT_MANIFEST_MEDIA_TYPE)
            if media_type not in _MANIFEST_MEDIA_TYPES:
                media_type = _DEFAULT_MANIFEST_MEDIA_TYPE
        blob = self.get_blob_path(repo, digest)
        if blob is None:
            return None
        with open(blob, "rb") as fh:
            payload = fh.read()
        if "sha256:" + hashlib.sha256(payload).hexdigest() != digest:
            return None
        try:
            if not isinstance(json.loads(payload), dict):
                return None
        except ValueError:
            return None
        return media_type, digest, payload

    def get_blob_path(self, repo: str, digest: str) -> str | None:
        repo_dir = self._repos.get(repo)
        match = _DIGEST_RE.match(digest)
        if repo_dir is None or not match:
            return None
        try:
            blob = _join_within(repo_dir, "blobs", "sha256", match.group(1))
        except AirgapVerificationError:
            return None
        return blob if os.path.isfile(blob) else None


def make_oci_registry_server(oci_root: Path | str, host: str = "127.0.0.1", port: int = 5000) -> ThreadingHTTPServer:
    """Create a read-only OCI Distribution v2 HTTP server backed by OCI layouts under `oci_root`."""
    store = OciLayoutStore(oci_root)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            sys.stderr.write(f"[mvc-oci-registry] {self.address_string()} - {format % args}\n")

        def _send_head(
            self, status: HTTPStatus, content_type: str, length: int, extra: dict[str, str] | None = None
        ) -> None:
            self.send_response(status)
            self.send_header(_API_VERSION_HEADER, _API_VERSION)
            self.send_header("Content-Type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(length))
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any], *, head_only: bool = False) -> None:
            """Serialise a payload made only of server-side constants and validated registry data."""
            body = json.dumps(payload).encode("utf-8")
            self._send_head(status, _JSON_CONTENT_TYPE, len(body))
            if not head_only:
                self.wfile.write(body)

        def _send_not_found(self, code: str, message: str, *, head_only: bool) -> None:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"errors": [{"code": code, "message": message}]},
                head_only=head_only,
            )

        def _handle_tags(self, repo: str, *, head_only: bool) -> None:
            name = store.canonical_name(repo)
            tags = store.tags(name) if name is not None else None
            if name is None or tags is None:
                self._send_not_found("NAME_UNKNOWN", "repository not found", head_only=head_only)
                return
            self._send_json(HTTPStatus.OK, {"name": name, "tags": tags}, head_only=head_only)

        def _handle_manifest(self, repo: str, reference: str, *, head_only: bool) -> None:
            found = store.get_manifest(repo, reference)
            if found is None:
                self._send_not_found("MANIFEST_UNKNOWN", "manifest not found", head_only=head_only)
                return
            media_type, digest, body = found
            self._send_head(HTTPStatus.OK, media_type, len(body), {"Docker-Content-Digest": digest})
            if not head_only:
                self.wfile.write(body)

        def _handle_blob(self, repo: str, digest: str, *, head_only: bool) -> None:
            blob = store.get_blob_path(repo, digest)
            if blob is None:
                self._send_not_found("BLOB_UNKNOWN", "blob not found", head_only=head_only)
                return
            self._send_head(
                HTTPStatus.OK,
                "application/octet-stream",
                os.path.getsize(blob),
                {"Docker-Content-Digest": digest},
            )
            if not head_only:
                with open(blob, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile)

        def _handle(self, *, head_only: bool) -> None:
            path = unquote(self.path.split("?", 1)[0])
            if path in {"/v2", "/v2/"}:
                self._send_json(HTTPStatus.OK, {}, head_only=head_only)
            elif path == "/v2/_catalog":
                self._send_json(HTTPStatus.OK, {"repositories": store.repositories()}, head_only=head_only)
            elif m := _TAGS_PATH_RE.match(path):
                self._handle_tags(m.group(1), head_only=head_only)
            elif m := _MANIFEST_PATH_RE.match(path):
                self._handle_manifest(m.group(1), m.group(2), head_only=head_only)
            elif m := _BLOB_PATH_RE.match(path):
                self._handle_blob(m.group(1), m.group(2), head_only=head_only)
            else:
                self._send_not_found("UNSUPPORTED", "unsupported path", head_only=head_only)

        def do_GET(self) -> None:
            self._handle(head_only=False)

        def do_HEAD(self) -> None:
            self._handle(head_only=True)

    return ThreadingHTTPServer((host, port), _Handler)


def _print_verification_failure(bundle_dir: Path, exc: Exception) -> None:
    print("", file=sys.stderr)
    print("============================================================", file=sys.stderr)
    print("MVC AIRGAP VERIFICATION FAILED — refusing tampered/incomplete bundle", file=sys.stderr)
    print(f"Bundle: {bundle_dir}", file=sys.stderr)
    print(f"Reason: {exc}", file=sys.stderr)
    print("Re-copy the airgap bundle with prepare_airgap_bundle.py --usb and reboot.", file=sys.stderr)
    print("============================================================", file=sys.stderr)


def _run_serve(args: argparse.Namespace) -> int:
    try:
        server = make_oci_registry_server(args.oci_dir, host=args.host, port=args.port)
    except AirgapVerificationError as exc:
        print(f"[mvc-oci-registry] {exc}", file=sys.stderr)
        return 1
    print(f"[mvc-oci-registry] Serving OCI layouts from {args.oci_dir} on {args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _find_bundle(args: argparse.Namespace) -> Path | None:
    if args.bundle_dir is not None:
        return args.bundle_dir
    return discover_airgap_bundle([confine_path(root) for root in args.search])


def _run_stage(args: argparse.Namespace) -> int:
    bundle_dir: Path | None = None
    try:
        status_out = str(confine_path(args.status_out))
        bundle_dir = _find_bundle(args)
        if bundle_dir is None:
            print("[mvc-airgap] No airgap bundle detected; running in online mode.")
            _write_text(status_out, json.dumps({"detected": False}, indent=2) + "\n")
            return 0
        summary = stage_airgap_bundle(
            bundle_dir,
            images_dest=args.images_dest,
            manifests_dest=args.manifests_dest,
            bin_dest=args.bin_dest,
            oci_dest=args.oci_dest,
            is_server=(args.role == "server"),
        )
    except AirgapVerificationError as exc:
        _print_verification_failure(bundle_dir or Path("(none)"), exc)
        return 1

    _write_text(status_out, json.dumps({"detected": True, **summary}, indent=2) + "\n")
    print(
        f"[mvc-airgap] Verified {summary['verified_files']} file(s) from {bundle_dir}: "
        f"k3s_bin={summary['k3s_binary_installed']} images={len(summary['images_staged'])} "
        f"manifests={len(summary['manifests_staged'])} oci_repos={summary['oci_repos']}"
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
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
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for airgap verification, staging, and local OCI registry serving."""
    args = _build_parser().parse_args(argv)
    if args.command == "serve":
        return _run_serve(args)
    return _run_stage(args)


if __name__ == "__main__":
    raise SystemExit(main())
