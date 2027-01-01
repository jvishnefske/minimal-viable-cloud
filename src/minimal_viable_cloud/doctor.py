"""Preflight environment and credential checks for `mvc doctor`."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from minimal_viable_cloud.templates import read_template_text

CheckStatus = Literal["OK", "FAIL", "SKIP"]

_MIN_PYTHON = (3, 11)
_FLUX_TEMPLATES = (
    "iac/gitops/flux-infra.yaml.tftpl",
    "iac/gitops/flux-app.yaml.tftpl",
)


class CheckResult(BaseModel):
    """Single preflight check outcome."""

    name: str
    status: CheckStatus
    detail: str
    hint: str = ""


class DoctorReport(BaseModel):
    """Aggregated `mvc doctor` preflight report."""

    ok: bool
    checks: list[CheckResult]


def check_python(version_info: tuple[int, int, int] | None = None) -> CheckResult:
    """Verify Python runtime meets the >=3.11 requirement."""
    ver = version_info or (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    ver_str = f"{ver[0]}.{ver[1]}.{ver[2]}"
    if ver[:2] >= _MIN_PYTHON:
        return CheckResult(name="python", status="OK", detail=f"Python {ver_str}")
    return CheckResult(
        name="python",
        status="FAIL",
        detail=f"Python {ver_str} is below minimum 3.11",
        hint="Install Python >= 3.11 or run via `uvx --python 3.11 ...`.",
    )


def check_tofu(path_env: str | None = None) -> CheckResult:
    """Check for OpenTofu (`tofu`) or Terraform (`terraform`) on PATH."""
    for binary in ("tofu", "terraform"):
        found = shutil.which(binary, path=path_env)
        if found:
            return CheckResult(name="tofu", status="OK", detail=f"Found {binary} at {found}")
    return CheckResult(
        name="tofu",
        status="FAIL",
        detail="Neither `tofu` nor `terraform` found on PATH",
        hint="Install OpenTofu (https://opentofu.org/docs/intro/install/) or enter `nix develop`.",
    )


def check_binary(
    name: str,
    *,
    required: bool,
    hint: str,
    path_env: str | None = None,
) -> CheckResult:
    """Check whether a required or optional CLI binary exists on PATH."""
    found = shutil.which(name, path=path_env)
    if found:
        return CheckResult(name=name, status="OK", detail=f"Found {name} at {found}")
    if required:
        return CheckResult(name=name, status="FAIL", detail=f"`{name}` not found on PATH", hint=hint)
    return CheckResult(name=name, status="SKIP", detail=f"Optional `{name}` not found on PATH", hint=hint)


def check_git_free() -> CheckResult:
    """Verify bundled Flux GitOps templates use gitless OCIRepository (no Git server required)."""
    try:
        contents = [read_template_text(rel) for rel in _FLUX_TEMPLATES]
    except FileNotFoundError as exc:
        return CheckResult(
            name="git-free",
            status="FAIL",
            detail=f"Bundled Flux templates missing: {exc}",
            hint="Reinstall `minimal-viable-cloud` so bundled templates are intact.",
        )

    for rel, text in zip(_FLUX_TEMPLATES, contents, strict=True):
        if "GitRepository" in text:
            return CheckResult(
                name="git-free",
                status="FAIL",
                detail=f"{rel} references GitRepository instead of gitless OCIRepository",
                hint="Replace GitRepository with Flux OCIRepository for gitless delivery.",
            )
        if "OCIRepository" not in text:
            return CheckResult(
                name="git-free",
                status="FAIL",
                detail=f"{rel} is missing an OCIRepository manifest",
                hint="Ensure Flux templates declare OCIRepository sources.",
            )

    return CheckResult(
        name="git-free",
        status="OK",
        detail="Gitless Flux OCIRepository templates verified (git binary not required)",
    )


def _has_package(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except ModuleNotFoundError:
        return False


def check_aws_creds(env: Mapping[str, str] | None = None, home: Path | None = None) -> CheckResult:
    """Check AWS credentials only when the optional `[aws]` extra (`boto3`) is installed."""
    if not _has_package("boto3"):
        return CheckResult(
            name="aws-creds",
            status="SKIP",
            detail="AWS extra not installed",
            hint="Install `minimal-viable-cloud[aws]` if deploying hybrid AWS resources.",
        )

    environ = os.environ if env is None else env
    user_home = Path.home() if home is None else home
    has_env_keys = bool(environ.get("AWS_ACCESS_KEY_ID") and environ.get("AWS_SECRET_ACCESS_KEY"))
    has_profile = bool(environ.get("AWS_PROFILE") or environ.get("AWS_WEB_IDENTITY_TOKEN_FILE"))
    has_files = (user_home / ".aws" / "credentials").is_file() or (user_home / ".aws" / "config").is_file()

    if has_env_keys or has_profile or has_files:
        return CheckResult(name="aws-creds", status="OK", detail="AWS credentials configuration detected")
    return CheckResult(
        name="aws-creds",
        status="FAIL",
        detail="AWS extra is installed but no AWS credentials were found",
        hint="Run `aws configure` or export AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY (or AWS_PROFILE).",
    )


def check_gcp_creds(env: Mapping[str, str] | None = None, home: Path | None = None) -> CheckResult:
    """Check GCP credentials only when the optional `[gcp]` extra is installed."""
    if not _has_package("google.cloud.compute_v1"):
        return CheckResult(
            name="gcp-creds",
            status="SKIP",
            detail="GCP extra not installed",
            hint="Install `minimal-viable-cloud[gcp]` if deploying hybrid GCP resources.",
        )

    environ = os.environ if env is None else env
    user_home = Path.home() if home is None else home
    creds_env = environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    has_env_file = bool(creds_env and Path(creds_env).is_file())
    adc_path = user_home / ".config" / "gcloud" / "application_default_credentials.json"

    if has_env_file or adc_path.is_file():
        return CheckResult(name="gcp-creds", status="OK", detail="GCP credentials configuration detected")
    return CheckResult(
        name="gcp-creds",
        status="FAIL",
        detail="GCP extra is installed but no GCP credentials were found",
        hint="Run `gcloud auth application-default login` or set GOOGLE_APPLICATION_CREDENTIALS.",
    )


def check_azure_creds(env: Mapping[str, str] | None = None, home: Path | None = None) -> CheckResult:
    """Check Azure credentials only when the optional `[azure]` extra is installed."""
    if not _has_package("azure.mgmt.compute"):
        return CheckResult(
            name="azure-creds",
            status="SKIP",
            detail="Azure extra not installed",
            hint="Install `minimal-viable-cloud[azure]` if deploying hybrid Azure resources.",
        )

    environ = os.environ if env is None else env
    user_home = Path.home() if home is None else home
    has_sp = bool(
        environ.get("AZURE_CLIENT_ID") and environ.get("AZURE_TENANT_ID") and environ.get("AZURE_CLIENT_SECRET")
    )
    has_cli_profile = (user_home / ".azure" / "azureProfile.json").is_file()

    if has_sp or has_cli_profile:
        return CheckResult(name="azure-creds", status="OK", detail="Azure credentials configuration detected")
    return CheckResult(
        name="azure-creds",
        status="FAIL",
        detail="Azure extra is installed but no Azure credentials were found",
        hint="Run `az login` or export AZURE_CLIENT_ID, AZURE_TENANT_ID, and AZURE_CLIENT_SECRET.",
    )


def run_doctor(
    *,
    path_env: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    python_version: tuple[int, int, int] | None = None,
) -> DoctorReport:
    """Execute all preflight checks and return a structured report."""
    checks = [
        check_python(python_version),
        check_tofu(path_env=path_env),
        check_binary(
            "kubectl",
            required=True,
            hint="Install kubectl (https://kubernetes.io/docs/tasks/tools/) or enter `nix develop`.",
            path_env=path_env,
        ),
        check_binary(
            "flux",
            required=True,
            hint="Install Flux CLI (https://fluxcd.io/flux/installation/) or enter `nix develop`.",
            path_env=path_env,
        ),
        check_binary(
            "istioctl",
            required=False,
            hint=(
                "Needed by `mvc bootstrap` to render Istio into the mvc-infra artifact, and for mesh analysis:"
                " install istioctl or run `nix shell nixpkgs#istioctl`."
            ),
            path_env=path_env,
        ),
        check_binary(
            "ssh",
            required=True,
            hint="Install OpenSSH client (`openssh-client`) or enter `nix develop`.",
            path_env=path_env,
        ),
        check_git_free(),
        check_aws_creds(env=env, home=home),
        check_gcp_creds(env=env, home=home),
        check_azure_creds(env=env, home=home),
    ]
    return DoctorReport(ok=all(item.status != "FAIL" for item in checks), checks=checks)


def format_doctor_report(report: DoctorReport) -> str:
    """Render a human-readable summary of doctor check results."""
    lines: list[str] = []
    for item in report.checks:
        tag = f"[{item.status}]"
        line = f"{tag:<6} {item.name:<12} {item.detail}"
        if item.hint and item.status != "OK":
            line = f"{line} (hint: {item.hint})"
        lines.append(line)
    summary = "PASS" if report.ok else "FAIL"
    lines.append(f"Summary: {summary} ({len(report.checks)} checks)")
    return "\n".join(lines)
