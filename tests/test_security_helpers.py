"""Unit tests for the network plan, session TLS, airgap HTTPS server and CLI path confinement."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
import requests

from harness.airgap_http_server import _sd_notify, make_server, resolve_artifact, server_tls_context
from harness.airgap_http_server import main as airgap_main
from harness.config import (
    DNSMASQ_CONF_MARKER,
    NETWORK,
    dnsmasq_bridge_conf,
    load_network_plan,
    parse_network_plan,
    with_dnsmasq_conf,
)
from harness.tls import SessionPki, create_session_pki, subject_alt_names
from scripts.prepare_airgap_bundle import find_image_refs, missing_microk8s_images
from services.build_oci import IMAGE_REF, IMAGE_TAG, confine_output

REPO_ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = "127.0.0.1"


def _plan_doc() -> dict:
    return {
        "bridge": {
            "name": "vmbr0",
            "subnet": "192.168.77.0/24",
            "gateway": "192.168.77.1",
            "dhcp_first": "192.168.77.100",
            "dhcp_last": "192.168.77.200",
        },
        "guests": {"fedora-coreos": {"name": "fcos-node", "mac": "52:54:00:aa:bb:cc", "ip": "192.168.77.10"}},
    }


@pytest.mark.unit
def test_repo_network_plan_loads_and_matches_guest_config() -> None:
    assert load_network_plan() == NETWORK
    assert {"fedora-coreos", "ubuntu-core", "nixos"} <= set(NETWORK.guests)
    assert NETWORK.prefix_len == 24


@pytest.mark.unit
def test_dnsmasq_conf_lists_every_guest() -> None:
    plan = parse_network_plan(_plan_doc())
    conf = dnsmasq_bridge_conf(plan).splitlines()
    assert "dhcp-range=192.168.77.100,192.168.77.200,12h" in conf
    assert "dhcp-option=option:router,192.168.77.1" in conf
    assert "dhcp-host=52:54:00:aa:bb:cc,192.168.77.10,fcos-node" in conf


@pytest.mark.unit
@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("bridge", "gateway", "10.0.0.1"),
        ("bridge", "gateway", "192.168.77.0"),
        ("bridge", "subnet", "192.168.77.1/24"),
        ("bridge", "subnet", "fd00::/64"),
        ("bridge", "dhcp_first", "192.168.77.250"),
        ("bridge", "name", "br0\ninterface=eth0"),
        ("guest", "ip", "192.168.77.150"),
        ("guest", "ip", "192.168.77.1"),
        ("guest", "mac", "52:54:00:aa:bb:cc\ndhcp-boot=evil"),
        ("guest", "name", "bad name"),
        ("guest", "name", 7),
    ],
)
def test_network_plan_rejects_bad_values(section: str, key: str, value: object) -> None:
    doc = _plan_doc()
    table = doc["bridge"] if section == "bridge" else doc["guests"]["fedora-coreos"]
    table[key] = value
    with pytest.raises(ValueError):
        parse_network_plan(doc)


@pytest.mark.unit
def test_network_plan_requires_tables() -> None:
    with pytest.raises(ValueError):
        parse_network_plan({})
    bridge_only = {"bridge": _plan_doc()["bridge"]}
    with pytest.raises(ValueError):
        parse_network_plan(bridge_only)
    bad_guest = _plan_doc()
    bad_guest["guests"]["fedora-coreos"] = "not-a-table"
    with pytest.raises(ValueError):
        parse_network_plan(bad_guest)


@pytest.mark.unit
def test_with_dnsmasq_conf_keeps_heredoc_indentation() -> None:
    script = f"x\n  cat <<EOF\n  {DNSMASQ_CONF_MARKER}\n  EOF\n"
    rendered = with_dnsmasq_conf(script)
    assert DNSMASQ_CONF_MARKER not in rendered
    assert "\n  interface=vmbr0\n" in rendered
    with pytest.raises(ValueError):
        with_dnsmasq_conf("no marker here")


@pytest.mark.unit
def test_subject_alt_names_validates_entries() -> None:
    assert subject_alt_names([LOOPBACK], ["localhost", "pve-node.local"]) == (
        "IP:127.0.0.1,DNS:localhost,DNS:pve-node.local"
    )
    for bad in (["bad name"], ["evil,IP:1.2.3.4"], [""], ["a" * 64]):
        with pytest.raises(ValueError):
            subject_alt_names([], bad)
    with pytest.raises(ValueError):
        subject_alt_names(["not-an-ip"], [])
    with pytest.raises(ValueError):
        subject_alt_names([], [])


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> SessionPki:
    return create_session_pki(
        tmp_path_factory.mktemp("pki"), airgap_ip=LOOPBACK, pve_hostname="pve-node", pve_fqdn="pve-node.local"
    )


@pytest.fixture
def airgap_root(tmp_path: Path) -> Path:
    root = tmp_path / "srv"
    (root / "k3s").mkdir(parents=True)
    (root / "k3s" / "k3s").write_bytes(b"k3s-binary")
    (tmp_path / "secret").write_text("outside", encoding="utf-8")
    (root / "escape").symlink_to(tmp_path / "secret")
    return root


def _serve(root: Path, cert: Path, key: Path) -> Iterator[str]:
    srv = make_server(str(root), LOOPBACK, 0, server_tls_context(str(cert), str(key)))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://{LOOPBACK}:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.unit
def test_session_pki_keys_are_owner_only(pki: SessionPki) -> None:
    for key in (pki.airgap_server.key, pki.pve_api.key):
        assert (os.stat(key).st_mode & 0o077) == 0
    assert pki.ca_pem().startswith("-----BEGIN CERTIFICATE-----")


@pytest.mark.unit
def test_airgap_server_serves_over_verified_tls(pki: SessionPki, airgap_root: Path) -> None:
    for base in _serve(airgap_root, pki.airgap_server.cert, pki.airgap_server.key):
        ok = requests.get(f"{base}/airgap/k3s/k3s", verify=str(pki.ca_cert), timeout=10)
        assert ok.status_code == 200
        assert ok.content == b"k3s-binary"
        for path in ("/airgap/../secret", "/airgap/escape", "/airgap/%2e%2e/secret", "/etc/passwd", "/airgap/"):
            assert requests.get(f"{base}{path}", verify=str(pki.ca_cert), timeout=10).status_code == 404


@pytest.mark.unit
def test_airgap_server_rejected_without_session_ca(pki: SessionPki, airgap_root: Path) -> None:
    for base in _serve(airgap_root, pki.airgap_server.cert, pki.airgap_server.key):
        with pytest.raises(requests.exceptions.SSLError):
            requests.get(f"{base}/airgap/k3s/k3s", timeout=10)


@pytest.mark.unit
def test_pve_api_cert_is_valid_for_loopback(pki: SessionPki, airgap_root: Path) -> None:
    for base in _serve(airgap_root, pki.pve_api.cert, pki.pve_api.key):
        resp = requests.get(f"{base}/airgap/k3s/k3s", verify=str(pki.ca_cert), timeout=10)
        assert resp.status_code == 200


@pytest.mark.unit
def test_resolve_artifact_stays_inside_root(airgap_root: Path) -> None:
    root = str(airgap_root)
    assert resolve_artifact(root, "/airgap/k3s/k3s?x=1") == os.path.realpath(airgap_root / "k3s" / "k3s")
    for path in ("/airgap/../secret", "/airgap/escape", "/airgap/k3s", "/airgap/", "/airgap/a\x00b", "/other/k3s"):
        assert resolve_artifact(root, path) is None


@pytest.mark.unit
def test_airgap_server_main_requires_tls_and_sd_notify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    monkeypatch.delenv("AIRGAP_TLS_CERT", raising=False)
    monkeypatch.delenv("AIRGAP_TLS_KEY", raising=False)
    assert airgap_main() == 2

    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert _sd_notify("READY=1") is False

    sock_path = tmp_path / "airgap-notify.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(str(sock_path))
        server.settimeout(2.0)
        monkeypatch.setenv("NOTIFY_SOCKET", str(sock_path))
        assert _sd_notify("READY=1") is True
        assert server.recv(64) == b"READY=1"


@pytest.mark.unit
def test_confine_output_requires_tar_inside_bases(tmp_path: Path) -> None:
    target = tmp_path / "out" / "image.tar"
    assert confine_output(str(target), [str(tmp_path)]) == Path(os.path.realpath(target))
    for bad in (str(tmp_path / "image.txt"), str(tmp_path / ".." / "image.tar"), "/etc/image.tar"):
        with pytest.raises(ValueError):
            confine_output(bad, [str(tmp_path)])


@pytest.mark.unit
def test_service_image_tag_is_pinned_and_used_by_manifests() -> None:
    assert IMAGE_TAG != "latest"
    for name in ("time-server", "time-interval-server", "time-interval-client"):
        manifest = (REPO_ROOT / "manifests" / "base" / f"{name}.yaml").read_text(encoding="utf-8")
        assert f"image: {IMAGE_REF}\n" in manifest


@pytest.mark.unit
def test_find_image_refs_and_required_microk8s_images() -> None:
    text = (
        'image: "registry.k8s.io/pause:3.10"\n'
        "image: coredns/coredns:1.12.0\n"
        'sandbox_image = "docker.io/calico/node:v3.28.1"\n'
        "image: ${REGISTRY}/thing:1.0\n"
    )
    refs = find_image_refs(text)
    assert refs == {"registry.k8s.io/pause:3.10", "coredns/coredns:1.12.0", "docker.io/calico/node:v3.28.1"}
    assert missing_microk8s_images(sorted(refs)) == []
    assert missing_microk8s_images(["registry.k8s.io/pause:3.10"]) == ["coredns", "calico"]
