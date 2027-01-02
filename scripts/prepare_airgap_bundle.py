#!/usr/bin/env python3
"""Prepare the single self-contained airgap bundle folder (`airgap-bundle/`).

Run this script ONCE while online. Afterward, `pytest` runs completely airgapped
using ONLY files inside `airgap-bundle/` (with QEMU `restrict=on` blocking all
external internet access from Proxmox VE, Fedora CoreOS, and Ubuntu Core).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("prepare_airgap")

# Bundle files are only ever read by this user (streamed to Proxmox over SSH), so executables are owner-only.
OWNER_EXEC = 0o700
REGISTRY_BIN_REL = "bin/registry"
MICROK8S_SNAP = "microk8s"
SNAP_API = "https://api.snapcraft.io/v2"

# upstream-manifests/ holds release manifests pinned in ci/manifests.lock for offline checkouts. It is
# kept apart from manifests/, whose every *.yaml the USB installer stages for k3s auto-deploy.
UPSTREAM_MANIFESTS_SUBDIR = "upstream-manifests"
BUNDLE_SUBDIRS = ("vm-images", "k3s", "snaps", "oci-images", "manifests", UPSTREAM_MANIFESTS_SUBDIR, "ssh", "bin")
CHECKSUM_DIRS = ("k3s", "bin", "manifests", UPSTREAM_MANIFESTS_SUBDIR, "oci-images")
CHECKSUM_EXCLUDES = frozenset({"version.txt"})
VM_IMAGE_SUFFIXES = (".qcow2", ".raw.zst")
MICROK8S_REQUIRED_IMAGES = ("pause", "coredns", "calico")

_MK8S_INSPECT_PATHS = (
    "default-args/containerd-template.toml",
    "addons/core/addons/dns/coredns.yaml",
    "upgrade-scripts/000-switch-to-calico/resources/calico.yaml",
)
_IMAGE_REF_PATTERNS = (
    re.compile(r'image:\s*["\']?([a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)["\']?'),
    re.compile(r'sandbox_image\s*=\s*["\']([a-zA-Z0-9._/-]+:[a-zA-Z0-9._-]+)["\']'),
)


def _harness() -> tuple[Any, Any]:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from harness import config, images

    return config, images


def _upstream_manifests() -> Any:
    _harness()
    from harness import upstream_manifests

    return upstream_manifests


def _infra_artifact() -> Any:
    """The Istio renderer shared with Flux (src/ layout; this script also runs outside pytest)."""
    src = str(REPO_ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from minimal_viable_cloud import infra_artifact

    return infra_artifact


def _sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _list_files(directory: Path, *, exclude: frozenset[str] = frozenset()) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        p for p in directory.iterdir() if p.is_file() and not p.name.endswith(".part") and p.name not in exclude
    )


def _safe_tar_name(image_ref: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", image_ref) + ".tar"


def _normalize_image_ref(ref: str) -> str:
    """Ensure image reference has an explicit registry prefix for containerd/skopeo consistency."""
    ref = ref.strip().strip("\"'")
    if "/" not in ref:
        return f"docker.io/library/{ref}"
    first = ref.split("/", 1)[0]
    return f"docker.io/{ref}" if "." not in first and ":" not in first and first != "localhost" else ref


def _skopeo_copy(src: str, dst: str) -> None:
    subprocess.run(
        ["skopeo", "--insecure-policy", "copy", "--override-os", "linux", "--override-arch", "amd64", src, dst],
        check=True,
    )


def _fetch_artifacts(items: Sequence[tuple[str, Path, bool]]) -> None:
    """Download a table of `(url, dest, executable)` bundle artifacts via the shared downloader."""
    _, img = _harness()
    for url, dest, executable in items:
        img.download_file(url, dest)
        if executable:
            os.chmod(dest, OWNER_EXEC)


def skopeo_pull_tar(image_ref: str, out_dir: Path) -> Path:
    """Download a remote linux/amd64 container image into a docker-archive tarball via skopeo."""
    norm = _normalize_image_ref(image_ref)
    dest = out_dir / _safe_tar_name(norm)
    if dest.exists() and dest.stat().st_size > 0:
        log.info("Using cached OCI tarball %s", dest.name)
        return dest
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tar.part")
    tmp.unlink(missing_ok=True)
    log.info("Pulling OCI image %s -> %s", norm, dest.name)
    _skopeo_copy(f"docker://{norm}", f"docker-archive:{tmp}:{norm}")
    tmp.rename(dest)
    return dest


def prepare_k3s_airgap(k3s_dir: Path) -> None:
    """Download k3s binary, airgap image tarball, install script, and record version.txt."""
    cfg, _ = _harness()
    k3s_dir.mkdir(parents=True, exist_ok=True)
    ver_file = k3s_dir / "version.txt"
    required = ("k3s", "k3s-install.sh", "k3s-airgap-images-amd64.tar.zst", "version.txt")
    if all((k3s_dir / name).exists() for name in required):
        log.info("Using cached k3s airgap bundle (%s)", ver_file.read_text(encoding="utf-8").strip())
        return

    tag = os.environ.get("MVC_K3S_VERSION", "").strip()
    if not tag:
        rel = requests.get(cfg.K3S_RELEASE_API, timeout=30)
        rel.raise_for_status()
        tag = rel.json()["tag_name"]

    base = f"https://github.com/k3s-io/k3s/releases/download/{urllib.parse.quote(tag, safe='')}"
    _fetch_artifacts(
        (
            (f"{base}/k3s", k3s_dir / "k3s", True),
            (f"{base}/k3s-airgap-images-amd64.tar.zst", k3s_dir / "k3s-airgap-images-amd64.tar.zst", False),
            (cfg.K3S_INSTALL_SCRIPT_URL, k3s_dir / "k3s-install.sh", True),
        )
    )
    ver_file.write_text(f"{tag}\n", encoding="utf-8")
    log.info("Prepared k3s %s airgap artifacts in %s", tag, k3s_dir)


def _snap_get(endpoint: str, *, assertion: bool = True) -> requests.Response:
    headers = {"Snap-Device-Series": "16"}
    if assertion:
        headers["Accept"] = "application/x.ubuntu.assertion"
    resp = requests.get(f"{SNAP_API}/{endpoint}", headers=headers, timeout=30)
    resp.raise_for_status()
    return resp


def download_snap_with_assertions(snap_name: str, channel: str, out_dir: Path) -> Path:
    """Download a snap binary and its full signed assertion chain (account-key + snap-declaration + snap-revision)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    snap_path, assert_path, meta_path = (
        out_dir / f"{snap_name}.snap",
        out_dir / f"{snap_name}.assert",
        out_dir / f"{snap_name}.meta.json",
    )
    if snap_path.exists() and assert_path.exists() and meta_path.exists():
        log.info("Using cached snap %s (%s)", snap_name, channel)
        return snap_path

    log.info("Fetching Snap Store metadata for %s (%s)...", snap_name, channel)
    data = _snap_get(f"snaps/info/{snap_name}", assertion=False).json()
    snap_id = data["snap-id"]
    channels = (channel, channel.removeprefix("latest/"))
    entry = next(
        (
            c
            for c in data.get("channel-map", [])
            if c["channel"]["architecture"] == "amd64" and c["channel"]["name"] in channels
        ),
        None,
    )
    if entry is None:
        raise RuntimeError(f"Could not find snap {snap_name} channel {channel} for amd64")

    sha_b64 = base64.urlsafe_b64encode(bytes.fromhex(entry["download"]["sha3-384"])).rstrip(b"=").decode("ascii")
    _fetch_artifacts(((entry["download"]["url"], snap_path, False),))

    rev_txt = _snap_get(f"assertions/snap-revision/{sha_b64}").text
    decl_txt = _snap_get(f"assertions/snap-declaration/16/{snap_id}").text
    key_ids = dict.fromkeys(
        line.split(":", 1)[1].strip()
        for txt in (decl_txt, rev_txt)
        for line in txt.splitlines()
        if line.startswith("sign-key-sha3-384:")
    )
    # Order: account-key(s) first, then snap-declaration, then snap-revision.
    assertions = [
        *(_snap_get(f"assertions/account-key/{k}").text.strip() for k in key_ids),
        decl_txt.strip(),
        rev_txt.strip(),
    ]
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
    return snap_path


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
        sq_dir = Path(td) / "sq"
        snap_yaml = subprocess.run(
            ["unsquashfs", "-cat", str(snap_path), "meta/snap.yaml"], capture_output=True, text=True, check=True
        ).stdout
        base_snap = (yaml.safe_load(snap_yaml) or {}).get("base")
        subprocess.run(
            ["unsquashfs", "-f", "-d", str(sq_dir), str(snap_path), *_MK8S_INSPECT_PATHS],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        sorted_images = sorted(
            {
                ref
                for p in sq_dir.rglob("*")
                if p.is_file()
                for ref in find_image_refs(p.read_text(encoding="utf-8", errors="ignore"))
            }
        )
        missing = missing_microk8s_images(sorted_images)
        if missing:
            raise RuntimeError(
                f"MicroK8s snap {snap_path} missing expected {missing} image reference(s); discovered={sorted_images}"
            )
        log.info("MicroK8s base=%s images=%s", base_snap, sorted_images)
        return base_snap, sorted_images


def extract_manifest_images(manifests_dir: Path, *, pinned_istio_tag: str | None = None) -> list[str]:
    """Extract required Flux and Istio container image refs from exported manifests on disk."""
    images: set[str] = set()
    flux_path = manifests_dir / "flux-install.yaml"
    if flux_path.is_file():
        flux_text = flux_path.read_text(encoding="utf-8")
        images |= {m.strip("\"'") for m in re.findall(r"^\s*image:\s*(\S+)", flux_text, flags=re.MULTILINE)}

    istio_path = manifests_dir / "istio-install.yaml"
    if istio_path.is_file():
        # Ambient: pilot (istiod), install-cni and ztunnel are rendered; proxyv2 (gateway and
        # waypoint) only appears inside injection templates, so it is added by tag.
        rendered = _infra_artifact().istio_images(istio_path.read_text(encoding="utf-8"))
        if pinned_istio_tag is not None:
            if "pilot" not in rendered:
                raise RuntimeError("Could not detect istio/pilot image from istioctl manifest generate output")
            stray = sorted(f"{n}:{t}" for n, tags in rendered.items() for t in tags if t != str(pinned_istio_tag))
            if stray:
                raise RuntimeError(
                    f"istioctl generated {stray}, but manifests/istio-operator.yaml pins tag {pinned_istio_tag}"
                )
        for name, tags in rendered.items():
            images |= {f"docker.io/istio/{name}:{tag}" for tag in tags}
        images |= {f"docker.io/istio/proxyv2:{tag}" for tag in rendered.get("pilot", ())}
    return sorted(images)


def prepare_flux_and_istio_manifests(manifests_dir: Path, *, upstream_dir: Path | None = None) -> list[str]:
    """Export Flux and Istio installation manifests and return all required container image refs."""
    cfg, _ = _harness()
    manifests_dir.mkdir(parents=True, exist_ok=True)
    istio_op = cfg.MANIFESTS_DIR / "istio-operator.yaml"
    infra = _infra_artifact()
    pinned_tag = str(yaml.safe_load(istio_op.read_text(encoding="utf-8"))["spec"]["tag"])

    def _istio_install(raw: str) -> str:
        # USB k3s auto-deploy: one file with namespace + Istio and Gateway API CRDs, then istiod/CNI/ztunnel.
        crds, rest = infra.split_istio_manifest(raw, pinned_tag=pinned_tag)
        return yaml.safe_dump_all([*crds, *infra.gateway_api_crds(source_dir=upstream_dir), *rest], sort_keys=False)

    exports = (
        (
            "flux-install.yaml",
            [
                "flux",
                "install",
                "--components=source-controller,kustomize-controller",
                "--network-policy=false",
                "--export",
            ],
            lambda s: s.replace("imagePullPolicy: Always", "imagePullPolicy: IfNotPresent"),
        ),
        # istio-install.yaml feeds the USB image (NixOS k3s auto-deploy) and the image list;
        # Proxmox guests get Istio from Flux (infra_artifact, per-OS platform) instead.
        ("istio-install.yaml", infra.istioctl_generate_cmd("istioctl", istio_op, "k3s"), _istio_install),
    )
    for filename, cmd, transform in exports:
        raw = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        (manifests_dir / filename).write_text(transform(raw), encoding="utf-8")

    images = extract_manifest_images(manifests_dir, pinned_istio_tag=pinned_tag)
    log.info("Prepared Flux & Istio offline manifests; required images: %s", images)
    return images


def prepare_upstream_manifests(out_dir: Path, *, lock: Path | None = None, opener: Any = None) -> list[Path]:
    """Download the release manifests pinned in ci/manifests.lock into `out_dir`, sha256-verified.

    An offline checkout restores them with
    `python -m harness.upstream_manifests fetch --offline`.
    """
    um = _upstream_manifests()
    kwargs = {} if opener is None else {"opener": opener}
    pins = um.load_manifest_lock(lock or um.LOCK_FILE).values()
    return [um.fetch_to(pin, out_dir / pin.asset, **kwargs) for pin in pins]


def _extract_tar_member(tar_path: Path, suffix: str) -> bytes | None:
    try:
        with tarfile.open(tar_path) as tf:
            for mem in tf.getmembers():
                if mem.name.endswith(suffix) and (handle := tf.extractfile(mem)) is not None:
                    return handle.read()
    except tarfile.TarError:
        return None
    return None


def prepare_oci_registry_binary(bin_dir: Path) -> Path:
    """Extract the static Linux/amd64 CNCF OCI registry binary into airgap-bundle/bin/registry."""
    cfg, _ = _harness()
    bin_dir.mkdir(parents=True, exist_ok=True)
    reg_bin = bin_dir / "registry"
    if reg_bin.exists() and reg_bin.stat().st_size > 0:
        log.info("Using cached static OCI registry binary %s", reg_bin)
        return reg_bin

    with tempfile.TemporaryDirectory(prefix="reg_extract_") as td:
        img_dir = Path(td) / "img"
        _skopeo_copy(f"docker://{cfg.OCI_REGISTRY_IMAGE}", f"dir:{img_dir}")
        manifest = json.loads((img_dir / "manifest.json").read_text(encoding="utf-8"))
        for layer in manifest["layers"]:
            if (
                payload := _extract_tar_member(img_dir / layer["digest"].split(":", 1)[1], REGISTRY_BIN_REL)
            ) is not None:
                reg_bin.write_bytes(payload)
                os.chmod(reg_bin, OWNER_EXEC)
                log.info("Extracted static OCI registry binary -> %s", reg_bin)
                return reg_bin
    raise RuntimeError(f"Could not find {REGISTRY_BIN_REL} inside {cfg.OCI_REGISTRY_IMAGE}")


def prepare_terraform_providers(tf_plugins_dir: Path) -> None:
    """Mirror Terraform/OpenTofu providers into airgap-bundle/terraform-plugins/ for offline init."""
    src_env = os.environ.get("NIX_TF_PROVIDERS")
    src_root = Path(src_env) / "libexec/terraform-providers/registry.terraform.io" if src_env else None
    if src_root and src_root.exists():
        if tf_plugins_dir.exists():
            subprocess.run(["chmod", "-R", "u+w", str(tf_plugins_dir)], check=False)
            shutil.rmtree(tf_plugins_dir)
        for host in ("registry.terraform.io", "registry.opentofu.org"):
            shutil.copytree(src_root, tf_plugins_dir / host, symlinks=False)
        subprocess.run(["chmod", "-R", "u+w", str(tf_plugins_dir)], check=False)
        log.info("Mirrored Terraform/OpenTofu providers from Nix store into %s", tf_plugins_dir)
        return
    tf_plugins_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["tofu", "providers", "mirror", "-platform=linux_amd64", str(tf_plugins_dir)],
        cwd=str(REPO_ROOT / "iac/terraform"),
        check=True,
    )


def discover_remote_image_refs(bundle_dir: Path) -> list[str]:
    """Derive remote container image refs from config, exported manifests, and microk8s.snap on disk."""
    cfg, _ = _harness()
    refs = set(cfg.APP_OCI_IMAGES) | set(extract_manifest_images(bundle_dir / "manifests"))
    mk8s_snap = bundle_dir / "snaps" / f"{MICROK8S_SNAP}.snap"
    if mk8s_snap.is_file():
        refs |= set(inspect_microk8s_snap(mk8s_snap)[1])
    return sorted(refs)


def build_manifest(bundle_dir: Path, *, remote_image_refs: Sequence[str] = ()) -> dict[str, Any]:
    """Build the airgap bundle manifest dict by scanning bundle_dir on disk."""
    k3s_ver = bundle_dir / "k3s" / "version.txt"
    mk8s_meta = bundle_dir / "snaps" / f"{MICROK8S_SNAP}.meta.json"
    stems = [p.stem for p in _list_files(bundle_dir / "snaps") if p.suffix == ".snap"]
    return {
        "bundle_dir": str(bundle_dir),
        "k3s": {"version": k3s_ver.read_text(encoding="utf-8").strip()} if k3s_ver.is_file() else {},
        "microk8s": json.loads(mk8s_meta.read_text(encoding="utf-8")) if mk8s_meta.is_file() else {},
        "snap_install_order": [s for s in stems if s != MICROK8S_SNAP]
        + ([MICROK8S_SNAP] if MICROK8S_SNAP in stems else []),
        "oci_images": [p.name for p in _list_files(bundle_dir / "oci-images")],
        "remote_image_refs": sorted(set(remote_image_refs)),
        "vm_images": [
            p.name
            for p in _list_files(bundle_dir / "vm-images")
            if p.name.endswith(VM_IMAGE_SUFFIXES) and ".building." not in p.name
        ],
        "registry_bin": REGISTRY_BIN_REL,
        "terraform_plugins_dir": "terraform-plugins",
        "sha256": {
            f"{sub}/{p.name}": _sha256_file(p)
            for sub in CHECKSUM_DIRS
            for p in _list_files(bundle_dir / sub, exclude=CHECKSUM_EXCLUDES)
        },
    }


def _prepare_bundle(bundle_dir: Path, *, skip_pve: bool, rebuild_nixos: bool) -> list[str]:
    cfg, img = _harness()
    for sub in BUNDLE_SUBDIRS:
        (bundle_dir / sub).mkdir(parents=True, exist_ok=True)
    vm_dir, oci_dir, snaps_dir = bundle_dir / "vm-images", bundle_dir / "oci-images", bundle_dir / "snaps"

    ssh_priv, ssh_pub = img.ensure_ssh_keypair(bundle_dir / "ssh")
    if not skip_pve:
        img.ensure_pve_base_image(ssh_priv, ssh_pub, out_dir=vm_dir)
    img.ensure_fedora_coreos_image(out_dir=vm_dir)
    img.ensure_ubuntu_core_image(out_dir=vm_dir)
    img.ensure_nixos_image(out_dir=vm_dir, rebuild=rebuild_nixos)

    subprocess.run(
        [sys.executable, str(cfg.SERVICES_DIR / "build_oci.py"), str(oci_dir / "mvc-time-services.tar")], check=True
    )
    prepare_k3s_airgap(bundle_dir / "k3s")

    mk8s_snap = download_snap_with_assertions(MICROK8S_SNAP, cfg.MICROK8S_SNAP_CHANNEL, snaps_dir)
    base_snap, mk8s_images = inspect_microk8s_snap(mk8s_snap)
    if base_snap and base_snap != "core26":
        download_snap_with_assertions(base_snap, "latest/stable", snaps_dir)

    upstream_dir = bundle_dir / UPSTREAM_MANIFESTS_SUBDIR
    prepare_upstream_manifests(upstream_dir)
    infra_images = prepare_flux_and_istio_manifests(bundle_dir / "manifests", upstream_dir=upstream_dir)
    all_remote_images = sorted(set(cfg.APP_OCI_IMAGES) | set(infra_images) | set(mk8s_images))
    for ref in all_remote_images:
        skopeo_pull_tar(ref, oci_dir)

    prepare_oci_registry_binary(bundle_dir / "bin")
    prepare_terraform_providers(bundle_dir / "terraform-plugins")
    return all_remote_images


USB_SUBDIRS = ("k3s", "manifests", "oci-images", "oci")


def _copy_usb_subdir(src_sub: Path, dst_sub: Path, sub: str, sha256_map: dict[str, str]) -> None:
    dst_sub.mkdir(parents=True, exist_ok=True)
    for item in sorted(src_sub.rglob("*")):
        if not item.is_file() or item.name.endswith(".part"):
            continue
        rel_in_sub = item.relative_to(src_sub)
        target_file = dst_sub / rel_in_sub
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target_file)
        if sub == "k3s" and item.name in CHECKSUM_EXCLUDES:
            continue
        sha256_map[f"{sub}/{rel_in_sub.as_posix()}"] = _sha256_file(target_file)


def export_usb_bundle(bundle_dir: Path, usb_target: Path) -> Path:
    """Copy the minimal USB airgap subset from `bundle_dir` to `usb_target` with a fresh SHA-256 manifest.

    Excludes Proxmox VM images, MicroK8s snaps, Terraform providers, and SSH keys so the USB
    airgap partition only holds k3s, manifests, container images, and optional OCI Flux artifacts.
    """
    dest = usb_target if usb_target.name == "airgap" else (usb_target / "airgap")
    dest.mkdir(parents=True, exist_ok=True)
    sha256_map: dict[str, str] = {}

    for sub in USB_SUBDIRS:
        src_sub = bundle_dir / sub
        if src_sub.is_dir():
            _copy_usb_subdir(src_sub, dest / sub, sub, sha256_map)

    k3s_ver = dest / "k3s" / "version.txt"
    usb_manifest = {
        "bundle_dir": str(dest),
        "k3s": {"version": k3s_ver.read_text(encoding="utf-8").strip()} if k3s_ver.is_file() else {},
        "oci_images": [p.name for p in _list_files(dest / "oci-images")],
        "oci_artifacts": sorted(p.name for p in (dest / "oci").iterdir()) if (dest / "oci").is_dir() else [],
        "sha256": sha256_map,
    }
    manifest_path = dest / "bundle-manifest.json"
    manifest_path.write_text(json.dumps(usb_manifest, indent=2) + "\n", encoding="utf-8")
    log.info("Exported USB airgap bundle (%d verified files) -> %s", len(sha256_map), dest)
    return manifest_path


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="Prepare the airgap bundle or regenerate its manifest.")
    parser.add_argument("--skip-pve", action="store_true", help="Skip baking/checking pve-base.qcow2")
    parser.add_argument("--rebuild-nixos", action="store_true", help="Force rebuilding nixos-mvc.raw.zst")
    parser.add_argument("--manifest-only", action="store_true", help="Regenerate bundle-manifest.json from disk only")
    parser.add_argument("--bundle-dir", type=Path, default=None, help="Override bundle directory")
    parser.add_argument("--manifest-out", type=Path, default=None, help="Override manifest JSON output path")
    parser.add_argument(
        "--usb",
        type=Path,
        default=None,
        help="Export only the USB-needed airgap subset + bundle-manifest.json to a mount point or directory",
    )
    args = parser.parse_args(argv)

    cfg, _ = _harness()
    bundle_dir = args.bundle_dir or cfg.BUNDLE_DIR
    if args.usb is not None:
        export_usb_bundle(bundle_dir, args.usb)
    else:
        manifest_out = args.manifest_out or (bundle_dir / "bundle-manifest.json")
        refs = (
            discover_remote_image_refs(bundle_dir)
            if args.manifest_only
            else _prepare_bundle(bundle_dir, skip_pve=args.skip_pve, rebuild_nixos=args.rebuild_nixos)
        )
        manifest_out.write_text(
            json.dumps(build_manifest(bundle_dir, remote_image_refs=refs), indent=2) + "\n", encoding="utf-8"
        )
        log.info("Airgap bundle manifest ready -> %s", manifest_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
