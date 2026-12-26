"""Unit tests for pinned Istio images and etcd probe parsing (no cluster needed)."""

from __future__ import annotations

import pytest
import yaml

from harness.config import MANIFESTS_DIR
from harness.rolling import _EtcdStability, parse_etcd_probe_output


@pytest.mark.unit
def test_istio_gateway_image_matches_pinned_istio_tag() -> None:
    operator = yaml.safe_load((MANIFESTS_DIR / "istio-operator.yaml").read_text(encoding="utf-8"))
    tag = str(operator["spec"]["tag"])
    gateway = (MANIFESTS_DIR / "overlays" / "fedora-coreos-ha" / "istio-gateway.yaml").read_text(encoding="utf-8")
    images = [line.split("image:", 1)[1].strip() for line in gateway.splitlines() if "image:" in line]
    assert images == [f"{operator['spec']['hub']}/proxyv2:{tag}"]


@pytest.mark.unit
def test_parse_etcd_probe_output_reads_health_and_leader_metrics() -> None:
    out = (
        '{"health":"true","reason":""}\n'
        "# HELP etcd_server_is_leader whether this member is leader\n"
        "etcd_server_is_leader 1\n"
        "etcd_server_leader_changes_seen_total 3\n"
    )
    probe = parse_etcd_probe_output(out)
    assert probe.healthy is True
    assert probe.is_leader is True
    assert probe.leader_changes == 3


@pytest.mark.unit
def test_parse_etcd_probe_output_fallback_and_errors() -> None:
    probe = parse_etcd_probe_output('{"health":"true"}')
    assert probe.healthy is True
    assert probe.is_leader is None
    assert probe.leader_changes is None
    assert parse_etcd_probe_output('["health"]').healthy is False
    with pytest.raises(ValueError):
        parse_etcd_probe_output("not json")
    for bad_count in ("many", "inf", "nan", "-1"):
        bad = f'{{"health":"true"}}\netcd_server_leader_changes_seen_total {bad_count}\n'
        with pytest.raises(ValueError):
            parse_etcd_probe_output(bad)


@pytest.mark.unit
def test_etcd_stability_needs_two_matching_healthy_probes() -> None:
    stability = _EtcdStability(member_count=3)
    healthy = {"healthy_count": 3, "leader": "10.0.0.1", "raft_term": 2}
    assert stability.observe(healthy) is False
    assert stability.observe(healthy) is True

    stability = _EtcdStability(member_count=3)
    assert stability.observe(healthy) is False
    assert stability.observe({**healthy, "leader": "10.0.0.2"}) is False
    assert stability.observe({**healthy, "healthy_count": 2}) is False
    assert stability.checks == 0
