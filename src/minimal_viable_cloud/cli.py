"""Typer CLI entrypoint for `mvc` (`minimal-viable-cloud`)."""

from pathlib import Path
from typing import Annotated, Literal

import typer
from pydantic import ValidationError

from minimal_viable_cloud import __version__
from minimal_viable_cloud.bootstrap import (
    DEFAULT_OCI_REGISTRY,
    DEFAULT_OCI_TAG,
    CommandExecutionError,
    bootstrap_cluster,
    init_cluster,
    plan_cluster,
)
from minimal_viable_cloud.doctor import format_doctor_report, run_doctor
from minimal_viable_cloud.status import (
    DEFAULT_FLUX_NAMESPACE,
    DEFAULT_INGRESS_NAMESPACE,
    collect_cluster_status,
    format_cluster_status,
)
from minimal_viable_cloud.validate import format_validation_report, validate_manifests

OsOption = Literal["nixos", "fedora-coreos", "ubuntu-core"]

app = typer.Typer(
    name="mvc",
    help="Minimal Viable Cloud CLI for airgapped/on-prem Kubernetes with Istio and gitless Flux.",
    no_args_is_help=True,
)


@app.command("doctor")
def doctor_cmd(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON output."),
    ] = False,
) -> None:
    """Run preflight checks for required CLIs, gitless templates, and optional cloud credentials."""
    report = run_doctor()
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_doctor_report(report))

    if not report.ok:
        raise typer.Exit(code=1)


@app.command("init")
def init_cmd(
    directory: Annotated[
        Path,
        typer.Argument(help="Target directory to create for the new cluster."),
    ],
    servers: Annotated[
        int,
        typer.Option("--servers", min=1, help="Total server count (1, 2, 3, or N)."),
    ] = 1,
    os_choice: Annotated[
        OsOption,
        typer.Option("--os", help="Target immutable OS (nixos, fedora-coreos, or ubuntu-core)."),
    ] = "fedora-coreos",
    name: Annotated[
        str | None,
        typer.Option("--name", help="Cluster slug (defaults to sanitized directory name)."),
    ] = None,
    registry: Annotated[
        str,
        typer.Option("--registry", help="OCI registry host:port for gitless Flux artifacts."),
    ] = DEFAULT_OCI_REGISTRY,
    tag: Annotated[
        str,
        typer.Option("--tag", help="OCI artifact tag for mvc-infra and mvc-app."),
    ] = DEFAULT_OCI_TAG,
) -> None:
    """Initialize a new cluster directory from bundled IaC and Kustomize templates."""
    try:
        config = init_cluster(
            directory,
            servers=servers,
            os_choice=os_choice,
            name=name,
            oci_registry=registry,
            oci_tag=tag,
        )
    except (FileExistsError, ValueError, FileNotFoundError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"Initialized cluster '{config.name}' in {directory}")
    typer.echo(f"  os:            {config.os} (terraform variant: {config.os_variant})")
    typer.echo(
        f"  topology:      {config.servers} server(s) "
        f"({config.control_plane_count} control-plane, {config.worker_count} worker)"
    )
    typer.echo(f"  overlay:       {config.overlay}")
    typer.echo(f"  config:        {directory / 'cluster.yaml'}")
    typer.echo(f"  tfvars sample: {directory / 'terraform.tfvars.example.json'}")
    for warning in config.warnings:
        typer.echo(f"WARNING: {warning}", err=True)


@app.command("plan")
def plan_cmd(
    directory: Annotated[
        Path,
        typer.Argument(help="Initialized cluster directory containing cluster.yaml."),
    ],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print commands without executing them."),
    ] = False,
    plugin_dir: Annotated[
        Path | None,
        typer.Option("--plugin-dir", help="Offline OpenTofu provider plugin directory."),
    ] = None,
    var_file: Annotated[
        Path | None,
        typer.Option("--var-file", help="Path to Terraform variables JSON/tfvars file."),
    ] = None,
) -> None:
    """Run OpenTofu init and plan for an initialized cluster directory."""
    try:
        commands = plan_cluster(
            directory,
            dry_run=dry_run,
            plugin_dir=plugin_dir,
            var_file=var_file,
        )
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except CommandExecutionError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.returncode) from exc

    for cmd in commands:
        typer.echo(cmd)


@app.command("bootstrap")
def bootstrap_cmd(
    directory: Annotated[
        Path,
        typer.Argument(help="Initialized cluster directory containing cluster.yaml."),
    ],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print all commands without executing them."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Confirm infrastructure apply and Flux reconciliation."),
    ] = False,
    plugin_dir: Annotated[
        Path | None,
        typer.Option("--plugin-dir", help="Offline OpenTofu provider plugin directory."),
    ] = None,
    var_file: Annotated[
        Path | None,
        typer.Option("--var-file", help="Path to Terraform variables JSON/tfvars file."),
    ] = None,
    insecure_registry: Annotated[
        bool,
        typer.Option("--insecure-registry", help="Pass --insecure-registry to `flux push artifact`."),
    ] = False,
) -> None:
    """Provision infrastructure with OpenTofu and reconcile gitless Flux OCI artifacts."""
    try:
        commands = bootstrap_cluster(
            directory,
            dry_run=dry_run,
            yes=yes,
            plugin_dir=plugin_dir,
            var_file=var_file,
            insecure_registry=insecure_registry,
        )
    except PermissionError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except CommandExecutionError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.returncode) from exc

    for cmd in commands:
        typer.echo(cmd)


@app.command("status")
def status_cmd(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON output for automation/CI discovery."),
    ] = False,
    kubeconfig: Annotated[
        Path | None,
        typer.Option("--kubeconfig", help="Path to kubeconfig file (defaults to KUBECONFIG / ~/.kube/config)."),
    ] = None,
    namespace: Annotated[
        str,
        typer.Option("--namespace", help="Preferred namespace for the Istio ingress gateway Service."),
    ] = DEFAULT_INGRESS_NAMESPACE,
    flux_namespace: Annotated[
        str,
        typer.Option("--flux-namespace", help="Namespace containing Flux OCIRepository and Kustomization resources."),
    ] = DEFAULT_FLUX_NAMESPACE,
) -> None:
    """Discover the live Istio ingress endpoint, Ready node IPs, and Flux reconciliation state."""
    report = collect_cluster_status(
        kubeconfig=kubeconfig,
        namespace=namespace,
        flux_namespace=flux_namespace,
    )
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_cluster_status(report))

    if not report.ok:
        raise typer.Exit(code=1)


@app.command("validate")
def validate_cmd(
    path: Annotated[
        Path,
        typer.Argument(help="Kustomize directory or rendered YAML file to validate against MVC/Istio contracts."),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON output."),
    ] = False,
    require_istioctl: Annotated[
        bool,
        typer.Option("--require-istioctl", help="Fail if `istioctl` is not installed on PATH."),
    ] = False,
) -> None:
    """Validate downstream manifests offline against MVC conventions and bundled mvc-infra."""
    report = validate_manifests(path, require_istioctl=require_istioctl)
    if json_output:
        typer.echo(report.model_dump_json(indent=2))
    else:
        typer.echo(format_validation_report(report))

    if not report.ok:
        raise typer.Exit(code=1)


@app.command("version")
def version_cmd() -> None:
    """Print the installed minimal-viable-cloud version."""
    typer.echo(f"minimal-viable-cloud {__version__}")
