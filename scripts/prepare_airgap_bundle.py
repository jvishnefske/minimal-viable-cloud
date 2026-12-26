#!/usr/bin/env python3
"""Prepare the single self-contained airgap bundle folder (`airgap-bundle/`).

Run this script ONCE while online. Afterward, `pytest` runs completely airgapped
using ONLY files inside `airgap-bundle/` (with QEMU `restrict=on` blocking all
external internet access from Proxmox VE, Fedora CoreOS, and Ubuntu Core).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from harness.config import (  # noqa: E402
    APP_OCI_IMAGES,
    BUNDLE_BIN_DIR,
    BUNDLE_DIR,
    BUNDLE_K3S_DIR,
    BUNDLE_MANIFEST_JSON,
    BUNDLE_MANIFESTS_DIR,
    BUNDLE_OCI_DIR,
    BUNDLE_SNAPS_DIR,
    BUNDLE_SSH_DIR,
    BUNDLE_TF_PLUGINS_DIR,
    BUNDLE_VM_DIR,
    CACHE_DIR,
    K3S_INSTALL_SCRIPT_URL,
    K3S_RELEASE_API,
    MANIFESTS_DIR,
    MICROK8S_SNAP_CHANNEL,
    OCI_REGISTRY_IMAGE,
    SERVICES_DIR,
)
from harness.images import (  # noqa: E402
    download_file,
    ensure_fedora_coreos_image,
    ensure_nixos_image,
    ensure_pve_base_image,
    ensure_qcow2_compressed,
    ensure_ssh_keypair,
    ensure_ubuntu_core_image,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("prepare_airgap")

# Bundle files are only ever read by this user (they are streamed to the Proxmox node over SSH),
# so executables are owner-only.
OWNER_EXEC = 0o700
PVE_BASE_IMAGE = "pve-base.qcow2"
REGISTRY_BIN_REL = "bin/registry"

SNAP_HEADERS = {"Snap-Device-Series": "16"}
ASSERT_HEADERS = {"Snap-Device-Series": "16", "Accept": "application/x.ubuntu.assertion"}


def _safe_tar_name(image_ref: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", image_ref) + ".tar"


def _normalize_image_ref(ref: str) -> str:
    """Ensure image reference has an explicit registry prefix for containerd/skopeo consistency."""
    ref = ref.strip().strip('"').strip("'")
    first = ref.split("/", 1)[0]
    if "/" not in ref:
        return f"docker.io/library/{ref}"
    if "." not in first and ":" not in first and first != "localhost":
        return f"docker.io/{ref}"
    return ref


def skopeo_pull_tar(image_ref: str, out_dir: Path) -> Path:
    """Download a remote linux/amd64 container image into a docker-archive tarball via skopeo."""
    norm = _normalize_image_ref(image_ref)
    dest = out_dir / _safe_tar_name(norm)
    if dest.exists() and dest.stat().st_size > 0:
        log.info("Using cached OCI tarball %s", dest.name)
        return dest

    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tar.part")
    if tmp.exists():
        tmp.unlink()

    log.info("Pulling OCI image %s -> %s", norm, dest.name)
    subprocess.run(
        [
            "skopeo",
            "--insecure-policy",
            "copy",
            "--override-os",
            "linux",
            "--override-arch",
            "amd64",
            f"docker://{norm}",
            f"docker-archive:{tmp}:{norm}",
        ],
        check=True,
    )
    tmp.rename(dest)
    return dest


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def prepare_k3s_airgap() -> dict[str, str]:
    BUNDLE_K3S_DIR.mkdir(parents=True, exist_ok=True)
    k3s_bin = BUNDLE_K3S_DIR / "k3s"
    k3s_script = BUNDLE_K3S_DIR / "k3s-install.sh"
    k3s_images = BUNDLE_K3S_DIR / "k3s-airgap-images-amd64.tar.zst"
    ver_file = BUNDLE_K3S_DIR / "version.txt"

    if k3s_bin.exists() and k3s_script.exists() and k3s_images.exists() and ver_file.exists():
        ver = ver_file.read_text(encoding="utf-8").strip()
        log.info("Using cached k3s airgap bundle (%s)", ver)
        return {"version": ver}

    pinned = os.environ.get("MVC_K3S_VERSION", "").strip()
    if pinned:
        tag = pinned
        log.info("Using pinned k3s version from MVC_K3S_VERSION: %s", tag)
    else:
        log.info("Resolving latest k3s release from GitHub...")
        rel = requests.get(K3S_RELEASE_API, timeout=30)
        rel.raise_for_status()
        tag = rel.json()["tag_name"]
    tag_enc = urllib.parse.quote(tag, safe="")
    base_url = f"https://github.com/k3s-io/k3s/releases/download/{tag_enc}"

    download_file(f"{base_url}/k3s", k3s_bin)
    os.chmod(k3s_bin, OWNER_EXEC)
    download_file(f"{base_url}/k3s-airgap-images-amd64.tar.zst", k3s_images)
    download_file(K3S_INSTALL_SCRIPT_URL, k3s_script)
    os.chmod(k3s_script, OWNER_EXEC)
    ver_file.write_text(tag + "\n", encoding="utf-8")
    log.info("Prepared k3s %s airgap artifacts in %s", tag, BUNDLE_K3S_DIR)
    return {"version": tag}


def download_snap_with_assertions(snap_name: str, channel: str, out_dir: Path) -> tuple[Path, Path, dict]:
    """Download a snap binary and its full signed assertion chain (account-key + snap-declaration + snap-revision)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    snap_path = out_dir / f"{snap_name}.snap"
    assert_path = out_dir / f"{snap_name}.assert"
    meta_path = out_dir / f"{snap_name}.meta.json"

    if snap_path.exists() and assert_path.exists() and meta_path.exists():
        log.info("Using cached snap %s (%s)", snap_name, channel)
        return snap_path, assert_path, json.loads(meta_path.read_text(encoding="utf-8"))

    log.info("Fetching Snap Store metadata for %s (%s)...", snap_name, channel)
    info = requests.get(
        f"https://api.snapcraft.io/v2/snaps/info/{snap_name}",
        headers=SNAP_HEADERS,
        timeout=30,
    )
    info.raise_for_status()
    data = info.json()
    snap_id = data["snap-id"]

    entry = next(
        (
            c
            for c in data.get("channel-map", [])
            if c["channel"]["architecture"] == "amd64"
            and c["channel"]["name"] in (channel, channel.removeprefix("latest/"))
        ),
        None,
    )
    if entry is None:
        raise RuntimeError(f"Could not find snap {snap_name} channel {channel} for amd64")

    dl_url = entry["download"]["url"]
    sha_hex = entry["download"]["sha3-384"]
    sha_b64 = base64.urlsafe_b64encode(bytes.fromhex(sha_hex)).rstrip(b"=").decode("ascii")

    download_file(dl_url, snap_path)

    # Fetch assertions: snap-revision, snap-declaration, and their signing account-keys
    rev_r = requests.get(
        f"https://api.snapcraft.io/v2/assertions/snap-revision/{sha_b64}",
        headers=ASSERT_HEADERS,
        timeout=30,
    )
    rev_r.raise_for_status()
    decl_r = requests.get(
        f"https://api.snapcraft.io/v2/assertions/snap-declaration/16/{snap_id}",
        headers=ASSERT_HEADERS,
        timeout=30,
    )
    decl_r.raise_for_status()

    assertions: list[str] = []
    seen_keys: set[str] = set()
    for txt in (decl_r.text, rev_r.text):
        for line in txt.splitlines():
            if line.startswith("sign-key-sha3-384:"):
                key_id = line.split(":", 1)[1].strip()
                if key_id not in seen_keys:
                    seen_keys.add(key_id)
                    key_r = requests.get(
                        f"https://api.snapcraft.io/v2/assertions/account-key/{key_id}",
                        headers=ASSERT_HEADERS,
                        timeout=30,
                    )
                    key_r.raise_for_status()
                    assertions.append(key_r.text.strip())

    # Order: account-key(s) first, then snap-declaration, then snap-revision
    assertions.append(decl_r.text.strip())
    assertions.append(rev_r.text.strip())
    assert_path.write_text("\n\n".join(assertions) + "\n", encoding="utf-8")

    meta = {
        "name": snap_name,
        "channel": channel,
        "version": entry["version"],
        "revision": entry["revision"],
        "snap_id": snap_id,
    }
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    log.info("Saved snap %s rev %s + assertions to %s", snap_name, entry["revision"], out_dir)
    return snap_path, assert_path, meta


_IMAGE_REF_PATTERNS = (
    re.compile(r'image:\s*["\']?([a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)["\']?'),
    re.compile(r'sandbox_image\s*=\s*["\']([a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)["\']'),
)
MICROK8S_REQUIRED_IMAGES = ("pause", "coredns", "calico")


def find_image_refs(text: str) -> set[str]:
    """Container image references (`image: x:tag`, `sandbox_image = "x:tag"`) in a manifest or TOML text.

    Templated references (containing `$` or `{`) are skipped because they cannot be pulled as written.
    """
    return {m for pat in _IMAGE_REF_PATTERNS for m in pat.findall(text) if "$" not in m and "{" not in m}


def missing_microk8s_images(images: list[str]) -> list[str]:
    """Required MicroK8s image names that none of the discovered references mention."""
    return [tok for tok in MICROK8S_REQUIRED_IMAGES if not any(tok in img.lower() for img in images)]


def inspect_microk8s_snap(snap_path: Path) -> tuple[str | None, list[str]]:
    """Inspect microk8s.snap with unsquashfs to find its base snap and all container images it requires."""
    with tempfile.TemporaryDirectory(prefix="mk8s_inspect_") as td:
        td_path = Path(td)
        # Extract meta/snap.yaml
        snap_yaml_raw = subprocess.run(
            ["unsquashfs", "-cat", str(snap_path), "meta/snap.yaml"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        snap_meta = yaml.safe_load(snap_yaml_raw) or {}
        base_snap = snap_meta.get("base")
        log.info("microk8s.snap declared base snap: %s", base_snap)

        # Extract manifests & containerd configs to discover exact container images
        subprocess.run(
            [
                "unsquashfs",
                "-f",
                "-d",
                str(td_path / "sq"),
                str(snap_path),
                "default-args/containerd-template.toml",
                "addons/core/addons/dns/coredns.yaml",
                "upgrade-scripts/000-switch-to-calico/resources/calico.yaml",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        images: set[str] = set()
        for p in (td_path / "sq").rglob("*"):
            if p.is_file():
                images |= find_image_refs(p.read_text(encoding="utf-8", errors="ignore"))

        sorted_images = sorted(images)
        missing = missing_microk8s_images(sorted_images)
        if missing:
            raise RuntimeError(
                f"MicroK8s snap {snap_path} missing expected {missing} image reference(s); discovered={sorted_images}"
            )
        log.info("Discovered MicroK8s required container images: %s", sorted_images)
        return base_snap, sorted_images


def prepare_flux_and_istio_manifests() -> list[str]:
    """Export Flux and Istio installation manifests and return all required container image refs."""
    BUNDLE_MANIFESTS_DIR.mkdir(parents=True, exist_ok=True)
    images: set[str] = set()

    # 1. Export minimal Flux CD install manifest
    flux_yaml_path = BUNDLE_MANIFESTS_DIR / "flux-install.yaml"
    flux_raw = subprocess.run(
        [
            "flux",
            "install",
            "--components=source-controller,kustomize-controller",
            "--network-policy=false",
            "--export",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # Force imagePullPolicy: IfNotPresent so airgapped clusters use pre-loaded images
    flux_fixed = flux_raw.replace("imagePullPolicy: Always", "imagePullPolicy: IfNotPresent")
    flux_yaml_path.write_text(flux_fixed, encoding="utf-8")
    for m in re.findall(r"^\s*image:\s*(\S+)", flux_fixed, flags=re.MULTILINE):
        images.add(m.strip('"').strip("'"))

    # 2. Generate minimal Istio install manifest from manifests/istio-operator.yaml
    istio_yaml_path = BUNDLE_MANIFESTS_DIR / "istio-install.yaml"
    istio_raw = subprocess.run(
        ["istioctl", "manifest", "generate", "-f", str(MANIFESTS_DIR / "istio-operator.yaml")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    istio_ns = "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: istio-system\n---\n"
    istio_full = istio_ns + istio_raw
    istio_yaml_path.write_text(istio_full, encoding="utf-8")

    # Extract pilot image and derive matching proxyv2 image
    pilot_imgs = re.findall(r"image:\s*(docker\.io/istio/pilot:[^\s\"']+)", istio_full)
    if not pilot_imgs:
        raise RuntimeError("Could not detect istio/pilot image from istioctl manifest generate output")
    pinned_tag = yaml.safe_load((MANIFESTS_DIR / "istio-operator.yaml").read_text(encoding="utf-8"))["spec"]["tag"]
    stray = [img for img in pilot_imgs if img.split(":", 1)[1] != str(pinned_tag)]
    if stray:
        raise RuntimeError(f"istioctl generated {stray}, but manifests/istio-operator.yaml pins tag {pinned_tag}")
    for pimg in pilot_imgs:
        images.add(pimg)
        tag = pimg.split(":", 1)[1]
        images.add(f"docker.io/istio/proxyv2:{tag}")

    log.info("Prepared Flux & Istio offline manifests; required images: %s", sorted(images))
    return sorted(images)


def prepare_oci_registry_binary() -> Path:
    """Extract the static Linux/amd64 CNCF OCI registry binary into airgap-bundle/bin/registry."""
    BUNDLE_BIN_DIR.mkdir(parents=True, exist_ok=True)
    reg_bin = BUNDLE_BIN_DIR / "registry"
    if reg_bin.exists() and reg_bin.stat().st_size > 0:
        log.info("Using cached static OCI registry binary %s", reg_bin)
        return reg_bin

    import tarfile

    with tempfile.TemporaryDirectory(prefix="reg_extract_") as td:
        img_dir = Path(td) / "img"
        subprocess.run(
            [
                "skopeo",
                "--insecure-policy",
                "copy",
                "--override-os",
                "linux",
                "--override-arch",
                "amd64",
                f"docker://{OCI_REGISTRY_IMAGE}",
                f"dir:{img_dir}",
            ],
            check=True,
        )
        m = json.loads((img_dir / "manifest.json").read_text(encoding="utf-8"))
        for layer in m["layers"]:
            digest = layer["digest"].split(":", 1)[1]
            p = img_dir / digest
            try:
                with tarfile.open(p) as tf:
                    for mem in tf.getmembers():
                        if mem.name.endswith(REGISTRY_BIN_REL):
                            f = tf.extractfile(mem)
                            assert f is not None
                            reg_bin.write_bytes(f.read())
                            os.chmod(reg_bin, OWNER_EXEC)
                            log.info("Extracted static OCI registry binary -> %s", reg_bin)
                            return reg_bin
            except tarfile.TarError:
                continue
    raise RuntimeError(f"Could not find {REGISTRY_BIN_REL} inside {OCI_REGISTRY_IMAGE}")


def prepare_terraform_providers() -> Path:
    """Mirror Terraform/OpenTofu providers into airgap-bundle/terraform-plugins/ for offline init."""
    src_env = os.environ.get("NIX_TF_PROVIDERS")
    if src_env:
        src_root = Path(src_env) / "libexec" / "terraform-providers" / "registry.terraform.io"
        if src_root.exists():
            if BUNDLE_TF_PLUGINS_DIR.exists():
                subprocess.run(["chmod", "-R", "u+w", str(BUNDLE_TF_PLUGINS_DIR)], check=False)
                shutil.rmtree(BUNDLE_TF_PLUGINS_DIR)
            for reg_host in ("registry.terraform.io", "registry.opentofu.org"):
                shutil.copytree(src_root, BUNDLE_TF_PLUGINS_DIR / reg_host, symlinks=False)
            subprocess.run(["chmod", "-R", "u+w", str(BUNDLE_TF_PLUGINS_DIR)], check=False)
            log.info("Mirrored Terraform/OpenTofu providers from Nix store into %s", BUNDLE_TF_PLUGINS_DIR)
            return BUNDLE_TF_PLUGINS_DIR

    BUNDLE_TF_PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["tofu", "providers", "mirror", "-platform=linux_amd64", str(BUNDLE_TF_PLUGINS_DIR)],
        cwd=str(REPO_ROOT / "iac" / "terraform"),
        check=True,
    )
    return BUNDLE_TF_PLUGINS_DIR


def prepare_pve_base_image(ssh_priv: Path, ssh_pub: str) -> tuple[Path, str]:
    """Ensure the baked Proxmox VE base image is in the bundle; return the SSH keypair baked into it.

    An image baked by an older layout under .cache/ is moved into the bundle together with its keypair.
    """
    legacy_pve = CACHE_DIR / PVE_BASE_IMAGE
    legacy_ready = CACHE_DIR / "pve-base.v1.ready"
    bundle_pve = BUNDLE_VM_DIR / PVE_BASE_IMAGE
    bundle_pve_ready = BUNDLE_VM_DIR / "pve-base.v1.ready"
    if bundle_pve.exists() and bundle_pve_ready.exists():
        ensure_qcow2_compressed(bundle_pve)
        return ssh_priv, ssh_pub
    if not (legacy_pve.exists() and legacy_ready.exists()):
        ensure_pve_base_image(ssh_priv, ssh_pub, out_dir=BUNDLE_VM_DIR)
        return ssh_priv, ssh_pub

    log.info("Moving already-baked Proxmox base image from %s -> %s", legacy_pve, bundle_pve)
    shutil.move(str(legacy_pve), str(bundle_pve))
    shutil.copy2(str(legacy_ready), str(bundle_pve_ready))
    # Also reuse the SSH keypair that was baked into pve-base.qcow2.
    legacy_ssh = CACHE_DIR / "ssh"
    if not (legacy_ssh / "id_ed25519").exists():
        return ssh_priv, ssh_pub
    shutil.copy2(legacy_ssh / "id_ed25519", BUNDLE_SSH_DIR / "id_ed25519")
    shutil.copy2(legacy_ssh / "id_ed25519.pub", BUNDLE_SSH_DIR / "id_ed25519.pub")
    os.chmod(BUNDLE_SSH_DIR / "id_ed25519", 0o600)
    return ensure_ssh_keypair(BUNDLE_SSH_DIR)


def main() -> int:
    for d in (
        BUNDLE_DIR,
        BUNDLE_VM_DIR,
        BUNDLE_K3S_DIR,
        BUNDLE_SNAPS_DIR,
        BUNDLE_OCI_DIR,
        BUNDLE_MANIFESTS_DIR,
        BUNDLE_SSH_DIR,
        BUNDLE_BIN_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # 1. SSH keypair inside bundle
    ssh_priv, ssh_pub = ensure_ssh_keypair(BUNDLE_SSH_DIR)

    # 2. Reuse already-baked PVE base image from legacy .cache/ if present, otherwise bake it
    if "--skip-pve" not in sys.argv:
        ssh_priv, ssh_pub = prepare_pve_base_image(ssh_priv, ssh_pub)

    # 3. Guest VM base images (Fedora CoreOS, Ubuntu Core 26, and NixOS SquashFS)
    ensure_fedora_coreos_image(out_dir=BUNDLE_VM_DIR)
    ensure_ubuntu_core_image(out_dir=BUNDLE_VM_DIR)
    ensure_nixos_image(out_dir=BUNDLE_VM_DIR, rebuild="--rebuild-nixos" in sys.argv)

    # 4. Build our Connect RPC Go services OCI tarball directly into bundle
    svc_tar = BUNDLE_OCI_DIR / "mvc-time-services.tar"
    subprocess.run([sys.executable, str(SERVICES_DIR / "build_oci.py"), str(svc_tar)], check=True)

    # 5. k3s airgap binary, install script, and system images
    k3s_meta = prepare_k3s_airgap()

    # 6. MicroK8s strict snap + signed assertions + any base snap + its required container images
    mk8s_snap, _, mk8s_meta = download_snap_with_assertions("microk8s", MICROK8S_SNAP_CHANNEL, BUNDLE_SNAPS_DIR)
    base_snap, mk8s_images = inspect_microk8s_snap(mk8s_snap)
    snap_order: list[str] = []
    # core26 is already seeded on Ubuntu Core 26; bundle any other base snap (e.g. core22)
    if base_snap and base_snap != "core26":
        download_snap_with_assertions(base_snap, "latest/stable", BUNDLE_SNAPS_DIR)
        snap_order.append(base_snap)
    snap_order.append("microk8s")

    # 7. Flux & Istio offline manifests + all OCI images
    infra_images = prepare_flux_and_istio_manifests()

    all_remote_images = sorted(set(APP_OCI_IMAGES) | set(infra_images) | set(mk8s_images))
    oci_files = [svc_tar.name]
    for img in all_remote_images:
        tar_path = skopeo_pull_tar(img, BUNDLE_OCI_DIR)
        oci_files.append(tar_path.name)

    # 8. Static CNCF OCI registry binary (for gitless Flux OCIRepository) & Terraform providers
    reg_bin = prepare_oci_registry_binary()
    prepare_terraform_providers()

    checksums = {
        "k3s/k3s": _sha256_file(BUNDLE_K3S_DIR / "k3s"),
        "k3s/k3s-install.sh": _sha256_file(BUNDLE_K3S_DIR / "k3s-install.sh"),
        "k3s/k3s-airgap-images-amd64.tar.zst": _sha256_file(BUNDLE_K3S_DIR / "k3s-airgap-images-amd64.tar.zst"),
        REGISTRY_BIN_REL: _sha256_file(reg_bin),
        "manifests/flux-install.yaml": _sha256_file(BUNDLE_MANIFESTS_DIR / "flux-install.yaml"),
        "manifests/istio-install.yaml": _sha256_file(BUNDLE_MANIFESTS_DIR / "istio-install.yaml"),
    }
    for name in sorted(set(oci_files)):
        checksums[f"oci-images/{name}"] = _sha256_file(BUNDLE_OCI_DIR / name)

    manifest = {
        "bundle_dir": str(BUNDLE_DIR),
        "k3s": k3s_meta,
        "microk8s": mk8s_meta,
        "snap_install_order": snap_order,
        "oci_images": sorted(set(oci_files)),
        "remote_image_refs": all_remote_images,
        "vm_images": [
            PVE_BASE_IMAGE,
            "fedora-coreos.raw.zst",
            "ubuntu-core-26.raw.zst",
            "nixos-mvc.raw.zst",
        ],
        "registry_bin": REGISTRY_BIN_REL,
        "terraform_plugins_dir": "terraform-plugins",
        "sha256": checksums,
    }
    BUNDLE_MANIFEST_JSON.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    log.info("Airgap bundle ready in %s!", BUNDLE_DIR)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
