"""Pinned upstream Kubernetes manifests, fetched at build/deploy time instead of committed copies.

``ci/manifests.lock`` names each manifest by its GitHub release (repository, tag, asset), the sha256
of the release asset, and optionally the repository kustomize directory (``dir``) that lists it.
:func:`fetch_to` downloads the asset over HTTPS (or copies it from an airgap bundle directory),
refuses it unless the sha256 matches, and only then moves it into place atomically.

Pins with ``dir`` (such as the CloudNativePG operator) are placed into that kustomize directory inside
a repository checkout. Pins without ``dir`` (such as Gateway API CRDs, consumed by ``infra_artifact``
and ``mvc preview``) live in the user cache (``$XDG_CACHE_HOME/mvc`` or ``~/.cache/mvc``) and can also
be resolved from ``$MVC_BUNDLE_DIR/upstream-manifests`` or an explicit override file.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from minimal_viable_cloud.templates import read_template_text

log = logging.getLogger(__name__)

MANIFESTS_LOCK_REL = "ci/manifests.lock"
GITHUB_RELEASE_BASE = "https://github.com"
UPSTREAM_MANIFESTS_SUBDIR = "upstream-manifests"
BUNDLE_DIR_ENV = "MVC_BUNDLE_DIR"
# Far above any release manifest (CNPG 1.31.0 is 1.3 MB, Gateway API 1.6.0 is 1.1 MB); stops runaway downloads early.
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


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_cache_dir() -> Path:
    """User cache directory for downloaded upstream manifests (``$XDG_CACHE_HOME/mvc`` or ``~/.cache/mvc``)."""
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "mvc"


def bundle_upstream_dir() -> Path | None:
    """Return ``$MVC_BUNDLE_DIR/upstream-manifests`` when ``MVC_BUNDLE_DIR`` is set, else ``None``."""
    raw = os.environ.get(BUNDLE_DIR_ENV)
    return Path(raw) / UPSTREAM_MANIFESTS_SUBDIR if raw else None


@dataclass(frozen=True)
class ManifestPin:
    """One upstream release asset pinned by sha256, with an optional repository kustomize directory."""

    key: str
    repo: str
    tag: str
    asset: str
    sha256: str
    directory: str | None = None

    @property
    def url(self) -> str:
        """The GitHub release download URL for this exact tag and asset."""
        tag = urllib.parse.quote(self.tag, safe="")
        asset = urllib.parse.quote(self.asset, safe="")
        return f"{GITHUB_RELEASE_BASE}/{self.repo}/releases/download/{tag}/{asset}"

    @property
    def cache_name(self) -> str:
        """Flat filename inside the user cache directory, disambiguated by lock key and tag."""
        return f"{self.key.replace('_', '-')}-{self.tag}-{self.asset}"

    def dest(self, root: Path | None = None) -> Path:
        """Where the verified asset lives inside a checkout rooted at ``root``."""
        if self.directory is None:
            raise ValueError(f"manifests.{self.key} has no repository destination dir")
        base = _repo_root() if root is None else root
        return base.joinpath(*self.directory.split("/"), self.asset)

    def cache_path(self, cache_dir: Path | None = None) -> Path:
        """Where the verified asset lives inside ``cache_dir`` (default :func:`default_cache_dir`)."""
        return (default_cache_dir() if cache_dir is None else cache_dir) / self.cache_name

    def target(self, *, root: Path | None = None, cache_dir: Path | None = None) -> Path:
        """Repository destination when ``directory`` is set, otherwise the cache path."""
        return self.dest(root) if self.directory is not None else self.cache_path(cache_dir)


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
    assets: set[str] = set()
    destinations: set[tuple[str, str]] = set()
    for key, raw in tables.items():
        where = f"manifests.{key}"
        if not _KEY_RE.match(key):
            raise ValueError(f"{where}: name must match {_KEY_RE.pattern}")
        if not isinstance(raw, dict):
            raise ValueError(f"{where} must be a table")
        raw_dir = raw.get("dir")
        directory = None if raw_dir is None else _check_dir(raw_dir, where)
        pin = ManifestPin(
            key=key,
            repo=_field(raw, "repo", _REPO_RE, where),
            tag=_field(raw, "tag", _TAG_RE, where),
            asset=_field(raw, "asset", _ASSET_RE, where),
            sha256=_field(raw, "sha256", _SHA256_RE, where),
            directory=directory,
        )
        if pin.directory is not None:
            if (pin.directory, pin.asset) in destinations:
                raise ValueError(f"{where}: {pin.directory}/{pin.asset} is already pinned by another entry")
            destinations.add((pin.directory, pin.asset))
        if pin.asset in assets:
            raise ValueError(f"{where}: asset {pin.asset!r} is already pinned by another entry")
        assets.add(pin.asset)
        pins[key] = pin
    return pins


def loads_manifest_lock(text: str) -> dict[str, ManifestPin]:
    """Parse and validate lock file text; malformed TOML is reported as ``ValueError``."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"manifests lock is not valid TOML: {exc}") from exc
    return parse_manifest_lock(data)


def load_manifest_lock(path: Path | None = None) -> dict[str, ManifestPin]:
    """Read and validate ``ci/manifests.lock`` (from ``path`` or the bundled package/checkout lock)."""
    text = read_template_text(MANIFESTS_LOCK_REL) if path is None else path.read_text(encoding="utf-8")
    return loads_manifest_lock(text)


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


def fetch_to(pin: ManifestPin, dest: Path, *, source_dir: Path | None = None, opener: Opener | None = None) -> Path:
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
    active_opener = _https_open if opener is None else opener
    try:
        with os.fdopen(fd, "wb") as out:
            if source_dir is not None:
                origin = str(source_dir / pin.asset)
                with (source_dir / pin.asset).open("rb") as src:
                    digest = _copy_hashed(src, out)
            else:
                origin = pin.url
                with active_opener(pin.url) as src:
                    digest = _copy_hashed(src, out)
        if digest != pin.sha256:
            raise ChecksumMismatchError(f"{pin.key}: {origin} has sha256 {digest}, but the lock pins {pin.sha256}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    log.info("%s: verified %s -> %s", pin.key, origin, dest)
    return dest


def fetch_manifest(
    pin: ManifestPin,
    *,
    root: Path | None = None,
    cache_dir: Path | None = None,
    source_dir: Path | None = None,
    opener: Opener | None = None,
) -> Path:
    """Fetch and verify ``pin`` into its repository ``dir`` (or cache when ``dir`` is omitted)."""
    return fetch_to(pin, pin.target(root=root, cache_dir=cache_dir), source_dir=source_dir, opener=opener)


def resolve_manifest(
    pin: ManifestPin,
    *,
    override_path: Path | None = None,
    cache_dir: Path | None = None,
    source_dir: Path | None = None,
    opener: Opener | None = None,
) -> Path:
    """Return a local, sha256-verified copy of ``pin`` for runtime consumers (cache-backed).

    Resolution order:
    1. ``override_path`` when given (must exist and match ``pin.sha256``; never falls back).
    2. Already-verified cache file under ``cache_dir`` (default :func:`default_cache_dir`).
    3. ``source_dir/<asset>`` when ``source_dir`` is given (strict offline), else
       ``$MVC_BUNDLE_DIR/upstream-manifests/<asset>`` when that file exists.
    4. HTTPS download from ``pin.url`` via ``opener``, cached atomically after verifying sha256.
    """
    if override_path is not None:
        if not override_path.is_file():
            raise FileNotFoundError(f"{pin.key}: override file not found: {override_path}")
        digest = sha256_file(override_path)
        if digest != pin.sha256:
            raise ChecksumMismatchError(
                f"{pin.key}: {override_path} has sha256 {digest}, but the lock pins {pin.sha256}"
            )
        return override_path

    dest = pin.cache_path(cache_dir)
    if is_verified(pin, dest):
        return dest

    src = source_dir
    if src is None:
        bundle = bundle_upstream_dir()
        if bundle is not None and (bundle / pin.asset).is_file():
            src = bundle
    return fetch_to(pin, dest, source_dir=src, opener=opener)
