"""Fuzz the network address plan loader (harness/config.py) with arbitrary TOML.

Security invariant: any plan that loads renders a dnsmasq config whose lines are exactly the
expected directives, so a crafted network.toml can never inject extra dnsmasq options.
"""

from __future__ import annotations

import ipaddress
import sys
import tomllib

import atheris

with atheris.instrument_imports():
    from harness.config import dnsmasq_bridge_conf, parse_network_plan


def test_one_input(data: bytes) -> None:
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError):
        return
    try:
        plan = parse_network_plan(doc)
    except ValueError:
        return

    subnet = ipaddress.ip_network(plan.subnet)
    for guest in plan.guests.values():
        if ipaddress.ip_address(guest.ip) not in subnet:
            raise AssertionError(f"guest {guest} accepted outside {subnet}")
    conf = dnsmasq_bridge_conf(plan).splitlines()
    if len(conf) != 6 + len(plan.guests):
        raise AssertionError(f"dnsmasq config has unexpected lines: {conf}")
    if sum(line.startswith("dhcp-host=") for line in conf) != len(plan.guests):
        raise AssertionError(f"dnsmasq dhcp-host lines do not match the guests: {conf}")


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
