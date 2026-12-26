"""Fast offline unit tests for scripts/prepare_airgap_bundle.py (no VM or network required)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from harness.config import APP_OCI_IMAGES
from scripts.prepare_airgap_bundle import (
    _extract_tar_member,
    _normalize_image_ref,
    _safe_tar_name,
    build_manifest,
    download_snap_with_assertions,
    extract_manifest_images,
    main,
    prepare_k3s_airgap,
    prepare_oci_registry_binary,
    skopeo_pull_tar,
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes | str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode("utf-8") if isinstance(data, str) else data
    path.write_bytes(raw)
    return raw


@pytest.mark.unit
def test_build_manifest_scans_oci_images_and_checksums_from_disk(tmp_path: Path) -> None:
    """Regression test: every file in oci-images/ must appear in oci_images and sha256 automatically."""
    bundle = tmp_path / "airgap-bundle"
    expected_hashes: dict[str, str] = {}

    _write(bundle / "k3s" / "version.txt", "v1.37.4+k3s1\n")
    for rel, content in (
        ("k3s/k3s", b"k3s-bin"),
        ("k3s/k3s-install.sh", b"#!/bin/sh\n"),
        ("k3s/k3s-airgap-images-amd64.tar.zst", b"zst-images"),
        ("bin/registry", b"registry-bin"),
        ("manifests/flux-install.yaml", "image: ghcr.io/fluxcd/source-controller:v1.10.3\n"),
        ("manifests/istio-install.yaml", "image: docker.io/istio/pilot:1.31.3\n"),
        ("oci-images/mvc-time-services.tar", b"svc-tar"),
        ("oci-images/docker.io_grafana_tempo_2.6.1.tar", b"tempo-tar"),
        ("oci-images/docker.io_prom_prometheus_v2.55.1.tar", b"prometheus-tar"),
        ("oci-images/docker.io_example_extra_1.0.tar", b"extra-tar"),
    ):
        expected_hashes[rel] = _sha256(_write(bundle / rel, content))

    # In-progress partial downloads and build markers must be ignored.
    _write(bundle / "oci-images" / "docker.io_partial.tar.part", b"incomplete")
    _write(bundle / "vm-images" / "pve-base.qcow2", b"pve")
    _write(bundle / "vm-images" / "pve-base.v1.ready", "v1\n")
    _write(bundle / "vm-images" / "pve-base.building.qcow2", b"tmp")
    _write(bundle / "vm-images" / "fedora-coreos.raw.zst", b"fcos")
    _write(bundle / "vm-images" / "ubuntu-core-26.raw.zst", b"uc26")
    _write(bundle / "vm-images" / "nixos-mvc.raw.zst", b"nixos")

    mk8s_meta = {"name": "microk8s", "channel": "1.35-strict/stable", "version": "v1.35.6", "revision": 9073}
    _write(bundle / "snaps" / "core22.snap", b"core22")
    _write(bundle / "snaps" / "microk8s.snap", b"microk8s")
    _write(bundle / "snaps" / "microk8s.meta.json", json.dumps(mk8s_meta))

    # Intentionally pass only one remote ref to verify oci_images/sha256 come from disk, not hand lists.
    manifest = build_manifest(bundle, remote_image_refs=["docker.io/grafana/tempo:2.6.1"])

    assert set(manifest) == {
        "bundle_dir",
        "k3s",
        "microk8s",
        "snap_install_order",
        "oci_images",
        "remote_image_refs",
        "vm_images",
        "registry_bin",
        "terraform_plugins_dir",
        "sha256",
    }
    assert manifest["bundle_dir"] == str(bundle)
    assert manifest["k3s"] == {"version": "v1.37.4+k3s1"}
    assert manifest["microk8s"] == mk8s_meta
    assert manifest["snap_install_order"] == ["core22", "microk8s"]
    assert manifest["registry_bin"] == "bin/registry"
    assert manifest["terraform_plugins_dir"] == "terraform-plugins"
    assert manifest["vm_images"] == [
        "fedora-coreos.raw.zst",
        "nixos-mvc.raw.zst",
        "pve-base.qcow2",
        "ubuntu-core-26.raw.zst",
    ]

    disk_oci = sorted(p.name for p in (bundle / "oci-images").iterdir() if not p.name.endswith(".part"))
    assert manifest["oci_images"] == disk_oci
    assert "docker.io_prom_prometheus_v2.55.1.tar" in manifest["oci_images"]
    assert "docker.io_example_extra_1.0.tar" in manifest["oci_images"]
    for name in disk_oci:
        assert f"oci-images/{name}" in manifest["sha256"]
    assert manifest["sha256"] == expected_hashes
    assert "k3s/version.txt" not in manifest["sha256"]


@pytest.mark.unit
def test_build_manifest_snap_order_without_base_and_empty_dir(tmp_path: Path) -> None:
    empty_manifest = build_manifest(tmp_path / "empty")
    assert empty_manifest["oci_images"] == []
    assert empty_manifest["sha256"] == {}
    assert empty_manifest["snap_install_order"] == []

    bundle = tmp_path / "single-snap"
    _write(bundle / "snaps" / "microk8s.snap", b"mk8s")
    assert build_manifest(bundle)["snap_install_order"] == ["microk8s"]


@pytest.mark.unit
def test_main_manifest_only_writes_to_separate_output_without_network(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _write(bundle / "k3s" / "version.txt", "v1.37.4+k3s1\n")
    _write(bundle / "k3s" / "k3s", b"k3s")
    _write(bundle / "bin" / "registry", b"reg")
    _write(bundle / "manifests" / "flux-install.yaml", "      image: ghcr.io/fluxcd/source-controller:v1.10.3\n")
    _write(bundle / "manifests" / "istio-install.yaml", "      image: docker.io/istio/pilot:1.31.3\n")
    prom_bytes = _write(bundle / "oci-images" / "docker.io_prom_prometheus_v2.55.1.tar", b"prom")

    out_path = tmp_path / "out-manifest.json"
    rc = main(["--manifest-only", "--bundle-dir", str(bundle), "--manifest-out", str(out_path)])
    assert rc == 0
    assert not (bundle / "bundle-manifest.json").exists()

    manifest = json.loads(out_path.read_text(encoding="utf-8"))
    assert manifest["oci_images"] == ["docker.io_prom_prometheus_v2.55.1.tar"]
    assert manifest["sha256"]["oci-images/docker.io_prom_prometheus_v2.55.1.tar"] == _sha256(prom_bytes)
    assert set(APP_OCI_IMAGES) <= set(manifest["remote_image_refs"])
    assert "ghcr.io/fluxcd/source-controller:v1.10.3" in manifest["remote_image_refs"]
    assert "docker.io/istio/pilot:1.31.3" in manifest["remote_image_refs"]
    assert "docker.io/istio/proxyv2:1.31.3" in manifest["remote_image_refs"]


@pytest.mark.unit
def test_extract_manifest_images_validates_pinned_istio_tag(tmp_path: Path) -> None:
    manifests = tmp_path / "manifests"
    _write(manifests / "flux-install.yaml", '  image: "ghcr.io/fluxcd/kustomize-controller:v1.10.3"\n')
    _write(manifests / "istio-install.yaml", "  image: docker.io/istio/pilot:1.31.3\n")

    assert extract_manifest_images(manifests, pinned_istio_tag="1.31.3") == [
        "docker.io/istio/pilot:1.31.3",
        "docker.io/istio/proxyv2:1.31.3",
        "ghcr.io/fluxcd/kustomize-controller:v1.10.3",
    ]
    with pytest.raises(RuntimeError, match="pins tag 1.99.0"):
        extract_manifest_images(manifests, pinned_istio_tag="1.99.0")

    _write(manifests / "istio-install.yaml", "kind: Namespace\n")
    with pytest.raises(RuntimeError, match="Could not detect istio/pilot"):
        extract_manifest_images(manifests, pinned_istio_tag="1.31.3")


@pytest.mark.unit
def test_normalize_image_ref_and_safe_tar_name() -> None:
    assert _normalize_image_ref("alpine:3.20") == "docker.io/library/alpine:3.20"
    assert _normalize_image_ref("coredns/coredns:1.13.1") == "docker.io/coredns/coredns:1.13.1"
    assert _normalize_image_ref("'ghcr.io/fluxcd/source-controller:v1.10.3'") == (
        "ghcr.io/fluxcd/source-controller:v1.10.3"
    )
    assert _normalize_image_ref("localhost/app:1") == "localhost/app:1"
    assert _safe_tar_name("docker.io/prom/prometheus:v2.55.1") == "docker.io_prom_prometheus_v2.55.1.tar"


@pytest.mark.unit
def test_extract_tar_member_and_cached_prepare_steps(tmp_path: Path) -> None:
    # _extract_tar_member: valid archive, missing member, corrupt file
    layer_tar = tmp_path / "layer.tar"
    with tarfile.open(layer_tar, "w") as tf:
        info = tarfile.TarInfo("usr/bin/registry")
        payload = b"static-registry-binary"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    assert _extract_tar_member(layer_tar, "bin/registry") == payload
    assert _extract_tar_member(layer_tar, "bin/missing") is None
    bad_tar = tmp_path / "bad.tar"
    _write(bad_tar, b"not-a-tar")
    assert _extract_tar_member(bad_tar, "bin/registry") is None

    # Cached prepare steps must return without network or subprocesses
    k3s_dir = tmp_path / "k3s"
    for name in ("k3s", "k3s-install.sh", "k3s-airgap-images-amd64.tar.zst", "version.txt"):
        _write(k3s_dir / name, "v1.37.4+k3s1\n")
    prepare_k3s_airgap(k3s_dir)

    snaps_dir = tmp_path / "snaps"
    for ext in (".snap", ".assert", ".meta.json"):
        _write(snaps_dir / f"microk8s{ext}", "{}")
    assert download_snap_with_assertions("microk8s", "1.35-strict/stable", snaps_dir) == snaps_dir / "microk8s.snap"

    bin_dir = tmp_path / "bin"
    _write(bin_dir / "registry", b"cached-reg")
    assert prepare_oci_registry_binary(bin_dir) == bin_dir / "registry"

    oci_dir = tmp_path / "oci-images"
    cached_tar = oci_dir / "docker.io_prom_prometheus_v2.55.1.tar"
    _write(cached_tar, b"cached-prom")
    assert skopeo_pull_tar("docker.io/prom/prometheus:v2.55.1", oci_dir) == cached_tar


@pytest.mark.unit
def test_main_usb_export_copies_subset_and_writes_verifiable_manifest(tmp_path: Path) -> None:
    from minimal_viable_cloud.usb_airgap import verify_bundle_manifest

    bundle = tmp_path / "airgap-bundle"
    _write(bundle / "k3s" / "version.txt", "v1.37.4+k3s1\n")
    _write(bundle / "k3s" / "k3s", b"k3s-binary")
    _write(bundle / "k3s" / "k3s-airgap-images-amd64.tar.zst", b"k3s-images")
    _write(bundle / "manifests" / "flux-install.yaml", "kind: Namespace\n")
    _write(bundle / "oci-images" / "mvc-time-services.tar", b"svc-tar")
    _write(bundle / "oci-images" / "partial.tar.part", b"ignored")
    _write(bundle / "oci" / "mvc-app" / "oci-layout", '{"imageLayoutVersion":"1.0.0"}\n')
    _write(bundle / "oci" / "mvc-app" / "index.json", '{"schemaVersion":2,"manifests":[]}\n')
    # Non-USB artifacts that must NOT be copied to the USB stick
    _write(bundle / "vm-images" / "pve-base.qcow2", b"huge-vm")
    _write(bundle / "snaps" / "microk8s.snap", b"huge-snap")
    _write(bundle / "ssh" / "id_ed25519", b"private-key")
    _write(bundle / "terraform-plugins" / "provider", b"tf")

    usb_mount = tmp_path / "usb-mount"
    rc = main(["--bundle-dir", str(bundle), "--usb", str(usb_mount)])
    assert rc == 0

    airgap_dest = usb_mount / "airgap"
    assert (airgap_dest / "bundle-manifest.json").is_file()
    assert (airgap_dest / "k3s" / "k3s").is_file()
    assert (airgap_dest / "oci-images" / "mvc-time-services.tar").is_file()
    assert not (airgap_dest / "oci-images" / "partial.tar.part").exists()
    assert (airgap_dest / "oci" / "mvc-app" / "oci-layout").is_file()
    assert not (airgap_dest / "vm-images").exists()
    assert not (airgap_dest / "snaps").exists()
    assert not (airgap_dest / "ssh").exists()
    assert not (airgap_dest / "terraform-plugins").exists()

    verified = verify_bundle_manifest(airgap_dest)
    assert verified["k3s"] == {"version": "v1.37.4+k3s1"}
    assert "k3s/k3s" in verified["sha256"]
    assert "oci-images/mvc-time-services.tar" in verified["sha256"]
    assert "oci/mvc-app/oci-layout" in verified["sha256"]
    assert "k3s/version.txt" not in verified["sha256"]
