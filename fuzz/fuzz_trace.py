"""Fuzz Tempo trace JSON parsing (harness/observability.py) with arbitrary JSON documents."""

from __future__ import annotations

import json
import sys

import atheris

with atheris.instrument_imports():
    from harness.observability import TraceSummary, extract_trace_details, trace_matches_istio_and_rpc


DISTROS = ("fedora-coreos", "ubuntu-core")


def test_one_input(data: bytes) -> None:
    if not data:
        return
    # First byte picks the distro; the rest is the Tempo JSON document.
    distro = DISTROS[data[0] % len(DISTROS)]
    try:
        doc = json.loads(data[1:])
    except (ValueError, RecursionError):
        return
    if not isinstance(doc, dict):
        return

    summary = extract_trace_details(doc)
    if not isinstance(summary, TraceSummary):
        raise AssertionError("extract_trace_details returned a non-summary")
    for field in (summary.services, summary.span_names, summary.distros, summary.proxy_services):
        if not all(isinstance(item, str) and item for item in field):
            raise AssertionError(f"summary holds a non-string or empty value: {field}")
    if not summary.proxy_services <= summary.services:
        raise AssertionError("a proxy service is missing from the service set")
    if not isinstance(trace_matches_istio_and_rpc(summary, distro), bool):
        raise AssertionError("trace_matches_istio_and_rpc returned a non-bool")


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
