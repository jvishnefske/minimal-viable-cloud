"""Fuzz request-path resolution of the airgap artifact server (harness/airgap_http_server.py).

Security invariant: whatever the request path, the server only ever resolves to a regular file
inside its root, even with `..`, percent-encoding, NUL bytes and a symlink that points outside.
"""

from __future__ import annotations

import os
import sys
import tempfile

import atheris

with atheris.instrument_imports():
    from harness.airgap_http_server import resolve_artifact

_TMP = tempfile.TemporaryDirectory(prefix="fuzz_airgap_")
BASE = os.path.realpath(_TMP.name)
ROOT = os.path.join(BASE, "srv")
os.makedirs(os.path.join(ROOT, "k3s"))
with open(os.path.join(ROOT, "k3s", "k3s"), "wb") as f:
    f.write(b"bin")
with open(os.path.join(BASE, "secret"), "wb") as f:
    f.write(b"outside")
os.symlink(os.path.join(BASE, "secret"), os.path.join(ROOT, "escape"))


def test_one_input(data: bytes) -> None:
    path = data.decode("utf-8", errors="replace")
    try:
        resolved = resolve_artifact(ROOT, path)
    except ValueError:
        # urllib.parse rejects some malformed authorities (e.g. an unbalanced IPv6 bracket).
        return
    if resolved is None:
        return
    if os.path.commonpath([ROOT, resolved]) != ROOT or not os.path.isfile(resolved):
        raise AssertionError(f"{path!r} resolved outside the artifact root: {resolved}")


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
