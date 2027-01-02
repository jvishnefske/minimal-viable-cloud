"""Offline unit tests for the `minimal_viable_cloud` (`mvc`) CLI and wheel packaging."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from harness.config import REPO_ROOT
from minimal_viable_cloud import __version__
from minimal_viable_cloud.bootstrap import (
    ClusterConfig,
    CommandExecutionError,
    build_bootstrap_commands,
    build_plan_commands,
    detect_tofu_binary,
    init_cluster,
    load_cluster_config,
    sanitize_cluster_name,
)
from minimal_viable_cloud.cli import app
from minimal_viable_cloud.doctor import (
    check_aws_creds,
    check_azure_creds,
    check_gcp_creds,
    check_git_free,
    check_python,
    check_tofu,
    format_doctor_report,
    run_doctor,
)
from minimal_viable_cloud.templates import copy_templates_tree, get_templates_root, read_template_text

pytestmark = pytest.mark.unit

RUNNER = CliRunner()
REQUIRED_BINARIES = ("tofu", "kubectl", "flux", "ssh")


def _make_fake_bin_dir(tmp_path: Path, names: tuple[str, ...]) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


def test_doctor_passes_with_required_binaries_and_skips_optional_istioctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = _make_fake_bin_dir(tmp_path, REQUIRED_BINARIES)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr("minimal_viable_cloud.doctor._has_package", lambda _: False)

    result = RUNNER.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True

    by_name = {item["name"]: item for item in payload["checks"]}
    assert by_name["python"]["status"] == "OK"
    assert by_name["tofu"]["status"] == "OK"
    assert by_name["kubectl"]["status"] == "OK"
    assert by_name["flux"]["status"] == "OK"
    assert by_name["ssh"]["status"] == "OK"
    assert by_name["git-free"]["status"] == "OK"
    assert by_name["istioctl"]["status"] == "SKIP"
    assert by_name["aws-creds"]["status"] == "SKIP"
    assert by_name["gcp-creds"]["status"] == "SKIP"
    assert by_name["azure-creds"]["status"] == "SKIP"


def test_doctor_fails_with_nonzero_exit_on_empty_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setattr("minimal_viable_cloud.doctor._has_package", lambda _: False)

    result_text = RUNNER.invoke(app, ["doctor"])
    assert result_text.exit_code == 1
    assert "[FAIL]" in result_text.output
    assert "hint:" in result_text.output
    assert "Summary: FAIL" in result_text.output

    result_json = RUNNER.invoke(app, ["doctor", "--json"])
    assert result_json.exit_code == 1
    payload = json.loads(result_json.output)
    assert payload["ok"] is False
    failed = {item["name"] for item in payload["checks"] if item["status"] == "FAIL"}
    assert {"tofu", "kubectl", "flux", "ssh"} <= failed


def test_doctor_tofu_terraform_fallback_and_python_version(tmp_path: Path) -> None:
    tf_dir = _make_fake_bin_dir(tmp_path, ("terraform",))
    res = check_tofu(path_env=str(tf_dir))
    assert res.status == "OK"
    assert "terraform" in res.detail

    assert detect_tofu_binary(path_env=str(tf_dir)) == "terraform"
    empty_dir = tmp_path / "no-bins"
    empty_dir.mkdir()
    assert detect_tofu_binary(path_env=str(empty_dir)) == "tofu"

    old_py = check_python((3, 10, 14))
    assert old_py.status == "FAIL"
    assert "3.11" in old_py.hint


def test_doctor_git_free_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("minimal_viable_cloud.doctor.read_template_text", lambda _: "kind: GitRepository\n")
    res_git = check_git_free()
    assert res_git.status == "FAIL"
    assert "GitRepository" in res_git.detail

    monkeypatch.setattr("minimal_viable_cloud.doctor.read_template_text", lambda _: "kind: ConfigMap\n")
    res_missing_oci = check_git_free()
    assert res_missing_oci.status == "FAIL"
    assert "OCIRepository" in res_missing_oci.detail

    def _raise_missing(_: str) -> str:
        raise FileNotFoundError("gone")

    monkeypatch.setattr("minimal_viable_cloud.doctor.read_template_text", _raise_missing)
    res_missing_file = check_git_free()
    assert res_missing_file.status == "FAIL"


def test_doctor_optional_cloud_creds_when_extras_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("minimal_viable_cloud.doctor._has_package", lambda _: True)
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    assert check_aws_creds(env={}, home=fake_home).status == "FAIL"
    assert check_gcp_creds(env={}, home=fake_home).status == "FAIL"
    assert check_azure_creds(env={}, home=fake_home).status == "FAIL"

    # AWS env credentials
    assert (
        check_aws_creds(
            env={"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "secret"},
            home=fake_home,
        ).status
        == "OK"
    )
    # GCP credentials file
    gcp_file = tmp_path / "gcp-sa.json"
    gcp_file.write_text("{}", encoding="utf-8")
    assert check_gcp_creds(env={"GOOGLE_APPLICATION_CREDENTIALS": str(gcp_file)}, home=fake_home).status == "OK"
    # Azure CLI profile
    azure_dir = fake_home / ".azure"
    azure_dir.mkdir()
    (azure_dir / "azureProfile.json").write_text("{}", encoding="utf-8")
    assert check_azure_creds(env={}, home=fake_home).status == "OK"

    report = run_doctor(path_env=str(_make_fake_bin_dir(tmp_path, REQUIRED_BINARIES)), env={}, home=fake_home)
    assert report.ok is False
    rendered = format_doctor_report(report)
    assert "[FAIL] aws-creds" in rendered


@pytest.mark.parametrize(
    ("servers", "os_choice", "expected_variant", "expected_overlay", "expected_cp", "expected_workers", "expect_warn"),
    [
        (1, "nixos", "nixos", "manifests/overlays/nixos", 1, 0, False),
        (1, "fedora-coreos", "fedora-coreos", "manifests/overlays/fedora-coreos", 1, 0, False),
        (1, "ubuntu-core", "ubuntu-core", "manifests/overlays/ubuntu-core", 1, 0, False),
        (2, "fedora-coreos", "fedora-coreos", "manifests/overlays/fedora-coreos", 1, 1, True),
        (3, "fedora-coreos", "fedora-coreos-ha", "manifests/overlays/fedora-coreos-ha", 3, 0, False),
        (3, "nixos", "nixos", "manifests/overlays/nixos", 3, 0, True),
        (5, "fedora-coreos", "fedora-coreos-ha", "manifests/overlays/fedora-coreos-ha", 3, 2, True),
    ],
)
def test_init_topologies_1_2_3_n(
    tmp_path: Path,
    servers: int,
    os_choice: str,
    expected_variant: str,
    expected_overlay: str,
    expected_cp: int,
    expected_workers: int,
    expect_warn: bool,
) -> None:
    target = tmp_path / f"cluster-{servers}-{os_choice}"
    result = RUNNER.invoke(app, ["init", str(target), "--servers", str(servers), "--os", os_choice])
    assert result.exit_code == 0, result.output

    cfg = load_cluster_config(target)
    assert cfg.servers == servers
    assert cfg.os == os_choice
    assert cfg.os_variant == expected_variant
    assert cfg.overlay == expected_overlay
    assert cfg.control_plane_count == expected_cp
    assert cfg.worker_count == expected_workers
    assert bool(cfg.warnings) is expect_warn

    if servers == 2:
        assert any("NO etcd quorum" in w for w in cfg.warnings)

    tfvars = json.loads((target / "terraform.tfvars.example.json").read_text(encoding="utf-8"))
    # Terraform has one fedora_coreos module; HA is node_count = 3 of it.
    assert tfvars["os_variant"] == os_choice
    if expected_variant == "fedora-coreos-ha":
        assert tfvars["node_count"] == 3
        assert len(tfvars["ha_nodes"]) == 3
    else:
        assert "node_count" not in tfvars
        assert "ha_nodes" not in tfvars

    assert (target / "iac" / "terraform" / "main.tf").is_file()
    assert (target / expected_overlay / "kustomization.yaml").is_file()
    flux_infra = (target / "gitops" / "flux-infra.yaml").read_text(encoding="utf-8")
    flux_app = (target / "gitops" / "flux-app.yaml").read_text(encoding="utf-8")
    assert "oci://registry.internal:5000/mvc-infra" in flux_infra
    assert "oci://registry.internal:5000/mvc-app" in flux_app
    assert "${oci_registry}" not in flux_infra


def test_init_refuses_to_overwrite_existing_dir_or_file(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    first = RUNNER.invoke(app, ["init", str(target), "--servers", "1", "--os", "nixos"])
    assert first.exit_code == 0

    second = RUNNER.invoke(app, ["init", str(target), "--servers", "1", "--os", "nixos"])
    assert second.exit_code == 1
    assert "Refusing to overwrite" in second.output

    blocker = tmp_path / "existing-file"
    blocker.write_text("keep", encoding="utf-8")
    third = RUNNER.invoke(app, ["init", str(blocker), "--servers", "1", "--os", "nixos"])
    assert third.exit_code == 1
    assert blocker.read_text(encoding="utf-8") == "keep"


def test_cluster_config_validation_and_name_sanitization(tmp_path: Path) -> None:
    assert sanitize_cluster_name("  My_Prod Cluster! ") == "my-prod-cluster"
    assert sanitize_cluster_name("___") == "mvc-cluster"

    with pytest.raises(ValidationError):
        ClusterConfig(
            name="bad",
            os="nixos",
            os_variant="nixos",
            servers=3,
            control_plane_count=1,
            worker_count=0,
            overlay="manifests/overlays/nixos",
        )

    bad_dir = tmp_path / "bad-yaml"
    bad_dir.mkdir()
    (bad_dir / "cluster.yaml").write_text(
        yaml.safe_dump({"name": "bad", "os": "invalid-os", "servers": 1}),
        encoding="utf-8",
    )
    res = RUNNER.invoke(app, ["plan", str(bad_dir), "--dry-run"])
    assert res.exit_code == 1


def test_plan_and_bootstrap_dry_run_and_safety_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster_dir = tmp_path / "ha-cluster"
    init_cluster(cluster_dir, servers=3, os_choice="fedora-coreos")

    # plan --dry-run works without real tfvars
    plan_dry = RUNNER.invoke(
        app,
        ["plan", str(cluster_dir), "--dry-run", "--plugin-dir", "/opt/plugins"],
    )
    assert plan_dry.exit_code == 0, plan_dry.output
    assert "init -input=false -plugin-dir=/opt/plugins" in plan_dry.output
    assert "plan -input=false -var-file=" in plan_dry.output

    # plan without --dry-run fails if var-file is missing
    plan_missing = RUNNER.invoke(app, ["plan", str(cluster_dir)])
    assert plan_missing.exit_code == 1
    assert "not found" in plan_missing.output

    # bootstrap without --yes and without --dry-run MUST refuse (exit 2)
    boot_refused = RUNNER.invoke(app, ["bootstrap", str(cluster_dir)])
    assert boot_refused.exit_code == 2
    assert "--yes" in boot_refused.output

    # bootstrap --dry-run works without --yes
    boot_dry = RUNNER.invoke(
        app,
        ["bootstrap", str(cluster_dir), "--dry-run", "--insecure-registry"],
    )
    assert boot_dry.exit_code == 0, boot_dry.output
    assert "apply -input=false -auto-approve" in boot_dry.output
    assert "flux push artifact oci://registry.internal:5000/mvc-infra:v0.1.0" in boot_dry.output
    assert "--insecure-registry" in boot_dry.output
    assert "flux reconcile kustomization mvc-app --with-source --timeout=5m" in boot_dry.output

    # Execute plan and bootstrap --yes with mocked subprocess.run
    var_file = cluster_dir / "terraform.tfvars.json"
    var_file.write_text("{}", encoding="utf-8")
    executed: list[list[str]] = []

    def _fake_run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
        executed.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr("minimal_viable_cloud.bootstrap.subprocess.run", _fake_run)
    plan_ok = RUNNER.invoke(app, ["plan", str(cluster_dir)])
    assert plan_ok.exit_code == 0
    assert len(executed) == 2

    executed.clear()
    boot_ok = RUNNER.invoke(app, ["bootstrap", str(cluster_dir), "--yes"])
    assert boot_ok.exit_code == 0
    assert len(executed) == 14
    assert (cluster_dir / ".rendered" / "infra").is_dir()
    assert (cluster_dir / ".rendered" / "app").is_dir()

    # Non-zero subprocess exit propagates cleanly
    def _failing_run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 42)

    monkeypatch.setattr("minimal_viable_cloud.bootstrap.subprocess.run", _failing_run)
    boot_fail = RUNNER.invoke(app, ["bootstrap", str(cluster_dir), "--yes"])
    assert boot_fail.exit_code == 42

    plan_fail = RUNNER.invoke(app, ["plan", str(cluster_dir)])
    assert plan_fail.exit_code == 42


def test_version_and_python_m_entrypoint() -> None:
    res = RUNNER.invoke(app, ["version"])
    assert res.exit_code == 0
    assert res.output.strip() == f"minimal-viable-cloud {__version__}"

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "minimal_viable_cloud", "version"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"minimal-viable-cloud {__version__}"


def test_templates_helpers_and_errors(tmp_path: Path) -> None:
    root = get_templates_root()
    assert root.joinpath("manifests").is_dir()
    assert root.joinpath("iac").is_dir()

    text = read_template_text("manifests/base/kustomization.yaml")
    assert "time-server.yaml" in text

    with pytest.raises(FileNotFoundError):
        read_template_text("manifests/does-not-exist.yaml")
    with pytest.raises(FileNotFoundError):
        copy_templates_tree("nonexistent-dir", tmp_path / "out")

    cfg = ClusterConfig(
        name="sample",
        os="nixos",
        os_variant="nixos",
        servers=1,
        control_plane_count=1,
        worker_count=0,
        overlay="manifests/overlays/nixos",
    )
    assert len(build_plan_commands(tmp_path, cfg, var_file=tmp_path / "v.json")) == 2
    boot = build_bootstrap_commands(tmp_path, cfg, var_file=tmp_path / "v.json")
    assert len(boot) == 14
    # Istio is rendered into the mvc-infra artifact and reconciled by Flux, CRDs before istiod before platform.
    assert boot[2][1:3] == ["-m", "minimal_viable_cloud.infra_artifact"]
    reconciled = [c[3] for c in boot if c[:3] == ["flux", "reconcile", "kustomization"]]
    assert reconciled == ["mvc-istio-crds", "mvc-istiod", "mvc-infra", "mvc-app"]
    err = CommandExecutionError(["tofu", "plan"], 3)
    assert err.returncode == 3


def test_built_wheel_contains_templates_and_loads_via_importlib_from_temp_cwd(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    proc = subprocess.run(
        [
            "uv",
            "build",
            "--offline",
            "--no-build-isolation",
            "--python",
            sys.executable,
            "--wheel",
            "--out-dir",
            str(dist_dir),
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"uv build failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    wheels = list(dist_dir.glob("minimal_viable_cloud-*.whl"))
    assert len(wheels) == 1
    wheel_path = wheels[0]

    with zipfile.ZipFile(wheel_path) as zf:
        names = set(zf.namelist())

    expected_members = {
        "minimal_viable_cloud/__init__.py",
        "minimal_viable_cloud/__main__.py",
        "minimal_viable_cloud/cli.py",
        "minimal_viable_cloud/doctor.py",
        "minimal_viable_cloud/bootstrap.py",
        "minimal_viable_cloud/upstream_manifests.py",
        "minimal_viable_cloud/templates/__init__.py",
        "minimal_viable_cloud/templates/ci/manifests.lock",
        "minimal_viable_cloud/templates/iac/butane/fedora-coreos.bu.tftpl",
        "minimal_viable_cloud/templates/iac/cloud-init/ubuntu-core.yaml.tftpl",
        "minimal_viable_cloud/templates/iac/gitops/flux-infra.yaml.tftpl",
        "minimal_viable_cloud/templates/iac/gitops/flux-app.yaml.tftpl",
        "minimal_viable_cloud/templates/iac/terraform/main.tf",
        "minimal_viable_cloud/templates/manifests/base/kustomization.yaml",
        "minimal_viable_cloud/templates/manifests/infra/kustomization.yaml",
        "minimal_viable_cloud/templates/manifests/overlays/fedora-coreos-ha/kustomization.yaml",
        "minimal_viable_cloud/templates/manifests/overlays/nixos/kustomization.yaml",
        "minimal_viable_cloud/templates/manifests/overlays/ubuntu-core/kustomization.yaml",
    }
    missing = sorted(expected_members - names)
    assert not missing, f"Wheel missing expected members: {missing}"

    forbidden_fragments = (".terraform/", ".generated/", "airgap-bundle/", ".tfvars", ".tfstate", "proxmox_password")
    leaks = sorted(n for n in names if any(frag in n for frag in forbidden_fragments))
    assert not leaks, f"Wheel leaked forbidden/gitignored files: {leaks}"

    # Extract wheel into an isolated site-packages dir and run Python from a fresh cwd
    # with ONLY the extracted wheel on PYTHONPATH (not the repo checkout).
    site_dir = tmp_path / "site"
    with zipfile.ZipFile(wheel_path) as zf:
        zf.extractall(site_dir)

    outside_cwd = tmp_path / "outside-cwd"
    outside_cwd.mkdir()
    probe = (
        "from importlib import resources; "
        "from pathlib import Path; "
        "from minimal_viable_cloud.bootstrap import init_cluster; "
        "from minimal_viable_cloud.upstream_manifests import load_manifest_lock; "
        "root = resources.files('minimal_viable_cloud.templates'); "
        "assert root.joinpath('ci/manifests.lock').is_file(); "
        "assert root.joinpath('manifests/overlays/fedora-coreos-ha/kustomization.yaml').is_file(); "
        "assert root.joinpath('iac/gitops/flux-infra.yaml.tftpl').is_file(); "
        "pins = load_manifest_lock(); "
        "assert {'cnpg_operator', 'gateway_api'} <= set(pins); "
        "cfg = init_cluster(Path('demo-ha'), servers=3, os_choice='fedora-coreos'); "
        "assert cfg.os_variant == 'fedora-coreos-ha'; "
        "assert Path('demo-ha/manifests/infra/namespace.yaml').is_file(); "
        "print('WHEEL_IMPORTLIB_OK')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(site_dir)
    verify = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=outside_cwd,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert verify.returncode == 0, f"Wheel runtime check failed:\n{verify.stdout}\n{verify.stderr}"
    assert "WHEEL_IMPORTLIB_OK" in verify.stdout
