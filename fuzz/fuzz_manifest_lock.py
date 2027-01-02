"""Fuzz the pinned upstream manifests lock parser (minimal_viable_cloud.upstream_manifests) with arbitrary text.

Security invariant: any lock that loads yields HTTPS GitHub release URLs for the pinned repository
and tag, a lowercase sha256, a flat cache filename ending in the asset, and (when ``dir`` is set)
destinations that stay under the checkout's manifests/ directory, so a crafted ci/manifests.lock
can neither point the download elsewhere nor write outside manifests/ or the cache dir.
"""

from __future__ import annotations

import os
import sys
import urllib.parse
from pathlib import Path

import atheris

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

with atheris.instrument_imports():
    from minimal_viable_cloud.upstream_manifests import loads_manifest_lock

ROOT = Path("/nonexistent/checkout")
MANIFESTS = os.path.join(str(ROOT), "manifests")
CACHE = Path("/nonexistent/cache")
HEX = frozenset("0123456789abcdef")


def test_one_input(data: bytes) -> None:
    try:
        pins = loads_manifest_lock(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return

    for pin in pins.values():
        url = urllib.parse.urlsplit(pin.url)
        if url.scheme != "https" or url.netloc != "github.com" or url.query or url.fragment:
            raise AssertionError(f"{pin} builds a URL outside github.com: {pin.url}")
        segments = url.path.split("/")
        if segments[3:5] != ["releases", "download"] or len(segments) != 7 or ".." in segments:
            raise AssertionError(f"{pin} builds an unexpected release path: {url.path}")
        if "/".join(segments[1:3]) != pin.repo or urllib.parse.unquote(segments[5]) != pin.tag:
            raise AssertionError(f"{pin} URL does not name its repo and tag: {pin.url}")
        if len(pin.sha256) != 64 or not set(pin.sha256) <= HEX:
            raise AssertionError(f"{pin} accepted a malformed sha256")
        cache_dest = os.path.normpath(str(pin.cache_path(CACHE)))
        if os.path.dirname(cache_dest) != str(CACHE) or not os.path.basename(cache_dest).endswith(pin.asset):
            raise AssertionError(f"{pin} cache_path escapes cache dir: {cache_dest}")
        if pin.directory is not None:
            dest = os.path.normpath(str(pin.dest(ROOT)))
            if os.path.commonpath([MANIFESTS, dest]) != MANIFESTS or dest == MANIFESTS:
                raise AssertionError(f"{pin} writes outside manifests/: {dest}")
            if os.path.basename(dest) != pin.asset:
                raise AssertionError(f"{pin} destination does not end in its asset name: {dest}")
        else:
            try:
                pin.dest(ROOT)
            except ValueError:
                pass
            else:
                raise AssertionError(f"{pin} without dir should reject dest()")


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
