"""Pinned upstream Kubernetes manifests, fetched at build/deploy time instead of committed copies.

``ci/manifests.lock`` names each manifest by its GitHub release (repository, tag, asset), the sha256
of the release asset, and the kustomize directory that lists it. :func:`fetch_manifest` downloads
the asset over HTTPS (or copies it from an airgap bundle directory), refuses it unless the sha256
matches, and only then moves it into place, so ``kubectl kustomize`` renders exactly the upstream
bytes. The fetched files are gitignored.

    python -m harness.upstream_manifests fetch             # online, from GitHub
    python -m harness.upstream_manifests fetch --offline   # from $MVC_BUNDLE_DIR/upstream-manifests
    python -m harness.upstream_manifests verify
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from harness.config import BUNDLE_UPSTREAM_MANIFESTS_DIR, REPO_ROOT

log = logging.getLogger(__name__)

LOCK_FILE = REPO_ROOT / "ci" / "manifests.lock"
GITHUB_RELEASE_BASE = "https://github.com"
# Far above any release manifest (CNPG 1.31.0 is 1.3 MB); stops a runaway download early.
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 120
_CHUNK = 1024 * 1024

# re.ASCII: \w is exactly [A-Za-z0-9_], never other Unicode letters or digits.
_KEY_RE = re.compile(r"^[a-z0-9_]{1,64}$")
# GitHub owner (alphanumerics and hyphens) / repository name; "." and ".." are not repository names.
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[\w.-]{1,100}$", re.ASCII)
_TAG_RE = re.compile(r"^[A-Za-z0-9][\w.+-]{0,127}$", re.ASCII)
_ASSET_RE = re.compile(r"^[A-Za-z0-9][\w.+-]{0,250}\.ya?ml$", re.ASCII)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DIR_PART_RE = re.compile(r"^\w[\w.-]{0,127}$", re.ASCII)
_DIR_ROOT = "manifests"

Opener = Callable[[str], AbstractContextManager[IO[bytes]]]


class ChecksumMismatchError(ValueError):
    """A fetched manifest's sha256 differs from the one pinned in the lock file."""


@dataclass(frozen=True)
class ManifestPin:
    """One upstream release asset pinned by sha256, and the kustomize directory that uses it."""

    key: str
    repo: str
    tag: str
    asset: str
    sha256: str
    directory: str

    @property
    def url(self) -> str:
        """The GitHub release download URL for this exact tag and asset."""
        tag = urllib.parse.quote(self.tag, safe="")
        asset = urllib.parse.quote(self.asset, safe="")
        return f"{GITHUB_RELEASE_BASE}/{self.repo}/releases/download/{tag}/{asset}"

    def dest(self, root: Path = REPO_ROOT) -> Path:
        """Where the verified asset lives inside a checkout rooted at ``root``."""
        return root.joinpath(*self.directory.split("/"), self.asset)


def _field(table: dict[str, Any], name: str, pattern: re.Pattern[str], where: str) -> str:
    value = table.get(name)
    if not isinstance(value, str) or not pattern.match(value):
        raise ValueError(f"{where}.{name} must be a string matching {pattern.pattern}, got {value!r}")
    return value


def _check_dir(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{where}.dir must be a string, got {value!r}")
    parts = value.split("/")
    if parts[0] != _DIR_ROOT or len(parts) < 2 or not all(_DIR_PART_RE.match(p) for p in parts):
        raise ValueError(f"{where}.dir must be a relative path under {_DIR_ROOT}/ without '.' parts, got {value!r}")
    return value


def parse_manifest_lock(data: dict[str, Any]) -> dict[str, ManifestPin]:
    """Validate a parsed ``ci/manifests.lock`` document and return its pins keyed by name."""
    tables = data.get("manifests")
    if not isinstance(tables, dict) or not tables:
        raise ValueError("[manifests.<name>] tables are required")
    pins: dict[str, ManifestPin] = {}
    destinations: set[tuple[str, str]] = set()
    for key, raw in tables.items():
        where = f"manifests.{key}"
        if not _KEY_RE.match(key):
            raise ValueError(f"{where}: name must match {_KEY_RE.pattern}")
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be a table")
        pin = ManifestPin(
            key=key,
            repo=_field(raw, "repo", _REPO_RE, where),
            tag=_field(raw, "tag", _TAG_RE, where),
            asset=_field(raw, "asset", _ASSET_RE, where),
            sha256=_field(raw, "sha256", _SHA256_RE, where),
            directory=_check_dir(raw.get("dir"), where),
        )
        if (pin.directory, pin.asset) in destinations:
            raise ValueError(f"{where}: {pin.directory}/{pin.asset} is already pinned by another entry")
        destinations.add((pin.directory, pin.asset))
        pins[key] = pin
    return pins


def loads_manifest_lock(text: str) -> dict[str, ManifestPin]:
    """Parse and validate lock file text; malformed TOML is reported as ``ValueError``."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"manifests lock is not valid TOML: {exc}") from exc
    return parse_manifest_lock(data)


def load_manifest_lock(path: Path = LOCK_FILE) -> dict[str, ManifestPin]:
    """Read and validate the pinned manifests lock file."""
    return loads_manifest_lock(path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    """Hex sha256 of a file's contents."""
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def is_verified(pin: ManifestPin, path: Path) -> bool:
    """True when ``path`` is a regular file whose sha256 is the pinned one."""
    return path.is_file() and sha256_file(path) == pin.sha256


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow release-asset redirects only to other HTTPS URLs."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise urllib.error.URLError(f"refusing redirect from {req.full_url} to non-HTTPS {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_open(url: str) -> AbstractContextManager[IO[bytes]]:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise ValueError(f"only https:// downloads are allowed, got {url!r}")
    opener = urllib.request.build_opener(_HttpsOnlyRedirects())
    return opener.open(
        urllib.request.Request(url, headers={"User-Agent": "minimal-viable-cloud"}), timeout=DOWNLOAD_TIMEOUT_S
    )


def _copy_hashed(src: IO[bytes], out: IO[bytes], *, limit: int = MAX_MANIFEST_BYTES) -> str:
    digest = hashlib.sha256()
    size = 0
    while chunk := src.read(_CHUNK):
        size += len(chunk)
        if size > limit:
            raise ValueError(f"manifest exceeds {limit} bytes")
        digest.update(chunk)
        out.write(chunk)
    return digest.hexdigest()


def fetch_to(pin: ManifestPin, dest: Path, *, source_dir: Path | None = None, opener: Opener = _https_open) -> Path:
    """Place the pinned asset at ``dest``, verified against its sha256.

    Reads ``source_dir/<asset>`` when given (airgap bundle), else downloads ``pin.url``. The bytes go
    to a temporary file next to ``dest`` and replace ``dest`` only when the sha256 matches; on a
    mismatch nothing is written and :class:`ChecksumMismatchError` is raised. An existing ``dest``
    that already verifies is kept as it is.
    """
    if is_verified(pin, dest):
        log.info("%s: %s already verified", pin.key, dest)
        return dest
    if dest.exists():
        log.warning("%s: replacing %s, which does not match the pinned sha256", pin.key, dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{pin.asset}.", suffix=".part", dir=dest.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            if source_dir is not None:
                origin = str(source_dir / pin.asset)
                with (source_dir / pin.asset).open("rb") as src:
                    digest = _copy_hashed(src, out)
            else:
                origin = pin.url
                with opener(pin.url) as src:
                    digest = _copy_hashed(src, out)
        if digest != pin.sha256:
            raise ChecksumMismatchError(f"{pin.key}: {origin} has sha256 {digest}, but the lock pins {pin.sha256}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    log.info("%s: verified %s -> %s", pin.key, origin, dest)
    return dest


def fetch_manifest(
    pin: ManifestPin, *, root: Path = REPO_ROOT, source_dir: Path | None = None, opener: Opener = _https_open
) -> Path:
    """Fetch and verify ``pin`` into its kustomize directory under ``root``."""
    return fetch_to(pin, pin.dest(root), source_dir=source_dir, opener=opener)


def ensure_all(
    *, lock: Path = LOCK_FILE, root: Path = REPO_ROOT, source_dir: Path | None = None, opener: Opener = _https_open
) -> list[Path]:
    """Fetch every pinned manifest that is missing or does not verify; return their paths."""
    return [
        fetch_manifest(pin, root=root, source_dir=source_dir, opener=opener)
        for pin in load_manifest_lock(lock).values()
    ]


def _select(pins: dict[str, ManifestPin], names: Sequence[str]) -> list[ManifestPin]:
    unknown = sorted(set(names) - set(pins))
    if unknown:
        raise SystemExit(f"unknown manifest name(s) {unknown}; the lock pins {sorted(pins)}")
    return [pins[n] for n in names] if names else list(pins.values())


def main(
    argv: Sequence[str] | None = None,
    *,
    lock: Path = LOCK_FILE,
    root: Path = REPO_ROOT,
    bundle_dir: Path = BUNDLE_UPSTREAM_MANIFESTS_DIR,
    opener: Opener = _https_open,
) -> int:
    """CLI entry point. Paths come from the repository layout and MVC_BUNDLE_DIR, never from argv."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Fetch or verify the pinned upstream manifests in ci/manifests.lock.")
    parser.add_argument("command", choices=("fetch", "verify"))
    parser.add_argument("names", nargs="*", help="Lock entries to act on (default: all)")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Copy assets from the airgap bundle ($MVC_BUNDLE_DIR/upstream-manifests) instead of downloading",
    )
    args = parser.parse_args(argv)
    pins = _select(load_manifest_lock(lock), args.names)

    if args.command == "verify":
        bad = [pin for pin in pins if not is_verified(pin, pin.dest(root))]
        for pin in bad:
            log.error("%s: %s is missing or does not match sha256 %s", pin.key, pin.dest(root), pin.sha256)
        return 1 if bad else 0

    source_dir = bundle_dir if args.offline else None
    try:
        for pin in pins:
            fetch_manifest(pin, root=root, source_dir=source_dir, opener=opener)
    except (ChecksumMismatchError, OSError):
        log.exception("could not place a verified copy of every pinned manifest")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
