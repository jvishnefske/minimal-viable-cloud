#!/usr/bin/env python3
"""Build Connect RPC Go binaries and package them into a Docker/OCI image tarball
without requiring a running Docker daemon.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

IMAGE_REPO = "docker.io/library/mvc-time-services"
# Keep in step with manifests/base/*.yaml; tests/test_security_helpers.py checks they match.
IMAGE_TAG = "0.1.0"
IMAGE_REF = f"{IMAGE_REPO}:{IMAGE_TAG}"
SERVICE_IMAGE_TAR = "mvc-time-services.tar"


def run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(cwd), env=env, check=True)


def generate_proto(services_dir: Path) -> None:
    gen_dir = services_dir / "gen"
    gen_dir.mkdir(parents=True, exist_ok=True)
    proto_dir = services_dir / "proto"
    proto_files = sorted(str(p.relative_to(proto_dir)) for p in proto_dir.rglob("*.proto"))
    run(
        [
            "protoc",
            f"-I{proto_dir}",
            f"--go_out={gen_dir}",
            "--go_opt=paths=source_relative",
            f"--connect-go_out={gen_dir}",
            "--connect-go_opt=paths=source_relative",
            *proto_files,
        ],
        cwd=services_dir,
    )


def build_binaries(services_dir: Path, out_bin_dir: Path) -> list[Path]:
    out_bin_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({"CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": "amd64"})

    binaries: list[Path] = []
    for name in ("time-server", "time-interval-server", "time-interval-client"):
        target = out_bin_dir / name
        run(
            ["go", "build", "-trimpath", "-ldflags=-s -w", "-o", str(target), f"./cmd/{name}"],
            cwd=services_dir,
            env=env,
        )
        binaries.append(target)
    return binaries


def build_docker_archive(binaries: list[Path], out_tar: Path) -> Path:
    """Create a valid docker-save archive loadable by `ctr images import`."""
    layer_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_buf, mode="w") as ltar:
        for d in ("usr", "usr/local", "usr/local/bin"):
            ti = tarfile.TarInfo(name=d)
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            ti.uid = 0
            ti.gid = 0
            ti.mtime = 0
            ltar.addfile(ti)

        for bin_path in binaries:
            data = bin_path.read_bytes()
            ti = tarfile.TarInfo(name=f"usr/local/bin/{bin_path.name}")
            ti.size = len(data)
            ti.mode = 0o755
            ti.uid = 0
            ti.gid = 0
            ti.mtime = 0
            ltar.addfile(ti, io.BytesIO(data))

    layer_bytes = layer_buf.getvalue()
    layer_sha = hashlib.sha256(layer_bytes).hexdigest()
    layer_filename = f"blobs/sha256/{layer_sha}"

    config = {
        "architecture": "amd64",
        "os": "linux",
        "created": "2026-01-01T00:00:00Z",
        "config": {
            "Env": ["PATH=/usr/local/bin:/usr/bin:/bin"],
            "Entrypoint": ["/usr/local/bin/time-server"],
            "Labels": {
                "org.opencontainers.image.source": "https://github.com/jvishnefske/minimal-viable-cloud",
            },
        },
        "rootfs": {
            "type": "layers",
            "diff_ids": [f"sha256:{layer_sha}"],
        },
    }
    config_bytes = json.dumps(config, separators=(",", ":")).encode("utf-8")
    config_sha = hashlib.sha256(config_bytes).hexdigest()
    config_filename = f"{config_sha}.json"

    manifest = [
        {
            "Config": config_filename,
            "RepoTags": [IMAGE_REF],
            "Layers": [layer_filename],
        }
    ]
    manifest_bytes = json.dumps(manifest, separators=(",", ":")).encode("utf-8")

    out_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_tar, mode="w") as otar:
        for name, payload in (
            (layer_filename, layer_bytes),
            (config_filename, config_bytes),
            ("manifest.json", manifest_bytes),
        ):
            ti = tarfile.TarInfo(name=name)
            ti.size = len(payload)
            ti.mode = 0o644
            ti.mtime = 0
            otar.addfile(ti, io.BytesIO(payload))

    print(f"Built OCI image archive {out_tar} ({out_tar.stat().st_size / (1024 * 1024):.1f} MiB) -> {IMAGE_REF}")
    return out_tar


def read_docker_archive_repo_tags(tar_path: Path) -> set[str]:
    """Return every RepoTags entry declared in a docker-save archive's manifest.json."""
    with tarfile.open(tar_path, mode="r") as tf:
        try:
            member = tf.extractfile("manifest.json")
        except KeyError as exc:
            raise ValueError(f"OCI archive {tar_path} is missing manifest.json") from exc
        if member is None:
            raise ValueError(f"OCI archive {tar_path} has unreadable manifest.json")
        manifest = json.loads(member.read().decode("utf-8"))
    if not isinstance(manifest, list):
        raise ValueError(f"OCI archive {tar_path} manifest.json is not a list")
    tags: set[str] = set()
    for entry in manifest:
        if isinstance(entry, dict):
            for tag in entry.get("RepoTags") or []:
                if isinstance(tag, str):
                    tags.add(tag)
    return tags


def build_service_image_tar(
    out_tar: Path,
    *,
    services_dir: Path | None = None,
    bin_dir: Path | None = None,
    regen_proto: bool = False,
) -> Path:
    """Compile the Connect RPC Go binaries and package them into a docker-save tar tagged with IMAGE_REF."""
    svc_dir = services_dir or Path(__file__).resolve().parent
    out_bin = bin_dir or (svc_dir.parent / ".cache" / "bin")
    gen_files = list((svc_dir / "gen").rglob("*.go"))
    if regen_proto or not gen_files:
        generate_proto(svc_dir)
    binaries = build_binaries(svc_dir, out_bin)
    return build_docker_archive(binaries, out_tar)


def confine_output(requested: str, allowed_bases: list[str]) -> Path:
    """Resolve a user-supplied output path and require a `.tar` file inside one of allowed_bases."""
    real = os.path.realpath(requested)
    if not real.endswith(".tar"):
        raise ValueError(f"output {requested} must be a .tar file")
    for base in allowed_bases:
        real_base = os.path.realpath(base)
        if os.path.commonpath([real_base, real]) == real_base and real != real_base:
            return Path(real)
    raise ValueError(f"output {requested} must be inside one of: {', '.join(allowed_bases)}")


def allowed_output_bases(repo_root: Path) -> list[str]:
    """Where the image archive may be written: this repository, the airgap bundle, or the working directory."""
    bases = [str(repo_root), os.getcwd()]
    bundle_dir = os.environ.get("MVC_BUNDLE_DIR")
    if bundle_dir:
        bases.append(bundle_dir)
    return bases


def main() -> int:
    services_dir = Path(__file__).resolve().parent
    repo_root = services_dir.parent
    args = [a for a in sys.argv[1:] if a != "--regen-proto"]
    regen_proto = "--regen-proto" in sys.argv[1:]
    if args:
        try:
            out_tar = confine_output(args[0], allowed_output_bases(repo_root))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        out_tar = repo_root / ".cache" / "mvc-time-services.tar"
    out_bin = repo_root / ".cache" / "bin"
    build_service_image_tar(out_tar, services_dir=services_dir, bin_dir=out_bin, regen_proto=regen_proto)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
