"""Fast unit tests for harness/proxmox.py and harness/images.py (no QEMU/KVM or network)."""

from __future__ import annotations

import io
import json
import socket
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from harness import images
from harness.proxmox import ProxmoxHarness, _generate_random_password, _terminate_proc


def _bare_harness(tmp_path: Path) -> ProxmoxHarness:
    h = object.__new__(ProxmoxHarness)
    h.session_dir = tmp_path
    h.ssh_key_path = tmp_path / "id_ed25519"
    h.ssh_pubkey = "ssh-ed25519 AAAA test"
    h.ssh_port = 22222
    h.api_port = 18006
    h.password_file = tmp_path / "pw.txt"
    h.password = "secret-pass"
    h.api_ticket = "PVE:ticket"
    h._qemu_proc = None
    h._port_forwards = []
    h._uploaded_files = set()
    h._pki = None
    h._service_image_tar = None
    return h


@pytest.mark.unit
def test_proxmox_password_terminate_and_properties(tmp_path: Path) -> None:
    pw = _generate_random_password(24)
    assert len(pw) == 24
    assert pw != _generate_random_password(24)

    _terminate_proc(None)
    done_proc = MagicMock()
    done_proc.poll.return_value = 0
    _terminate_proc(done_proc)
    done_proc.terminate.assert_not_called()

    slow_proc = MagicMock()
    slow_proc.poll.return_value = None
    slow_proc.wait.side_effect = [subprocess.TimeoutExpired("cmd", 1), 0]
    _terminate_proc(slow_proc, timeout=1)
    slow_proc.terminate.assert_called_once()
    slow_proc.kill.assert_called_once()

    h = _bare_harness(tmp_path)
    assert h.api_base == "https://127.0.0.1:18006/api2/json"
    assert h.airgap_http_base.endswith("/airgap")
    assert ":" in h.oci_registry_addr
    with pytest.raises(RuntimeError, match="Session TLS material"):
        _ = h.pki


@pytest.mark.unit
def test_proxmox_ssh_scp_guest_ssh_and_vm_ops(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    ok = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="ok\n", stderr="")
    fail = subprocess.CompletedProcess(args=["ssh"], returncode=1, stdout="", stderr="boom")

    with patch("harness.proxmox.subprocess.run", return_value=ok) as mock_run:
        assert h.pve_ssh("echo ok").stdout == "ok\n"
        assert h.guest_ssh("10.20.0.30", "nixos", "echo ok").stdout == "ok\n"
        h.pve_scp(tmp_path / "a", "/tmp/a", cache_key="k1")
        h.pve_scp(tmp_path / "a", "/tmp/a", cache_key="k1")  # cached, no extra call
        h.power_off_vm(203)
        h.power_on_vm(203)
        h.destroy_vm(203)
        h.stop_ha_load_balancer()
    assert mock_run.call_count == 7  # 1 pve_ssh + 1 guest_ssh + 1 scp + 4 vm/lb ops

    with patch("harness.proxmox.subprocess.run", return_value=fail):
        with pytest.raises(RuntimeError, match="Proxmox SSH command failed"):
            h.pve_ssh("false")
        with pytest.raises(RuntimeError, match="Guest SSH"):
            h.guest_ssh("10.20.0.30", "nixos", "false")


@pytest.mark.unit
def test_proxmox_start_port_forward_reactive_and_failure(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    fake_proc = MagicMock()
    fake_proc.stderr = io.BytesIO(b"debug1: Local forwarding listening on 127.0.0.1 port 12345.\n")
    fake_proc.poll.return_value = None

    with (
        patch("harness.proxmox.pick_free_port", return_value=12345),
        patch("harness.proxmox.subprocess.Popen", return_value=fake_proc),
        patch("harness.proxmox.socket.create_connection", return_value=MagicMock()),
    ):
        port, proc = h.start_port_forward("10.20.0.30", 6443)
    assert port == 12345
    assert proc is fake_proc
    h.stop_port_forward(proc)
    assert proc not in h._port_forwards

    # Early SSH exit raises RuntimeError
    dead_proc = MagicMock()
    dead_proc.stderr = io.BytesIO(b"Permission denied\n")
    dead_proc.poll.return_value = 255
    with (
        patch("harness.proxmox.pick_free_port", return_value=12346),
        patch("harness.proxmox.subprocess.Popen", return_value=dead_proc),
        pytest.raises(RuntimeError, match="SSH port forward failed"),
    ):
        h.start_port_forward("10.20.0.30", 6443)


@pytest.mark.unit
def test_proxmox_wait_pve_ssh_and_services_and_template(tmp_path: Path) -> None:
    h = _bare_harness(tmp_path)
    (tmp_path / "pve-serial.log").write_text("Debian GNU/Linux\npve-node login: ", encoding="utf-8")

    ok_ssh = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="pve-ssh-ok\n", stderr="")
    with patch.object(h, "pve_ssh", return_value=ok_ssh):
        h._wait_pve_ssh(timeout_s=5)
        h._wait_pve_services(timeout_s=5)

    # Dead QEMU process aborts immediately
    dead = MagicMock()
    dead.poll.return_value = 1
    dead.returncode = 1
    h._qemu_proc = dead
    with pytest.raises(RuntimeError, match="exited unexpectedly"):
        h._wait_pve_ssh(timeout_s=5)
    h._qemu_proc = None

    fail_svc = subprocess.CompletedProcess(args=["ssh"], returncode=124, stdout="", stderr="timed out")
    with patch.object(h, "pve_ssh", return_value=fail_svc), pytest.raises(TimeoutError, match="Proxmox VE services"):
        h._wait_pve_services(timeout_s=5)

    with pytest.raises(ValueError, match="Unknown guest distro"):
        h.ensure_guest_template_in_ceph("unknown-os")

    h._uploaded_files.add("ceph-tmpl-903")
    assert h.ensure_guest_template_in_ceph("nixos") == 903

    # api_get verifies JSON response extraction
    fake_pki = MagicMock()
    fake_pki.ca_cert = tmp_path / "ca.pem"
    fake_pki.ca_pem.return_value = "PEM"
    h._pki = fake_pki
    assert h.ca_cert_path == tmp_path / "ca.pem"
    assert h.airgap_ca_pem == "PEM"
    resp = MagicMock()
    resp.json.return_value = {"data": {"version": "8.3"}}
    with patch("harness.proxmox.requests.get", return_value=resp):
        assert h.api_get("/version") == {"version": "8.3"}

    h._atexit_cleanup()


@pytest.mark.unit
def test_images_helpers_port_keys_download_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    port = images.pick_free_port()
    assert 1024 <= port <= 65535
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", port))

    # ensure_ssh_keypair creates and reuses keypair
    priv, pub = images.ensure_ssh_keypair(tmp_path / "ssh")
    assert priv.exists()
    assert pub.startswith("ssh-ed25519 ")
    priv2, pub2 = images.ensure_ssh_keypair(tmp_path / "ssh")
    assert (priv2, pub2) == (priv, pub)

    # download_file caches and downloads
    dest = tmp_path / "dl" / "blob.bin"
    fake_resp = MagicMock()
    fake_resp.headers = {"Content-Length": "10"}
    fake_resp.iter_content.return_value = [b"12345", b"67890"]
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch("harness.images.requests.get", return_value=fake_resp) as mock_get:
        assert images.download_file("https://example.invalid/blob", dest) == dest
        assert dest.read_bytes() == b"1234567890"
        assert images.download_file("https://example.invalid/blob", dest) == dest
    assert mock_get.call_count == 1

    # load_airgap_manifest missing and valid
    bundle = tmp_path / "bundle"
    monkeypatch.setattr(images, "BUNDLE_DIR", bundle)
    monkeypatch.setattr(images, "BUNDLE_MANIFEST_JSON", bundle / "bundle-manifest.json")
    monkeypatch.setattr(images, "BUNDLE_VM_DIR", bundle / "vm-images")
    monkeypatch.setattr(images, "BUNDLE_K3S_DIR", bundle / "k3s")
    monkeypatch.setattr(images, "BUNDLE_SNAPS_DIR", bundle / "snaps")
    monkeypatch.setattr(images, "BUNDLE_OCI_DIR", bundle / "oci-images")
    monkeypatch.setattr(images, "BUNDLE_MANIFESTS_DIR", bundle / "manifests")
    monkeypatch.setattr(images, "BUNDLE_SSH_DIR", bundle / "ssh")
    monkeypatch.setattr(images, "BUNDLE_BIN_DIR", bundle / "bin")
    monkeypatch.setattr(images, "BUNDLE_TF_PLUGINS_DIR", bundle / "terraform-plugins")

    with pytest.raises(FileNotFoundError, match="Airgap bundle not found"):
        images.load_airgap_manifest()

    bundle.mkdir(parents=True)
    (bundle / "bundle-manifest.json").write_text(
        json.dumps({"snap_install_order": ["core22"], "oci_images": ["app.tar"]}),
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError, match="incomplete"):
        images.load_airgap_manifest()

    for rel in (
        "vm-images/pve-base.qcow2",
        "vm-images/fedora-coreos.raw.zst",
        "vm-images/ubuntu-core-26.raw.zst",
        "vm-images/nixos-mvc.raw.zst",
        "k3s/k3s",
        "k3s/k3s-install.sh",
        "k3s/k3s-airgap-images-amd64.tar.zst",
        "manifests/flux-install.yaml",
        "manifests/istio-install.yaml",
        "ssh/id_ed25519",
        "ssh/id_ed25519.pub",
        "bin/registry",
        "snaps/core22.snap",
        "snaps/core22.assert",
        "oci-images/app.tar",
    ):
        p = bundle / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"data")
    (bundle / "terraform-plugins").mkdir(parents=True)
    assert images.load_airgap_manifest()["oci_images"] == ["app.tar"]


@pytest.mark.unit
def test_images_qcow2_iso_and_wait_ssh(tmp_path: Path) -> None:
    qcow = tmp_path / "disk.qcow2"
    qcow.write_bytes(b"x" * 1000)

    # Already zstd-compressed returns immediately
    zstd_info = subprocess.CompletedProcess(
        args=["qemu-img"],
        returncode=0,
        stdout=json.dumps({"format-specific": {"data": {"compression-type": "zstd"}}}),
        stderr="",
    )
    with patch("harness.images.subprocess.run", return_value=zstd_info):
        assert images.ensure_qcow2_compressed(qcow) == qcow

    # Recompresses when smaller
    zlib_info = subprocess.CompletedProcess(
        args=["qemu-img"],
        returncode=0,
        stdout=json.dumps({"format-specific": {"data": {"compression-type": "zlib"}}}),
        stderr="",
    )

    def fake_convert(cmd: list[str], **_kwargs: object):
        if cmd[1] == "info":
            return zlib_info
        Path(cmd[-1]).write_bytes(b"x" * 500)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with patch("harness.images.subprocess.run", side_effect=fake_convert):
        images.ensure_qcow2_compressed(qcow)
    assert qcow.stat().st_size == 500

    # create_nocloud_iso invokes xorriso with network-config
    out_iso = tmp_path / "seed.iso"
    with patch("harness.images.subprocess.run") as mock_xorriso:
        assert images.create_nocloud_iso(out_iso, "#cloud-config\n", "instance-id: 1\n", "version: 2\n") == out_iso
    assert any("network-config" in str(a) for a in mock_xorriso.call_args.args[0])

    # _wait_ssh watches serial log and verifies ssh
    serial = tmp_path / "serial.log"
    serial.write_text("boot\npve-node login: ", encoding="utf-8")
    ok_ssh = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="ready\n", stderr="")
    with patch("harness.images._ssh_cmd", return_value=ok_ssh):
        images._wait_ssh(2222, tmp_path / "k", timeout_s=5, serial_log=serial)

    fail_ssh = subprocess.CompletedProcess(args=["ssh"], returncode=255, stdout="", stderr="refused")
    with patch("harness.images._ssh_cmd", return_value=fail_ssh), pytest.raises(TimeoutError, match="port 2222"):
        images._wait_ssh(2222, tmp_path / "k", timeout_s=5, serial_log=serial)
