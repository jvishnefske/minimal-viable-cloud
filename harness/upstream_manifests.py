"""Repository CLI and harness wrapper around :mod:`minimal_viable_cloud.upstream_manifests`.

``ci/manifests.lock`` pins upstream release manifests by sha256. The lock parser, verifier, and
downloader live in :mod:`minimal_viable_cloud.upstream_manifests` so ``mvc`` and ``infra_artifact``
use the exact same mechanism; this module adds the repository paths and the CLI:

    python -m harness.upstream_manifests fetch             # online, from GitHub
    python -m harness.upstream_manifests fetch --offline   # from $MVC_BUNDLE_DIR/upstream-manifests
    python -m harness.upstream_manifests verify
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from harness.config import BUNDLE_UPSTREAM_MANIFESTS_DIR, REPO_ROOT
from minimal_viable_cloud import upstream_manifests as _um
from minimal_viable_cloud.upstream_manifests import (
    DOWNLOAD_TIMEOUT_S,
    GITHUB_RELEASE_BASE,
    MAX_MANIFEST_BYTES,
    ChecksumMismatchError,
    ManifestPin,
    Opener,
    _copy_hashed,
    _https_open,
    _HttpsOnlyRedirects,
    default_cache_dir,
    fetch_to,
    is_verified,
    loads_manifest_lock,
    parse_manifest_lock,
    resolve_manifest,
    sha256_file,
)

__all__ = [
    "DOWNLOAD_TIMEOUT_S",
    "GITHUB_RELEASE_BASE",
    "LOCK_FILE",
    "MAX_MANIFEST_BYTES",
    "ChecksumMismatchError",
    "ManifestPin",
    "Opener",
    "_HttpsOnlyRedirects",
    "_copy_hashed",
    "_https_open",
    "default_cache_dir",
    "ensure_all",
    "fetch_manifest",
    "fetch_to",
    "is_verified",
    "load_manifest_lock",
    "loads_manifest_lock",
    "main",
    "parse_manifest_lock",
    "resolve_manifest",
    "sha256_file",
]

log = logging.getLogger(__name__)

LOCK_FILE = REPO_ROOT / "ci" / "manifests.lock"


def load_manifest_lock(path: Path = LOCK_FILE) -> dict[str, ManifestPin]:
    """Read and validate the pinned manifests lock file."""
    return _um.load_manifest_lock(path)


def fetch_manifest(
    pin: ManifestPin,
    *,
    root: Path = REPO_ROOT,
    cache_dir: Path | None = None,
    source_dir: Path | None = None,
    opener: Opener | None = None,
) -> Path:
    """Fetch and verify ``pin`` into its kustomize directory under ``root`` (or cache if no ``dir``)."""
    return _um.fetch_manifest(pin, root=root, cache_dir=cache_dir, source_dir=source_dir, opener=opener)


def ensure_all(
    *,
    lock: Path = LOCK_FILE,
    root: Path = REPO_ROOT,
    cache_dir: Path | None = None,
    source_dir: Path | None = None,
    opener: Opener | None = None,
) -> list[Path]:
    """Fetch every pinned manifest that is missing or does not verify; return their paths."""
    return [
        fetch_manifest(pin, root=root, cache_dir=cache_dir, source_dir=source_dir, opener=opener)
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
    cache_dir: Path | None = None,
    opener: Opener | None = None,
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
        bad = [pin for pin in pins if not is_verified(pin, pin.target(root=root, cache_dir=cache_dir))]
        for pin in bad:
            log.error(
                "%s: %s is missing or does not match sha256 %s",
                pin.key,
                pin.target(root=root, cache_dir=cache_dir),
                pin.sha256,
            )
        return 1 if bad else 0

    source_dir = bundle_dir if args.offline else None
    try:
        for pin in pins:
            fetch_manifest(pin, root=root, cache_dir=cache_dir, source_dir=source_dir, opener=opener)
    except (ChecksumMismatchError, OSError):
        log.exception("could not place a verified copy of every pinned manifest")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
