"""Offline unit tests for harness/upstream_manifests.py (pinned, sha256-verified release manifests)."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import IO

import pytest
import yaml

from harness import upstream_manifests as um
from harness.config import BUNDLE_DIR, BUNDLE_UPSTREAM_MANIFESTS_DIR, REPO_ROOT
from scripts.prepare_airgap_bundle import UPSTREAM_MANIFESTS_SUBDIR, build_manifest, prepare_upstream_manifests

pytestmark = pytest.mark.unit

CNPG_URL = "https://github.com/cloudnative-pg/cloudnative-pg/releases/download/v1.31.0/cnpg-1.31.0.yaml"
PAYLOAD = b"apiVersion: v1\nkind: Namespace\nmetadata:\n  name: demo\n"
GIT = shutil.which("git")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pin(data: bytes = PAYLOAD, **overrides: str) -> um.ManifestPin:
    fields = {
        "key": "demo",
        "repo": "example/demo",
        "tag": "v1.2.3",
        "asset": "demo-1.2.3.yaml",
        "sha256": _sha(data),
        "directory": "manifests/examples/demo",
    }
    fields.update(overrides)
    return um.ManifestPin(**fields)


def _lock_text(**overrides: str) -> str:
    table = {
        "repo": "example/demo",
        "tag": "v1.2.3",
        "asset": "demo-1.2.3.yaml",
        "sha256": _sha(PAYLOAD),
        "dir": "manifests/examples/demo",
    }
    table.update(overrides)
    body = "\n".join(f"{k} = '{v}'" for k, v in table.items())  # TOML literal strings: no escapes
    return f"[manifests.demo]\n{body}\n"


class FakeOpener:
    """Stands in for the HTTPS download; records the URLs it was asked for."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.urls: list[str] = []

    def __call__(self, url: str) -> AbstractContextManager[IO[bytes]]:
        self.urls.append(url)
        return nullcontext(io.BytesIO(self.data))


def _no_network(url: str) -> AbstractContextManager[IO[bytes]]:
    raise AssertionError(f"unexpected download of {url}")


def _leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".part"))


# --- the committed lock file ---------------------------------------------------------------


def test_repo_lock_pins_cnpg_release_by_exact_url_and_sha256() -> None:
    pins = um.load_manifest_lock()
    cnpg = pins["cnpg_operator"]
    assert cnpg.url == CNPG_URL
    assert cnpg.sha256 == "8c21ba315125dc9b32f7c7e91dd25afd417b13865d5d4b1fd924b3387a404520"
    assert cnpg.dest() == REPO_ROOT / "manifests/examples/cnpg-postgres/upstream/cnpg-1.31.0.yaml"
    # Mirrored as a Flux OCI artifact that the example's OCIRepository pins by digest.
    assert cnpg.oci_url("ghcr.io/jvishnefske") == "oci://ghcr.io/jvishnefske/mirror/cloudnative-pg/operator-manifests"
    assert cnpg.oci_digest == "sha256:fc367d262d22195fa652e2ed8cbf7818798f527653e4011042be8d12f572f5d9"
    assert cnpg.source_url == "https://github.com/cloudnative-pg/cloudnative-pg"
    assert cnpg.revision == f"v1.31.0@sha256:{cnpg.sha256}"


def test_mirror_flux_version_is_the_one_ci_installs() -> None:
    # The artifact digest depends on the flux CLI version; CI pushes the mirror in kind-e2e.yml.
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/kind-e2e.yml").read_text(encoding="utf-8"))
    assert workflow["env"]["FLUX_VERSION"] == um.MIRROR_FLUX_VERSION
    steps = workflow["jobs"]["kind-e2e"]["steps"]
    (mirror,) = [s for s in steps if "harness.upstream_manifests mirror" in str(s.get("run", ""))]
    pytest_step = next(i for i, s in enumerate(steps) if "pytest -m kind" in str(s.get("run", "")))
    assert steps.index(mirror) < pytest_step, "the operator artifact must exist before Flux pulls it"


@pytest.mark.skipif(GIT is None or not (REPO_ROOT / ".git").exists(), reason="needs a git checkout")
def test_fetched_assets_are_gitignored_and_never_tracked() -> None:
    for pin in um.load_manifest_lock().values():
        rel = pin.dest().relative_to(REPO_ROOT).as_posix()
        ignored = subprocess.run([str(GIT), "check-ignore", "-q", "--no-index", rel], cwd=REPO_ROOT, check=False)
        assert ignored.returncode == 0, f"{rel} is not gitignored"
        tracked = subprocess.run(
            [str(GIT), "ls-files", "--error-unmatch", rel], cwd=REPO_ROOT, capture_output=True, check=False
        )
        assert tracked.returncode != 0, f"{rel} is committed; it must be fetched from the pinned release"


# --- lock parsing --------------------------------------------------------------------------


def test_loads_lock_builds_quoted_release_url_and_destination(tmp_path: Path) -> None:
    (pin,) = um.loads_manifest_lock(_lock_text(tag="v1.2.3+build.4")).values()
    assert pin == _pin(tag="v1.2.3+build.4")
    assert pin.url == "https://github.com/example/demo/releases/download/v1.2.3%2Bbuild.4/demo-1.2.3.yaml"
    assert pin.dest(tmp_path) == tmp_path / "manifests" / "examples" / "demo" / "demo-1.2.3.yaml"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("repo", "example"),
        ("repo", "example/.."),
        ("repo", "example/demo/extra"),
        ("repo", "-example/demo"),
        ("tag", ".."),
        ("tag", "v1/../../x"),
        ("tag", ""),
        ("asset", "demo.json"),
        ("asset", "../demo.yaml"),
        ("asset", "sub/demo.yaml"),
        ("asset", ".demo.yaml"),
        ("sha256", "8C21BA315125DC9B32F7C7E91DD25AFD417B13865D5D4B1FD924B3387A404520"),
        ("sha256", "8c21ba31"),
        ("dir", "/manifests/examples"),
        ("dir", "manifests/../harness"),
        ("dir", "manifests/./examples"),
        ("dir", "manifests"),
        ("dir", "harness/examples"),
        ("dir", "manifests//examples"),
        ("dir", "manifests\\examples"),
    ],
)
def test_lock_rejects_malformed_fields(field: str, value: str) -> None:
    text = _lock_text(**{field: value})
    with pytest.raises(ValueError, match=f"manifests.demo.{field}"):
        um.loads_manifest_lock(text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "tables are required"),
        ("manifests = 1\n", "tables are required"),
        ("[manifests]\ndemo = 1\n", "must be a table"),
        ('[manifests."Bad Name"]\n', "name must match"),
        ("[manifests.demo\n", "not valid TOML"),
        ("[manifests.demo]\nrepo = 3\n", "manifests.demo.repo"),
        ('[manifests.demo]\nrepo = "example/demo"\ntag = "v1"\nasset = "a.yaml"\nsha256 = "' + "0" * 64 + '"\n', "dir"),
    ],
)
def test_lock_rejects_malformed_documents(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        um.loads_manifest_lock(text)


def test_lock_rejects_two_entries_for_one_destination() -> None:
    text = _lock_text() + _lock_text().replace("[manifests.demo]", "[manifests.again]")
    with pytest.raises(ValueError, match="already pinned by another entry"):
        um.loads_manifest_lock(text)


# --- fetch and verify ----------------------------------------------------------------------


def test_fetch_downloads_pinned_url_and_writes_only_verified_bytes(tmp_path: Path) -> None:
    pin, opener = _pin(), FakeOpener(PAYLOAD)
    dest = um.fetch_manifest(pin, root=tmp_path, opener=opener)
    assert opener.urls == [pin.url]
    assert dest == pin.dest(tmp_path)
    assert dest.read_bytes() == PAYLOAD
    assert um.is_verified(pin, dest)
    assert _leftovers(dest.parent) == []


def test_fetch_refuses_checksum_mismatch_and_writes_nothing(tmp_path: Path) -> None:
    pin, opener = _pin(), FakeOpener(PAYLOAD + b"# tampered\n")
    with pytest.raises(um.ChecksumMismatchError, match=f"lock pins {pin.sha256}"):
        um.fetch_manifest(pin, root=tmp_path, opener=opener)
    dest = pin.dest(tmp_path)
    assert not dest.exists()
    assert _leftovers(dest.parent) == []


def test_fetch_keeps_a_stale_file_when_the_replacement_does_not_verify(tmp_path: Path) -> None:
    pin = _pin()
    dest = pin.dest(tmp_path)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"locally edited\n")
    wrong = FakeOpener(b"also wrong\n")
    with pytest.raises(um.ChecksumMismatchError):
        um.fetch_manifest(pin, root=tmp_path, opener=wrong)
    assert dest.read_bytes() == b"locally edited\n"
    # A matching download then replaces the edited copy with the upstream bytes.
    um.fetch_manifest(pin, root=tmp_path, opener=FakeOpener(PAYLOAD))
    assert dest.read_bytes() == PAYLOAD


def test_fetch_skips_download_when_destination_already_verifies(tmp_path: Path) -> None:
    pin = _pin()
    dest = pin.dest(tmp_path)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(PAYLOAD)
    assert um.fetch_manifest(pin, root=tmp_path, opener=_no_network) == dest


def test_fetch_from_airgap_directory_copies_and_verifies(tmp_path: Path) -> None:
    pin, bundle = _pin(), tmp_path / "bundle"
    bundle.mkdir()
    (bundle / pin.asset).write_bytes(PAYLOAD)
    dest = um.fetch_manifest(pin, root=tmp_path / "checkout", source_dir=bundle, opener=_no_network)
    assert dest.read_bytes() == PAYLOAD

    (bundle / pin.asset).write_bytes(b"corrupted on the USB stick\n")
    other = tmp_path / "other"
    with pytest.raises(um.ChecksumMismatchError, match=str(bundle / pin.asset)):
        um.fetch_manifest(pin, root=other, source_dir=bundle, opener=_no_network)
    assert not pin.dest(other).exists()


def test_fetch_from_airgap_directory_without_the_asset_fails_cleanly(tmp_path: Path) -> None:
    pin, empty = _pin(), tmp_path / "empty"
    with pytest.raises(FileNotFoundError):
        um.fetch_manifest(pin, root=tmp_path, source_dir=empty, opener=_no_network)
    assert _leftovers(pin.dest(tmp_path).parent) == []


def test_copy_refuses_oversized_downloads() -> None:
    src, out = io.BytesIO(b"123456789"), io.BytesIO()
    with pytest.raises(ValueError, match="exceeds 8 bytes"):
        um._copy_hashed(src, out, limit=8)
    assert um._copy_hashed(io.BytesIO(b"12345678"), io.BytesIO(), limit=8) == _sha(b"12345678")


def test_ensure_all_fetches_every_pin_in_a_lock(tmp_path: Path) -> None:
    lock = tmp_path / "manifests.lock"
    lock.write_text(_lock_text(), encoding="utf-8")
    (path,) = um.ensure_all(lock=lock, root=tmp_path, opener=FakeOpener(PAYLOAD))
    assert path.read_bytes() == PAYLOAD


# --- transport -----------------------------------------------------------------------------


def test_https_open_refuses_plain_http() -> None:
    with pytest.raises(ValueError, match="only https"):
        um._https_open("http://github.com/example/demo/releases/download/v1/demo.yaml")


def test_https_open_uses_https_only_redirects_and_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class Recorder:
        def open(self, req: urllib.request.Request, timeout: float) -> AbstractContextManager[IO[bytes]]:
            seen.update(url=req.full_url, agent=req.get_header("User-agent"), timeout=timeout)
            return nullcontext(io.BytesIO(PAYLOAD))

    def build_opener(*handlers: urllib.request.BaseHandler) -> Recorder:
        seen["handlers"] = [type(h) for h in handlers]
        return Recorder()

    monkeypatch.setattr(um.urllib.request, "build_opener", build_opener)
    with um._https_open(CNPG_URL) as resp:
        assert resp.read() == PAYLOAD
    assert seen == {
        "handlers": [um._HttpsOnlyRedirects],
        "url": CNPG_URL,
        "agent": "minimal-viable-cloud",
        "timeout": um.DOWNLOAD_TIMEOUT_S,
    }


def test_redirects_are_followed_to_https() -> None:
    req = urllib.request.Request("https://github.com/example/demo/releases/download/v1/demo.yaml")
    new = um._HttpsOnlyRedirects().redirect_request(req, io.BytesIO(), 302, "Found", {}, "https://objects.example/x")
    assert new is not None
    assert new.full_url == "https://objects.example/x"


def test_redirects_to_plain_http_are_refused() -> None:
    handler = um._HttpsOnlyRedirects()
    req = urllib.request.Request("https://github.com/example/demo/releases/download/v1/demo.yaml")
    fp = io.BytesIO()
    with pytest.raises(urllib.error.URLError, match="non-HTTPS"):
        handler.redirect_request(req, fp, 302, "Found", {}, "http://objects.example/x")


# --- CLI -----------------------------------------------------------------------------------


def _cli(tmp_path: Path, *args: str, opener: Callable[[str], AbstractContextManager[IO[bytes]]] = _no_network) -> int:
    lock = tmp_path / "manifests.lock"
    if not lock.exists():
        lock.write_text(_lock_text(), encoding="utf-8")
    return um.main(list(args), lock=lock, root=tmp_path / "root", bundle_dir=tmp_path / "bundle", opener=opener)


def test_cli_verify_fetch_verify_round_trip(tmp_path: Path) -> None:
    assert _cli(tmp_path, "verify") == 1
    assert _cli(tmp_path, "fetch", "demo", opener=FakeOpener(PAYLOAD)) == 0
    assert _cli(tmp_path, "verify") == 0


def test_cli_fetch_reports_mismatch_as_failure(tmp_path: Path) -> None:
    assert _cli(tmp_path, "fetch", opener=FakeOpener(b"wrong\n")) == 1
    assert _cli(tmp_path, "verify") == 1


def test_cli_offline_fetch_copies_from_the_bundle_only(tmp_path: Path) -> None:
    assert _cli(tmp_path, "fetch", "--offline") == 1  # bundle has no asset yet; never downloads
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "demo-1.2.3.yaml").write_bytes(PAYLOAD)
    assert _cli(tmp_path, "fetch", "--offline") == 0
    assert _pin().dest(tmp_path / "root").read_bytes() == PAYLOAD


def test_cli_takes_no_path_arguments(tmp_path: Path) -> None:
    path_arg = str(tmp_path)
    with pytest.raises(SystemExit):
        _cli(tmp_path, "fetch", "--from", path_arg)


def test_cli_rejects_unknown_names(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="unknown manifest name"):
        _cli(tmp_path, "verify", "nope")


def test_default_offline_source_is_the_bundle_upstream_manifests_dir() -> None:
    assert BUNDLE_UPSTREAM_MANIFESTS_DIR == BUNDLE_DIR / UPSTREAM_MANIFESTS_SUBDIR


# --- airgap bundle -------------------------------------------------------------------------


def test_airgap_bundle_carries_verified_upstream_manifests_with_checksums(tmp_path: Path) -> None:
    lock = tmp_path / "manifests.lock"
    lock.write_text(_lock_text(), encoding="utf-8")
    bundle = tmp_path / "airgap-bundle"
    out = bundle / UPSTREAM_MANIFESTS_SUBDIR

    tampered = FakeOpener(b"tampered\n")
    with pytest.raises(um.ChecksumMismatchError):
        prepare_upstream_manifests(out, lock=lock, opener=tampered)
    assert list(out.iterdir()) == []

    opener = FakeOpener(PAYLOAD)
    assert prepare_upstream_manifests(out, lock=lock, opener=opener) == [out / "demo-1.2.3.yaml"]
    assert opener.urls == [_pin().url]
    assert build_manifest(bundle)["sha256"][f"{UPSTREAM_MANIFESTS_SUBDIR}/demo-1.2.3.yaml"] == _sha(PAYLOAD)

    # The offline checkout restores the asset from the bundle, with no network.
    restored = um.fetch_manifest(_pin(), root=tmp_path / "offline", source_dir=out, opener=_no_network)
    assert restored.read_bytes() == PAYLOAD


def test_airgap_bundle_step_reads_the_repo_lock_by_default(tmp_path: Path) -> None:
    pins = um.load_manifest_lock()
    opener = FakeOpener(b"not the release\n")
    with pytest.raises(um.ChecksumMismatchError):
        prepare_upstream_manifests(tmp_path, opener=opener)
    assert opener.urls == [next(iter(pins.values())).url]


# --- Flux OCI artifact mirror --------------------------------------------------------------

OCI_DIGEST = "sha256:" + "ab" * 32
OCI = {"oci_repository": "mirror/example/demo-manifests", "oci_digest": OCI_DIGEST}


class FakeFlux:
    """Stands in for `flux push artifact`; records each command and the staged file it was given."""

    def __init__(self, digest: str = OCI_DIGEST, stdout: str | None = None) -> None:
        self.stdout = json.dumps({"digest": digest}) if stdout is None else stdout
        self.cmds: list[list[str]] = []
        self.staged: list[tuple[str, bytes, int]] = []

    def __call__(self, cmd: Sequence[str]) -> str:
        self.cmds.append(list(cmd))
        path = Path(next(a for a in cmd if a.startswith("--path=")).removeprefix("--path="))
        self.staged.append((path.name, path.read_bytes(), path.stat().st_mode & 0o777))
        return self.stdout


def _fetched(tmp_path: Path, **overrides: str) -> um.ManifestPin:
    pin = _pin(**{**OCI, **overrides})
    um.fetch_manifest(pin, root=tmp_path, opener=FakeOpener(PAYLOAD))
    return pin


def test_lock_reads_the_optional_oci_mirror_fields() -> None:
    (pin,) = um.loads_manifest_lock(_lock_text(**OCI)).values()
    assert pin == _pin(**OCI)
    assert pin.oci_url("registry.internal:5000/") == "oci://registry.internal:5000/mirror/example/demo-manifests"
    assert pin.source_url == "https://github.com/example/demo"
    assert pin.revision == f"v1.2.3@sha256:{_sha(PAYLOAD)}"
    (plain,) = um.loads_manifest_lock(_lock_text()).values()
    assert (plain.oci_repository, plain.oci_digest) == ("", "")


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"oci_repository": "mirror/x"}, "oci_digest"),
        ({"oci_digest": OCI_DIGEST}, "oci_repository"),
        ({**OCI, "oci_repository": "Mirror/x"}, "oci_repository"),
        ({**OCI, "oci_repository": "ghcr.io/owner/x:tag"}, "oci_repository"),
        ({**OCI, "oci_repository": "../x"}, "oci_repository"),
        ({**OCI, "oci_repository": "oci://x"}, "oci_repository"),
        ({**OCI, "oci_digest": "sha256:ABC"}, "oci_digest"),
        ({**OCI, "oci_digest": "ab" * 32}, "oci_digest"),
        ({**OCI, "tag": "v1.2.3+build.4"}, "tag"),
    ],
)
def test_lock_rejects_malformed_or_partial_oci_mirror_fields(overrides: dict[str, str], field: str) -> None:
    with pytest.raises(ValueError, match=f"manifests.demo.{field}"):
        um.loads_manifest_lock(_lock_text(**overrides))


@pytest.mark.parametrize("bad", ["", "oci://ghcr.io/a", "ghcr.io/a b", "https://ghcr.io/a"])
def test_check_registry_rejects_schemes_and_spaces(bad: str) -> None:
    with pytest.raises(ValueError, match="registry"):
        um.check_registry(bad)


def test_mirror_pushes_the_verified_asset_reproducibly_and_returns_the_pinned_digest(tmp_path: Path) -> None:
    pin = _fetched(tmp_path)
    pin.dest(tmp_path).chmod(0o600)  # as fetched; the staged copy must not inherit it
    flux = FakeFlux()
    assert um.mirror_artifact(pin, registry="ghcr.io/acme/", flux="/bin/flux", root=tmp_path, runner=flux) == OCI_DIGEST
    (cmd,) = flux.cmds
    assert cmd[:4] == ["/bin/flux", "push", "artifact", "oci://ghcr.io/acme/mirror/example/demo-manifests:v1.2.3"]
    assert "--reproducible" in cmd and "--output=json" in cmd
    assert "--source=https://github.com/example/demo" in cmd
    assert f"--revision=v1.2.3@sha256:{_sha(PAYLOAD)}" in cmd
    assert "--insecure-registry" not in cmd
    # File name and mode are part of the artifact layer, so of the digest.
    assert flux.staged == [("demo-1.2.3.yaml", PAYLOAD, 0o644)]


def test_mirror_to_a_plain_http_airgap_registry(tmp_path: Path) -> None:
    pin = _fetched(tmp_path)
    flux = FakeFlux()
    um.mirror_artifact(pin, registry="10.0.0.1:5000", flux="flux", root=tmp_path, insecure=True, runner=flux)
    assert flux.cmds[0][3] == "oci://10.0.0.1:5000/mirror/example/demo-manifests:v1.2.3"
    assert flux.cmds[0][-1] == "--insecure-registry"


@pytest.mark.parametrize("stdout", [json.dumps({"digest": "sha256:" + "cd" * 32}), "{}", "[]"])
def test_mirror_refuses_a_digest_other_than_the_pinned_one(tmp_path: Path, stdout: str) -> None:
    pin = _fetched(tmp_path)
    with pytest.raises(um.ChecksumMismatchError, match="the lock pins sha256:abab"):
        um.mirror_artifact(pin, registry="ghcr.io/acme", flux="flux", root=tmp_path, runner=FakeFlux(stdout=stdout))


def test_mirror_never_pushes_an_unverified_or_unpinned_asset(tmp_path: Path) -> None:
    flux = FakeFlux()
    pin = _fetched(tmp_path)
    pin.dest(tmp_path).write_bytes(b"tampered\n")
    with pytest.raises(um.ChecksumMismatchError, match="does not match sha256"):
        um.mirror_artifact(pin, registry="ghcr.io/acme", flux="flux", root=tmp_path, runner=flux)
    with pytest.raises(ValueError, match="no oci_repository"):
        um.mirror_artifact(_pin(), registry="ghcr.io/acme", flux="flux", root=tmp_path, runner=flux)
    with pytest.raises(ValueError, match="registry"):
        um.mirror_artifact(
            _fetched(tmp_path / "ok"), registry="oci://x", flux="flux", root=tmp_path / "ok", runner=flux
        )
    assert flux.cmds == []


def _mirror_cli(tmp_path: Path, *args: str, flux: FakeFlux, flux_bin: str | None = "/bin/flux", **lock: str) -> int:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "manifests.lock"
    path.write_text(_lock_text(**lock), encoding="utf-8")
    return um.main(
        ["mirror", *args],
        lock=path,
        root=tmp_path / "root",
        bundle_dir=tmp_path / "bundle",
        opener=FakeOpener(PAYLOAD),
        flux_bin=flux_bin,
        runner=flux,
    )


def test_cli_mirror_fetches_then_pushes_to_the_given_registry(tmp_path: Path) -> None:
    flux = FakeFlux()
    assert _mirror_cli(tmp_path, "--registry", "10.0.0.1:5000", "--insecure-registry", flux=flux, **OCI) == 0
    assert flux.cmds[0][3] == "oci://10.0.0.1:5000/mirror/example/demo-manifests:v1.2.3"
    assert "--insecure-registry" in flux.cmds[0]
    assert _pin().dest(tmp_path / "root").read_bytes() == PAYLOAD


def test_cli_mirror_defaults_to_the_project_registry_and_skips_pins_without_a_mirror(tmp_path: Path) -> None:
    flux = FakeFlux()
    assert _mirror_cli(tmp_path / "a", flux=flux, **OCI) == 0
    assert flux.cmds[0][3] == f"oci://{um.DEFAULT_REGISTRY}/mirror/example/demo-manifests:v1.2.3"
    plain = FakeFlux()
    assert _mirror_cli(tmp_path / "b", flux=plain) == 0
    assert plain.cmds == []


def test_cli_mirror_reports_digest_mismatch_bad_registry_and_flux_failure(tmp_path: Path) -> None:
    assert _mirror_cli(tmp_path / "a", flux=FakeFlux(digest="sha256:" + "cd" * 32), **OCI) == 1
    assert _mirror_cli(tmp_path / "b", "--registry", "oci://x", flux=FakeFlux(), **OCI) == 1

    def failing(cmd: Sequence[str]) -> str:
        raise subprocess.CalledProcessError(1, list(cmd))

    path = tmp_path / "manifests.lock"
    path.write_text(_lock_text(**OCI), encoding="utf-8")
    assert (
        um.main(["mirror"], lock=path, root=tmp_path / "c", opener=FakeOpener(PAYLOAD), flux_bin="f", runner=failing)
        == 1
    )


def test_cli_mirror_needs_the_flux_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(um.shutil, "which", lambda _name: None)
    flux = FakeFlux()
    assert _mirror_cli(tmp_path, flux=flux, flux_bin=None, **OCI) == 1
    assert flux.cmds == []


def test_run_flux_returns_stdout_and_raises_on_failure() -> None:
    echo, false = shutil.which("echo"), shutil.which("false")
    assert echo and false
    assert um._run_flux([echo, "ok"]) == "ok\n"
    with pytest.raises(subprocess.CalledProcessError):
        um._run_flux([false])
