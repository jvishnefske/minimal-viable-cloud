"""Cluster scaffolding (`mvc init`) and orchestration (`mvc plan`, `mvc bootstrap`)."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from minimal_viable_cloud.infra_artifact import INFRA_KUSTOMIZATIONS, platform_for_os
from minimal_viable_cloud.templates import copy_templates_tree, read_template_text

OsChoice = Literal["nixos", "fedora-coreos", "ubuntu-core"]
OsVariant = Literal["nixos", "fedora-coreos", "fedora-coreos-ha", "ubuntu-core"]

SUPPORTED_OS_CHOICES: tuple[OsChoice, ...] = ("nixos", "fedora-coreos", "ubuntu-core")
DEFAULT_OCI_REGISTRY = "registry.internal:5000"
DEFAULT_OCI_TAG = "v0.1.0"
CLUSTER_CONFIG_FILE = "cluster.yaml"
EXAMPLE_TFVARS_FILE = "terraform.tfvars.example.json"
DEFAULT_TFVARS_FILE = "terraform.tfvars.json"
FLUX_INFRA_TEMPLATE = "iac/gitops/flux-infra.yaml.tftpl"
FLUX_APP_TEMPLATE = "iac/gitops/flux-app.yaml.tftpl"
_FEDORA_COREOS = "fedora-coreos"
_FEDORA_COREOS_HA = "fedora-coreos-ha"
_TOFU_INPUT_FALSE = "-input=false"
_RENDERED_DIR_NAME = ".rendered"
_NAME_CLEAN_RE = re.compile(r"[^a-z0-9-]+")


class CommandExecutionError(RuntimeError):
    """Raised when an external CLI command exits with a non-zero return code."""

    def __init__(self, command: list[str], returncode: int) -> None:
        self.command = command
        self.returncode = returncode
        super().__init__(f"Command failed with exit code {returncode}: {shlex.join(command)}")


class ClusterConfig(BaseModel):
    """Validated cluster definition persisted in `cluster.yaml`."""

    schema_version: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    os: OsChoice
    os_variant: OsVariant
    servers: int = Field(ge=1)
    control_plane_count: int = Field(ge=1)
    worker_count: int = Field(ge=0)
    overlay: str = Field(min_length=1)
    oci_registry: str = Field(default=DEFAULT_OCI_REGISTRY, min_length=1)
    oci_tag: str = Field(default=DEFAULT_OCI_TAG, min_length=1)
    terraform_dir: str = "iac/terraform"
    tfvars_file: str = DEFAULT_TFVARS_FILE
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_node_counts(self) -> ClusterConfig:
        if self.control_plane_count + self.worker_count != self.servers:
            raise ValueError(
                f"control_plane_count ({self.control_plane_count}) + worker_count ({self.worker_count}) "
                f"must equal servers ({self.servers})"
            )
        return self


def sanitize_cluster_name(raw_name: str) -> str:
    """Convert an arbitrary directory or user-supplied name into a valid cluster slug."""
    slug = _NAME_CLEAN_RE.sub("-", raw_name.strip().lower()).strip("-")
    if not slug or not slug[0].isalnum():
        return "mvc-cluster"
    return slug


def resolve_topology(servers: int, os_choice: OsChoice) -> tuple[OsVariant, str, int, int, list[str]]:
    """Map requested server count and OS choice to Terraform variant, overlay, counts, and warnings."""
    if servers < 1:
        raise ValueError("servers must be >= 1")

    warnings: list[str] = []
    if servers == 1:
        return os_choice, f"manifests/overlays/{os_choice}", 1, 0, warnings

    if servers == 2:
        warnings.append(
            "2-server topology has NO etcd quorum (requires 2/2; losing either server halts cluster writes). "
            "Use 1 server for non-HA dev/lab or 3 servers for HA."
        )
        return os_choice, f"manifests/overlays/{os_choice}", 1, 1, warnings

    control_plane = 3
    workers = servers - 3

    if os_choice == _FEDORA_COREOS:
        os_variant: OsVariant = _FEDORA_COREOS_HA
        overlay = f"manifests/overlays/{_FEDORA_COREOS_HA}"
    else:
        os_variant = os_choice
        overlay = f"manifests/overlays/{os_choice}"
        warnings.append(
            f"Automated 3-node embedded-etcd Terraform HA currently targets '{_FEDORA_COREOS_HA}'; "
            f"'{os_choice}' uses its single-node module/overlay today."
        )

    if workers > 0:
        warnings.append(
            f"Topology plans {control_plane} control-plane servers + {workers} worker node(s); "
            "provision workers as k3s agents until the dedicated Terraform worker module lands."
        )

    return os_variant, overlay, control_plane, workers, warnings


def build_example_tfvars(config: ClusterConfig) -> dict[str, object]:
    """Generate a placeholder-only `terraform.tfvars.example.json` payload (no secrets)."""
    payload: dict[str, object] = {
        # HA is a node count of the one fedora_coreos module, not a separate Terraform variant.
        "os_variant": config.os,
        "proxmox_endpoint": "https://<PVE_HOST>:8006/api2/json",
        "proxmox_username": "root@pam",
        "proxmox_password_file": "/path/to/proxmox_password.txt",
        "proxmox_node": "<PVE_NODE_NAME>",
        "proxmox_ssh_host": "<PVE_HOST>",
        "proxmox_ssh_port": 22,
        "ceph_storage_id": "vm-pool",
        "template_vm_id": 901,
        "vm_id": 201,
        "vm_name": f"{config.name}-1",
        "vm_ip": "<VM_IP>",
        "vm_mac": "52:54:00:12:34:10",
        "vm_memory_mb": 3584 if config.servers >= 3 else 4608,
        "vm_cpus": 2 if config.servers >= 3 else 4,
        "ssh_private_key_path": "/path/to/id_ed25519",
        "ssh_public_key_path": "/path/to/id_ed25519.pub",
        "airgap_http_base": "https://<AIRGAP_HOST>:8090/airgap",
        "airgap_ca_pem": "-----BEGIN CERTIFICATE-----\n<REPLACE_WITH_AIRGAP_CA_PEM>\n-----END CERTIFICATE-----\n",
        "airgap_dns_server": "<AIRGAP_DNS_IP>",
        "oci_images": ["mvc-time-services.tar"],
        "work_dir": f"./.mvc-work/{config.name}",
    }

    if config.os_variant == _FEDORA_COREOS_HA:
        payload["node_count"] = 3
        payload["ha_nodes"] = [
            {"vm_id": 201, "name": f"{config.name}-1", "ip": "<NODE_1_IP>", "mac": "52:54:00:12:34:11"},
            {"vm_id": 202, "name": f"{config.name}-2", "ip": "<NODE_2_IP>", "mac": "52:54:00:12:34:12"},
            {"vm_id": 203, "name": f"{config.name}-3", "ip": "<NODE_3_IP>", "mac": "52:54:00:12:34:13"},
        ]

    return payload


def render_flux_manifest(template_rel_path: str, *, oci_registry: str, oci_repo: str, oci_tag: str) -> str:
    """Substitute Flux OCI template placeholders from bundled `.tftpl` files."""
    raw = read_template_text(template_rel_path)
    return raw.replace("${oci_registry}", oci_registry).replace("${oci_repo}", oci_repo).replace("${oci_tag}", oci_tag)


def init_cluster(
    target_dir: Path,
    *,
    servers: int,
    os_choice: OsChoice,
    name: str | None = None,
    oci_registry: str = DEFAULT_OCI_REGISTRY,
    oci_tag: str = DEFAULT_OCI_TAG,
) -> ClusterConfig:
    """Scaffold a new cluster workspace from bundled templates. Refuses to overwrite non-empty targets."""
    if target_dir.is_file():
        raise FileExistsError(f"Refusing to overwrite existing file: {target_dir}")
    if target_dir.exists() and any(target_dir.iterdir()):
        raise FileExistsError(f"Refusing to overwrite non-empty directory: {target_dir}")

    os_variant, overlay, cp_count, worker_count, warnings = resolve_topology(servers, os_choice)
    cluster_name = sanitize_cluster_name(name or target_dir.name)
    config = ClusterConfig(
        name=cluster_name,
        os=os_choice,
        os_variant=os_variant,
        servers=servers,
        control_plane_count=cp_count,
        worker_count=worker_count,
        overlay=overlay,
        oci_registry=oci_registry,
        oci_tag=oci_tag,
        warnings=warnings,
    )

    target_dir.mkdir(parents=True, exist_ok=True)
    copy_templates_tree("iac", target_dir / "iac")
    copy_templates_tree("manifests", target_dir / "manifests")

    gitops_dir = target_dir / "gitops"
    gitops_dir.mkdir(parents=True, exist_ok=True)
    (gitops_dir / "flux-infra.yaml").write_text(
        render_flux_manifest(
            FLUX_INFRA_TEMPLATE,
            oci_registry=config.oci_registry,
            oci_repo="mvc-infra",
            oci_tag=config.oci_tag,
        ),
        encoding="utf-8",
    )
    (gitops_dir / "flux-app.yaml").write_text(
        render_flux_manifest(
            FLUX_APP_TEMPLATE,
            oci_registry=config.oci_registry,
            oci_repo="mvc-app",
            oci_tag=config.oci_tag,
        ),
        encoding="utf-8",
    )

    (target_dir / CLUSTER_CONFIG_FILE).write_text(
        yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )
    (target_dir / EXAMPLE_TFVARS_FILE).write_text(
        json.dumps(build_example_tfvars(config), indent=2) + "\n",
        encoding="utf-8",
    )
    return config


def load_cluster_config(cluster_dir: Path) -> ClusterConfig:
    """Read and validate `cluster.yaml` inside `cluster_dir`."""
    config_path = cluster_dir / CLUSTER_CONFIG_FILE
    if not config_path.is_file():
        raise FileNotFoundError(f"Cluster config not found at {config_path}. Run `mvc init {cluster_dir}` first.")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return ClusterConfig.model_validate(raw)


def detect_tofu_binary(path_env: str | None = None) -> str:
    """Return `tofu` if available, else `terraform` if available, else default `tofu`."""
    if shutil.which("tofu", path=path_env):
        return "tofu"
    if shutil.which("terraform", path=path_env):
        return "terraform"
    return "tofu"


def resolve_var_file(
    cluster_dir: Path,
    config: ClusterConfig,
    var_file: Path | None,
    *,
    dry_run: bool,
) -> Path:
    """Resolve the Terraform var-file path, validating existence unless in `--dry-run` mode."""
    resolved = var_file if var_file is not None else (cluster_dir / config.tfvars_file)
    if not dry_run and not resolved.is_file():
        raise FileNotFoundError(
            f"Terraform var-file not found at {resolved}. "
            f"Copy {cluster_dir / EXAMPLE_TFVARS_FILE} to {resolved} and populate environment-specific values."
        )
    return resolved


def _tofu_init_cmd(tofu_bin: str, tf_dir: Path, plugin_dir: Path | None) -> list[str]:
    cmd = [tofu_bin, f"-chdir={tf_dir}", "init", _TOFU_INPUT_FALSE]
    if plugin_dir is not None:
        cmd.append(f"-plugin-dir={plugin_dir}")
    return cmd


def build_plan_commands(
    cluster_dir: Path,
    config: ClusterConfig,
    *,
    var_file: Path,
    plugin_dir: Path | None = None,
    tofu_bin: str = "tofu",
) -> list[list[str]]:
    """Construct the ordered OpenTofu init and plan commands."""
    tf_dir = cluster_dir / config.terraform_dir
    return [
        _tofu_init_cmd(tofu_bin, tf_dir, plugin_dir),
        [tofu_bin, f"-chdir={tf_dir}", "plan", _TOFU_INPUT_FALSE, f"-var-file={var_file}"],
    ]


def build_bootstrap_commands(
    cluster_dir: Path,
    config: ClusterConfig,
    *,
    var_file: Path,
    plugin_dir: Path | None = None,
    insecure_registry: bool = False,
    tofu_bin: str = "tofu",
) -> list[list[str]]:
    """Construct the ordered OpenTofu apply + gitless Flux OCI bootstrap commands."""
    tf_dir = cluster_dir / config.terraform_dir
    render_root = cluster_dir / _RENDERED_DIR_NAME
    infra_dir = render_root / "infra"
    app_dir = render_root / "app"
    insecure_flags = ["--insecure-registry"] if insecure_registry else []

    return [
        _tofu_init_cmd(tofu_bin, tf_dir, plugin_dir),
        [tofu_bin, f"-chdir={tf_dir}", "apply", _TOFU_INPUT_FALSE, "-auto-approve", f"-var-file={var_file}"],
        # Istio CRDs + istiod + platform in one artifact; Flux installs them in order.
        [
            sys.executable,
            "-m",
            "minimal_viable_cloud.infra_artifact",
            str(cluster_dir / "manifests"),
            str(infra_dir),
            "--platform",
            platform_for_os(config.os_variant),
        ],
        ["kubectl", "kustomize", str(cluster_dir / config.overlay), "-o", str(app_dir / "all.yaml")],
        [
            "flux",
            "push",
            "artifact",
            f"oci://{config.oci_registry}/mvc-infra:{config.oci_tag}",
            f"--path={infra_dir}",
            "--source=gitless://minimal-viable-cloud",
            f"--revision={config.oci_tag}",
            *insecure_flags,
        ],
        [
            "flux",
            "push",
            "artifact",
            f"oci://{config.oci_registry}/mvc-app:{config.oci_tag}",
            f"--path={app_dir}",
            "--source=gitless://minimal-viable-cloud",
            f"--revision={config.oci_tag}",
            *insecure_flags,
        ],
        ["kubectl", "apply", "-f", str(cluster_dir / "gitops" / "flux-infra.yaml")],
        ["kubectl", "apply", "-f", str(cluster_dir / "gitops" / "flux-app.yaml")],
        ["flux", "reconcile", "source", "oci", "mvc-infra", "--timeout=3m"],
        *(["flux", "reconcile", "kustomization", name, "--timeout=5m"] for name in INFRA_KUSTOMIZATIONS),
        ["flux", "reconcile", "source", "oci", "mvc-app", "--timeout=3m"],
        ["flux", "reconcile", "kustomization", "mvc-app", "--with-source", "--timeout=5m"],
    ]


def run_commands(
    commands: list[list[str]],
    *,
    dry_run: bool,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    """Format and optionally execute a sequence of commands."""
    formatted = [shlex.join(cmd) for cmd in commands]
    if dry_run:
        return formatted

    exec_runner = subprocess.run if runner is None else runner
    for cmd in commands:
        result = exec_runner(cmd, check=False)
        if result.returncode != 0:
            raise CommandExecutionError(cmd, result.returncode)
    return formatted


def plan_cluster(
    cluster_dir: Path,
    *,
    dry_run: bool = False,
    plugin_dir: Path | None = None,
    var_file: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    """Run (or print in `--dry-run` mode) OpenTofu init and plan for a cluster directory."""
    config = load_cluster_config(cluster_dir)
    resolved_var_file = resolve_var_file(cluster_dir, config, var_file, dry_run=dry_run)
    commands = build_plan_commands(
        cluster_dir,
        config,
        var_file=resolved_var_file,
        plugin_dir=plugin_dir,
        tofu_bin=detect_tofu_binary(),
    )
    return run_commands(commands, dry_run=dry_run, runner=runner)


def bootstrap_cluster(
    cluster_dir: Path,
    *,
    dry_run: bool = False,
    yes: bool = False,
    plugin_dir: Path | None = None,
    var_file: Path | None = None,
    insecure_registry: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    """Run (or print in `--dry-run` mode) OpenTofu apply + gitless Flux OCI bootstrap."""
    if not dry_run and not yes:
        raise PermissionError(
            "Refusing to bootstrap without `--yes`. Re-run with `--dry-run` to inspect commands or `--yes` to apply."
        )

    config = load_cluster_config(cluster_dir)
    resolved_var_file = resolve_var_file(cluster_dir, config, var_file, dry_run=dry_run)
    if not dry_run:
        (cluster_dir / _RENDERED_DIR_NAME / "infra").mkdir(parents=True, exist_ok=True)
        (cluster_dir / _RENDERED_DIR_NAME / "app").mkdir(parents=True, exist_ok=True)

    commands = build_bootstrap_commands(
        cluster_dir,
        config,
        var_file=resolved_var_file,
        plugin_dir=plugin_dir,
        insecure_registry=insecure_registry,
        tofu_bin=detect_tofu_binary(),
    )
    return run_commands(commands, dry_run=dry_run, runner=runner)
