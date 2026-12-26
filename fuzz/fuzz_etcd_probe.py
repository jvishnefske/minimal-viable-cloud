"""Fuzz parsing of the etcd health/metrics probe output (harness/rolling.py)."""

from __future__ import annotations

import sys

import atheris

with atheris.instrument_imports():
    from harness.rolling import EtcdMemberProbe, parse_etcd_probe_output


def test_one_input(data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")
    try:
        probe = parse_etcd_probe_output(text)
    except (ValueError, RecursionError):
        # Not JSON on the first line, or a metric value that is not a number.
        return
    if not isinstance(probe, EtcdMemberProbe) or not isinstance(probe.healthy, bool):
        raise AssertionError(f"unexpected probe result {probe!r}")
    if probe.is_leader is not None and not isinstance(probe.is_leader, bool):
        raise AssertionError(f"is_leader is not a bool: {probe!r}")
    if probe.leader_changes is not None and not isinstance(probe.leader_changes, int):
        raise AssertionError(f"leader_changes is not an int: {probe!r}")


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
