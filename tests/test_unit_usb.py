"""Fast offline unit tests for MVC USB config parser/renderer and airgap verifier/OCI server."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from minimal_viable_cloud import usb_airgap, usb_config

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _allow_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Permit the per-test temp dir as a base for CLI-supplied paths (production bases are USB-image dirs)."""
    monkeypatch.setattr(usb_airgap, "ALLOWED_BASES", (*usb_airgap.ALLOWED_BASES, str(tmp_path)))
    monkeypatch.setattr(usb_config, "ALLOWED_BASES", (*usb_config.ALLOWED_BASES, str(tmp_path)))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_oci_layout(repo_dir: Path, *, tag: str = "v0.1.0", layer_bytes: bytes = b"manifest-layer") -> tuple[str, str]:
    blobs = repo_dir / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    layer_hex = _sha256_bytes(layer_bytes)
    (blobs / layer_hex).write_bytes(layer_bytes)

    config_bytes = json.dumps({"architecture": "amd64", "os": "linux"}).encode("utf-8")
    config_hex = _sha256_bytes(config_bytes)
    (blobs / config_hex).write_bytes(config_bytes)

    manifest_obj = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.cncf.flux.config.v1+json",
            "digest": f"sha256:{config_hex}",
            "size": len(config_bytes),
        },
        "layers": [
            {
                "mediaType": "application/vnd.cncf.flux.content.v1.tar+gzip",
                "digest": f"sha256:{layer_hex}",
                "size": len(layer_bytes),
            }
        ],
    }
    manifest_bytes = json.dumps(manifest_obj).encode("utf-8")
    manifest_hex = _sha256_bytes(manifest_bytes)
    (blobs / manifest_hex).write_bytes(manifest_bytes)

    (repo_dir / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}\n', encoding="utf-8")
    index_obj = {
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": f"sha256:{manifest_hex}",
                "size": len(manifest_bytes),
                "annotations": {"org.opencontainers.image.ref.name": tag},
            }
        ],
    }
    (repo_dir / "index.json").write_text(json.dumps(index_obj, indent=2) + "\n", encoding="utf-8")
    return f"sha256:{manifest_hex}", f"sha256:{layer_hex}"


def test_default_mvc_env_parses_and_renders_valid_yaml() -> None:
    cfg = usb_config.parse_mvc_env(usb_config.DEFAULT_MVC_ENV)
    assert cfg.flux_oci_url == "oci://ghcr.io/jvishnefske/minimal-viable-cloud/mvc-app"
    assert cfg.flux_tag == "v0.1.0"
    assert cfg.flux_digest is None
    assert cfg.flux_verify == "ignore"
    assert cfg.flux_insecure is False
    assert cfg.hostname == "mvc-node"
    assert cfg.server_role == "init"
    assert cfg.server_count == 1
    assert cfg.warnings == ()

    k3s_cfg = yaml.safe_load(usb_config.render_k3s_config(cfg))
    assert k3s_cfg["node-name"] == "mvc-node"
    assert "cluster-init" not in k3s_cfg

    docs = list(yaml.safe_load_all(usb_config.render_flux_manifests(cfg)))
    assert [d["kind"] for d in docs] == ["Namespace", "OCIRepository", "Kustomization"]
    assert docs[1]["spec"]["url"] == "oci://ghcr.io/jvishnefske/minimal-viable-cloud/mvc-app"
    assert docs[1]["spec"]["ref"] == {"tag": "v0.1.0"}
    assert "insecure" not in docs[1]["spec"]
    assert "verify" not in docs[1]["spec"]


def test_parse_mvc_env_supports_crlf_bom_cosign_digest_and_ssh_key_file(tmp_path: Path) -> None:
    digest = "sha256:" + "a" * 64
    key_line = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyDataForUnitTestingOnly12345 user@lab"
    (tmp_path / "keys.pub").write_text(f"# comment\n{key_line}\n", encoding="utf-8")
    (tmp_path / "token.txt").write_text("super-secret-cluster-token\n", encoding="utf-8")

    raw = (
        "\ufeff"
        'FLUX_OCI_URL="oci://ghcr.io/jvishnefske/homelab-flux/prod"\r\n'
        f"FLUX_OCI_DIGEST={digest}\r\n"
        "FLUX_OCI_VERIFY=cosign\r\n"
        "FLUX_COSIGN_IDENTITY=https://github.com/jvishnefske/homelab-flux/.github/workflows/ci.yml@refs/heads/main\r\n"
        "FLUX_COSIGN_ISSUER=https://token.actions.githubusercontent.com\r\n"
        "FLUX_INTERVAL=5m\r\n"
        "FLUX_PATH=./clusters/prod\r\n"
        "HOSTNAME=prod-node-2\r\n"
        "SERVER_ROLE=join\r\n"
        "SERVER_COUNT=3\r\n"
        "K3S_SERVER_URL=https://10.20.0.11:6443\r\n"
        "K3S_TOKEN_FILE=token.txt\r\n"
        "SSH_AUTHORIZED_KEY_FILE=keys.pub\r\n"
    )
    cfg = usb_config.parse_mvc_env(raw, config_dir=tmp_path)
    assert cfg.flux_digest == digest
    assert cfg.flux_tag is None
    assert cfg.flux_verify == "cosign"
    assert cfg.server_role == "join"
    assert cfg.k3s_server_url == "https://10.20.0.11:6443"
    assert cfg.k3s_token_file == tmp_path / "token.txt"
    assert cfg.ssh_authorized_keys == (key_line,)

    k3s_cfg = yaml.safe_load(usb_config.render_k3s_config(cfg))
    assert k3s_cfg["server"] == "https://10.20.0.11:6443"

    docs = list(yaml.safe_load_all(usb_config.render_flux_manifests(cfg, local_registry_ip="10.20.0.12")))
    assert [d["kind"] for d in docs] == ["Namespace", "Service", "Endpoints", "OCIRepository", "Kustomization"]
    oci_spec = docs[3]["spec"]
    assert oci_spec["ref"] == {"digest": digest}
    assert oci_spec["verify"]["provider"] == "cosign"
    assert oci_spec["verify"]["matchOIDCIdentity"][0]["issuer"] == "https://token.actions.githubusercontent.com"


def test_parse_mvc_env_2_server_warning_and_local_registry_auto_insecure() -> None:
    cfg = usb_config.parse_mvc_env(
        "FLUX_OCI_URL=oci://mvc-airgap-registry.flux-system.svc:5000/mvc-app:v1\nSERVER_COUNT=2\n"
    )
    assert cfg.flux_insecure is True
    assert len(cfg.warnings) == 1
    assert "NO etcd quorum" in cfg.warnings[0]

    ha_init = usb_config.parse_mvc_env("FLUX_OCI_URL=oci://localhost:5000/app\nSERVER_ROLE=init\nSERVER_COUNT=3\n")
    assert ha_init.flux_tag == "latest"
    assert ha_init.flux_insecure is True
    assert yaml.safe_load(usb_config.render_k3s_config(ha_init))["cluster-init"] is True


@pytest.mark.parametrize(
    ("env_text", "err_match"),
    [
        ("", "FLUX_OCI_URL is required"),
        ("FLUX_OCI_URL=https://ghcr.io/a/b:v1\n", "must start with 'oci://'"),
        ("FLUX_OCI_URL=oci://ghcr.io\n", "must include registry and repository"),
        (
            "FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nFLUX_OCI_TAG=v2\nFLUX_OCI_DIGEST=sha256:" + "0" * 64 + "\n",
            "mutually exclusive",
        ),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b@sha256:nothex\n", "OCI digest"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nUNKNOWN_KEY=1\n", "unknown configuration key"),
        ("NOT_AN_ENV_LINE\n", "expected KEY=VALUE"),
        ("=value\n", "empty key"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nFLUX_OCI_VERIFY=cosign\n", "requires both FLUX_COSIGN_IDENTITY"),
        (
            "FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nFLUX_OCI_VERIFY=cosign\nFLUX_COSIGN_IDENTITY=me\nFLUX_COSIGN_ISSUER=http://bad\n",
            "must start with 'https://'",
        ),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nFLUX_OCI_INSECURE=maybe\n", "must be a boolean"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nFLUX_INTERVAL=forever\n", "FLUX_INTERVAL"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nFLUX_PATH=../escape\n", "FLUX_PATH"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nHOSTNAME=Bad_Host\n", "HOSTNAME"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSERVER_ROLE=leader\n", "SERVER_ROLE"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSERVER_COUNT=0\n", "SERVER_COUNT"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSERVER_ROLE=join\n", "requires K3S_SERVER_URL"),
        (
            "FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSERVER_ROLE=agent\nK3S_SERVER_URL=https://10.0.0.1:6443\n",
            "requires K3S_TOKEN_FILE",
        ),
        (
            "FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSERVER_ROLE=join\nK3S_SERVER_URL=http://10.0.0.1:6443\nK3S_TOKEN_FILE=tok\n",
            "https://",
        ),
        (
            "FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSERVER_ROLE=join\nK3S_SERVER_URL=https://10.0.0.1:6443\nK3S_TOKEN_FILE=../tok\n",
            "must not contain '..'",
        ),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nSSH_AUTHORIZED_KEY=not-a-key\n", "OpenSSH public key"),
        ("FLUX_OCI_URL=oci://ghcr.io/a/b:v1\nAIRGAP_REGISTRY_PORT=80\n", "between 1024 and 65535"),
    ],
)
def test_parse_mvc_env_rejects_invalid_configs(env_text: str, err_match: str) -> None:
    with pytest.raises(usb_config.UsbConfigError, match=err_match):
        usb_config.parse_mvc_env(env_text)


def test_usb_config_cli_validate_apply_and_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / "mvc.env"
    env_file.write_text(
        "FLUX_OCI_URL=oci://ghcr.io/example/custom-app:v2.3.4\n"
        "HOSTNAME=edge-1\n"
        "SSH_AUTHORIZED_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyDataForUnitTestingOnly12345 edge@lab\n",
        encoding="utf-8",
    )
    assert usb_config.main(["validate", str(env_file)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["flux_oci_url"] == "oci://ghcr.io/example/custom-app"
    assert out["flux_tag"] == "v2.3.4"

    out_dir = tmp_path / "out"
    rc = usb_config.main(
        [
            "apply",
            str(env_file),
            "--k3s-config",
            str(out_dir / "config.yaml"),
            "--k3s-role-env",
            str(out_dir / "runtime.env"),
            "--token-out",
            str(out_dir / "token"),
            "--ssh-keys-out",
            str(out_dir / "authorized_keys"),
            "--flux-manifest-out",
            str(out_dir / "flux.yaml"),
            "--status-out",
            str(out_dir / "status.json"),
        ]
    )
    assert rc == 0
    assert (out_dir / "token").stat().st_mode & 0o777 == 0o600
    assert "oci://ghcr.io/example/custom-app" in (out_dir / "flux.yaml").read_text(encoding="utf-8")
    assert "v2.3.4" in (out_dir / "flux.yaml").read_text(encoding="utf-8")
    assert "MVC_K3S_ROLE=server" in (out_dir / "runtime.env").read_text(encoding="utf-8")

    # Broken config must fail cleanly with error banner
    broken = tmp_path / "broken.env"
    broken.write_text("FLUX_OCI_URL=not-an-oci-url\n", encoding="utf-8")
    assert usb_config.main(["apply", str(broken)]) == 1
    assert "MVC USB CONFIG ERROR" in capsys.readouterr().err


def test_airgap_verify_stage_tamper_and_local_oci_registry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle = tmp_path / "disk" / "airgap"
    (bundle / "k3s").mkdir(parents=True)
    (bundle / "oci-images").mkdir(parents=True)
    (bundle / "manifests").mkdir(parents=True)

    k3s_bin = b"#!/bin/sh\necho fake-k3s\n"
    img_tar = b"fake-docker-archive-bytes"
    flux_yaml = b"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: flux-system\n"
    (bundle / "k3s" / "k3s").write_bytes(k3s_bin)
    (bundle / "oci-images" / "sample.tar").write_bytes(img_tar)
    (bundle / "manifests" / "flux-install.yaml").write_bytes(flux_yaml)

    # Also pack an OCI layout into a tarball under airgap/oci/mvc-app.tar
    layout_src = tmp_path / "layout-src"
    manifest_digest, layer_digest = _make_oci_layout(layout_src, tag="v0.1.0", layer_bytes=b"hello-flux-oci")
    oci_tar_path = bundle / "oci" / "mvc-app.tar"
    oci_tar_path.parent.mkdir(parents=True)
    with tarfile.open(oci_tar_path, "w") as tf:
        for p in sorted(layout_src.rglob("*")):
            tf.add(p, arcname=p.relative_to(layout_src).as_posix())

    sha_map = {
        "k3s/k3s": _sha256_bytes(k3s_bin),
        "oci-images/sample.tar": _sha256_bytes(img_tar),
        "manifests/flux-install.yaml": _sha256_bytes(flux_yaml),
        "oci/mvc-app.tar": _sha256_bytes(oci_tar_path.read_bytes()),
    }
    (bundle / "bundle-manifest.json").write_text(json.dumps({"sha256": sha_map}, indent=2) + "\n", encoding="utf-8")

    # Discovery + staging via CLI
    dest = tmp_path / "staged"
    rc = usb_airgap.main(
        [
            "stage",
            "--search",
            str(tmp_path / "empty"),
            "--search",
            str(tmp_path / "disk"),
            "--images-dest",
            str(dest / "images"),
            "--manifests-dest",
            str(dest / "manifests"),
            "--bin-dest",
            str(dest / "bin"),
            "--oci-dest",
            str(dest / "oci"),
            "--status-out",
            str(dest / "status.json"),
        ]
    )
    assert rc == 0
    assert (dest / "bin" / "k3s").is_file()
    assert (dest / "images" / "sample.tar").read_bytes() == img_tar
    assert (dest / "manifests" / "10-flux-install.yaml").read_bytes() == flux_yaml
    assert (dest / "oci" / "mvc-app" / "oci-layout").is_file()

    # Serve the staged OCI layout over HTTP and verify Distribution v2 endpoints
    server = usb_airgap.make_oci_registry_server(dest / "oci", host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/v2/") as resp:
            assert resp.status == 200
            assert resp.headers["Docker-Distribution-Api-Version"] == "registry/2.0"

        with urllib.request.urlopen(f"{base}/v2/_catalog") as resp:
            assert json.loads(resp.read()) == {"repositories": ["mvc-app"]}

        with urllib.request.urlopen(f"{base}/v2/mvc-app/tags/list") as resp:
            assert json.loads(resp.read()) == {"name": "mvc-app", "tags": ["v0.1.0"]}

        head_req = urllib.request.Request(f"{base}/v2/mvc-app/manifests/v0.1.0", method="HEAD")
        with urllib.request.urlopen(head_req) as resp:
            assert resp.status == 200
            assert resp.headers["Docker-Content-Digest"] == manifest_digest
            assert resp.read() == b""

        with urllib.request.urlopen(f"{base}/v2/mvc-app/manifests/{manifest_digest}") as resp:
            assert resp.status == 200
            manifest_body = json.loads(resp.read())
            assert manifest_body["layers"][0]["digest"] == layer_digest

        with urllib.request.urlopen(f"{base}/v2/mvc-app/blobs/{layer_digest}") as resp:
            assert resp.status == 200
            assert resp.read() == b"hello-flux-oci"

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"{base}/v2/mvc-app/manifests/nonexistent")
        assert exc_info.value.code == 404
    finally:
        server.shutdown()
        server.server_close()

    # Tamper with an image tarball: must fail closed and NOT copy anything into a fresh dest
    (bundle / "oci-images" / "sample.tar").write_bytes(b"TAMPERED-DATA")
    fresh = tmp_path / "tampered-dest"
    rc_bad = usb_airgap.main(
        [
            "stage",
            "--bundle-dir",
            str(bundle),
            "--images-dest",
            str(fresh / "images"),
            "--manifests-dest",
            str(fresh / "manifests"),
            "--bin-dest",
            str(fresh / "bin"),
            "--oci-dest",
            str(fresh / "oci"),
            "--status-out",
            str(fresh / "status.json"),
        ]
    )
    assert rc_bad == 1
    assert "SHA-256 mismatch" in capsys.readouterr().err
    assert not (fresh / "images" / "sample.tar").exists()


def test_airgap_rejects_traversal_and_missing_bundle_is_online_mode(tmp_path: Path) -> None:
    # No bundle found -> online mode (exit 0)
    status_file = tmp_path / "online-status.json"
    assert usb_airgap.main(["stage", "--search", str(tmp_path / "none"), "--status-out", str(status_file)]) == 0
    assert json.loads(status_file.read_text(encoding="utf-8")) == {"detected": False}

    # Path traversal in manifest must be refused
    bad_bundle = tmp_path / "bad"
    bad_bundle.mkdir()
    (bad_bundle / "bundle-manifest.json").write_text(
        json.dumps({"sha256": {"../escape": "0" * 64}}),
        encoding="utf-8",
    )
    with pytest.raises(usb_airgap.AirgapVerificationError, match="escapes bundle directory"):
        usb_airgap.verify_bundle_manifest(bad_bundle)

    # Tar member traversal must be refused
    evil_tar = tmp_path / "evil.tar"
    with tarfile.open(evil_tar, "w") as tf:
        info = tarfile.TarInfo("../pwned")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"bad"))
    with pytest.raises(usb_airgap.AirgapVerificationError, match="Unsafe tar member"):
        usb_airgap._safe_extract_tar(evil_tar, tmp_path / "extract")

    # Symlink member in tar must be refused
    sym_tar = tmp_path / "sym.tar"
    with tarfile.open(sym_tar, "w") as tf:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(usb_airgap.AirgapVerificationError, match="Refusing symlink"):
        usb_airgap._safe_extract_tar(sym_tar, tmp_path / "extract-sym")


def test_airgap_unpacked_oci_dir_unverified_file_and_manifest_edge_cases(tmp_path: Path) -> None:
    # Malformed / missing manifest edge cases
    with pytest.raises(usb_airgap.AirgapVerificationError, match="not found"):
        usb_airgap.verify_bundle_manifest(tmp_path / "nope")

    bad_json = tmp_path / "bad_json"
    bad_json.mkdir()
    (bad_json / "bundle-manifest.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(usb_airgap.AirgapVerificationError, match="Invalid JSON"):
        usb_airgap.verify_bundle_manifest(bad_json)

    empty_sha = tmp_path / "empty_sha"
    empty_sha.mkdir()
    (empty_sha / "bundle-manifest.json").write_text(json.dumps({"sha256": {}}), encoding="utf-8")
    with pytest.raises(usb_airgap.AirgapVerificationError, match="non-empty 'sha256'"):
        usb_airgap.verify_bundle_manifest(empty_sha)

    missing_file = tmp_path / "missing_file"
    missing_file.mkdir()
    (missing_file / "bundle-manifest.json").write_text(
        json.dumps({"sha256": {"oci-images/missing.tar": "a" * 64}}),
        encoding="utf-8",
    )
    with pytest.raises(usb_airgap.AirgapVerificationError, match="Missing file"):
        usb_airgap.verify_bundle_manifest(missing_file)

    # Unpacked OCI layout directory: unverified extra file must be refused, verified succeeds
    bundle = tmp_path / "dir_bundle"
    repo_dir = bundle / "oci" / "mvc-infra"
    _make_oci_layout(repo_dir, tag="v1", layer_bytes=b"infra")
    sha_map = {
        p.relative_to(bundle).as_posix(): usb_airgap.sha256_file(p) for p in sorted(repo_dir.rglob("*")) if p.is_file()
    }
    (bundle / "bundle-manifest.json").write_text(json.dumps({"sha256": sha_map}), encoding="utf-8")

    # Drop an unverified file into oci/mvc-infra
    (repo_dir / "sneaky.txt").write_bytes(b"sneaky")
    with pytest.raises(usb_airgap.AirgapVerificationError, match="Unverified file"):
        usb_airgap.stage_airgap_bundle(
            bundle,
            images_dest=tmp_path / "i1",
            manifests_dest=tmp_path / "m1",
            bin_dest=tmp_path / "b1",
            oci_dest=tmp_path / "o1",
        )

    (repo_dir / "sneaky.txt").unlink()
    summary = usb_airgap.stage_airgap_bundle(
        bundle,
        images_dest=tmp_path / "i2",
        manifests_dest=tmp_path / "m2",
        bin_dest=tmp_path / "b2",
        oci_dest=tmp_path / "o2",
        is_server=False,
    )
    assert summary["oci_repos"] == ["mvc-infra"]
    assert summary["manifests_staged"] == []


def test_usb_config_agent_role_token_errors_and_stale_ssh_cleanup(tmp_path: Path) -> None:
    # Missing token file on apply
    env_file = tmp_path / "mvc.env"
    env_file.write_text(
        "FLUX_OCI_URL=oci://ghcr.io/example/app:v1\n"
        "SERVER_ROLE=agent\n"
        "K3S_SERVER_URL=https://10.0.0.1:6443\n"
        "K3S_TOKEN_FILE=missing-token.txt\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    with pytest.raises(usb_config.UsbConfigError, match="K3S_TOKEN_FILE does not exist"):
        usb_config.apply_usb_config(
            env_file,
            k3s_config_out=out / "config.yaml",
            k3s_role_out=out / "runtime.env",
            token_out=out / "token",
            ssh_keys_out=out / "authorized_keys",
            flux_manifest_out=out / "flux.yaml",
            status_out=out / "status.json",
        )

    # Empty token file on apply
    (tmp_path / "missing-token.txt").write_text("   \n", encoding="utf-8")
    with pytest.raises(usb_config.UsbConfigError, match="K3S_TOKEN_FILE is empty"):
        usb_config.apply_usb_config(
            env_file,
            k3s_config_out=out / "config.yaml",
            k3s_role_out=out / "runtime.env",
            token_out=out / "token",
            ssh_keys_out=out / "authorized_keys",
            flux_manifest_out=out / "flux.yaml",
            status_out=out / "status.json",
        )

    # Valid agent apply removes stale authorized_keys and does not emit Flux server manifest
    (tmp_path / "missing-token.txt").write_text("join-secret\n", encoding="utf-8")
    out.mkdir(parents=True, exist_ok=True)
    (out / "authorized_keys").write_text("stale-key\n", encoding="utf-8")
    usb_config.apply_usb_config(
        env_file,
        k3s_config_out=out / "config.yaml",
        k3s_role_out=out / "runtime.env",
        token_out=out / "token",
        ssh_keys_out=out / "authorized_keys",
        flux_manifest_out=out / "flux.yaml",
        status_out=out / "status.json",
    )
    assert not (out / "authorized_keys").exists()
    assert not (out / "flux.yaml").exists()
    assert "MVC_K3S_ROLE=agent" in (out / "runtime.env").read_text(encoding="utf-8")
    assert yaml.safe_load((out / "config.yaml").read_text(encoding="utf-8"))["server"] == "https://10.0.0.1:6443"


def test_cli_paths_outside_allowed_bases_are_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usb_airgap, "ALLOWED_BASES", ("/run",))
    monkeypatch.setattr(usb_config, "ALLOWED_BASES", ("/run",))
    env_file = tmp_path / "mvc.env"
    env_file.write_text("FLUX_OCI_URL=oci://ghcr.io/example/app:v1\n", encoding="utf-8")

    with pytest.raises(usb_config.UsbConfigError, match="outside the permitted"):
        usb_config.load_mvc_env(env_file)
    assert usb_config.main(["validate", str(env_file)]) == 1
    with pytest.raises(usb_airgap.AirgapVerificationError, match="outside the permitted"):
        usb_airgap.confine_path(tmp_path / ".." / "etc" / "passwd")
    assert usb_airgap.main(["stage", "--status-out", str(tmp_path / "status.json")]) == 1


def test_config_file_refs_cannot_escape_allowed_bases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usb_config, "ALLOWED_BASES", (str(tmp_path / "data"),))
    (tmp_path / "data").mkdir()
    base = "FLUX_OCI_URL=oci://ghcr.io/example/app:v1\n"
    with pytest.raises(usb_config.UsbConfigError, match="outside the permitted"):
        usb_config.parse_mvc_env(base + "SSH_AUTHORIZED_KEY_FILE=/etc/passwd\n", config_dir=tmp_path / "data")
    with pytest.raises(usb_config.UsbConfigError, match="outside the permitted"):
        usb_config.parse_mvc_env(base + "K3S_TOKEN_FILE=/etc/shadow\n", config_dir=tmp_path / "data")


def test_written_runtime_files_are_not_world_accessible(tmp_path: Path) -> None:
    env_file = tmp_path / "mvc.env"
    env_file.write_text(
        "FLUX_OCI_URL=oci://ghcr.io/example/app:v1\n"
        "SSH_AUTHORIZED_KEY=ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyDataForUnitTestingOnly12345 a@b\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    usb_config.apply_usb_config(
        env_file,
        k3s_config_out=out / "config.yaml",
        k3s_role_out=out / "runtime.env",
        token_out=out / "token",
        ssh_keys_out=out / "authorized_keys",
        flux_manifest_out=out / "flux.yaml",
        status_out=out / "status.json",
    )
    for produced in out.iterdir():
        assert produced.stat().st_mode & 0o027 == 0, produced.name
    assert (out / "token").stat().st_mode & 0o777 == 0o600


def test_registry_responses_are_nosniff_json_and_do_not_reflect_input(tmp_path: Path) -> None:
    repo = tmp_path / "oci" / "mvc-app"
    _make_oci_layout(repo)
    server = usb_airgap.make_oci_registry_server(tmp_path / "oci", host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for url in (
            f"{base}/v2/nope/tags/list",
            f"{base}/v2/mvc-app/manifests/%3Cscript%3E",
            f"{base}/v2/%3Cscript%3E",
        ):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(url)
            assert err.value.headers["Content-Type"] == "application/json"
            assert err.value.headers["X-Content-Type-Options"] == "nosniff"
            assert b"script" not in err.value.read()
        with urllib.request.urlopen(f"{base}/v2/mvc-app/tags/list") as resp:
            assert resp.headers["X-Content-Type-Options"] == "nosniff"
            assert json.loads(resp.read()) == {"name": "mvc-app", "tags": ["v0.1.0"]}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
