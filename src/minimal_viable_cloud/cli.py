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
from minimal_viable_cloud.preview import (
    DEFAULT_CLUSTER_NAME,
    DEFAULT_WAIT_TIMEOUT,
    run_preview,
)
from minimal_viable_cloud.status import (
    DEFAULT_FLUX_NAMESPACE,
    DEFAULT_INGRESS_NAMESPACE,
    DEFAULT_STATUS_TITLE,
    ClusterStatus,
    ProbeTarget,
    collect_cluster_status,
    format_cluster_status,
    format_cluster_status_markdown,
    load_probe_file,
    parse_duration_seconds,
    parse_probe_spec,
)
from minimal_viable_cloud.validate import (
    DEFAULT_VALIDATE_TITLE,
    format_validation_report,
    format_validation_report_markdown,
    validate_manifests,
)

OsOption = Literal["nixos", "fedora-coreos", "ubuntu-core"]
OutputFormat = Literal["text", "json", "markdown"]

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
    typer.echo(f"  os:            {config.os} (variant: {config.os_variant})")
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


def _resolve_probes(probe: list[str] | None, probe_file: Path | None) -> list[ProbeTarget]:
    targets: list[ProbeTarget] = []
    for raw_entry in probe or []:
        for item in raw_entry.replace("\n", ",").split(","):
            cleaned = item.strip()
            if cleaned:
                targets.append(parse_probe_spec(cleaned))
    if probe_file is not None:
        targets.extend(load_probe_file(probe_file))
    return targets


def _write_optional_markdown(markdown_out: Path | None, content: str) -> None:
    if markdown_out is None:
        return
    markdown_out.parent.mkdir(parents=True, exist_ok=True)
    markdown_out.write_text(content, encoding="utf-8")


@app.command("status")
def status_cmd(
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON output (alias for --format json)."),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format: text, json, or markdown."),
    ] = "text",
    title: Annotated[
        str,
        typer.Option("--title", help="Heading title used for markdown output."),
    ] = DEFAULT_STATUS_TITLE,
    markdown_out: Annotated[
        Path | None,
        typer.Option("--markdown-out", help="Optional file path to also write rendered Markdown."),
    ] = None,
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
    workload_namespace: Annotated[
        list[str] | None,
        typer.Option(
            "--workload-namespace", help="Namespace(s) to inspect for workloads (repeatable/comma-separated)."
        ),
    ] = None,
    analyze: Annotated[
        bool,
        typer.Option("--analyze/--no-analyze", help="Run live `istioctl analyze --all-namespaces` if available."),
    ] = False,
    allow_missing_flux: Annotated[
        bool,
        typer.Option("--allow-missing-flux/--no-allow-missing-flux", help="Do not fail when Flux CRDs are absent."),
    ] = False,
    probe: Annotated[
        list[str] | None,
        typer.Option("--probe", help="Host or URL to probe through Istio ingress (repeatable/comma-separated)."),
    ] = None,
    probe_file: Annotated[
        Path | None,
        typer.Option("--probe-file", help="TSV file (`name<TAB>url`) of routes to probe through Istio ingress."),
    ] = None,
    wait_timeout: Annotated[
        str,
        typer.Option(
            "--wait-timeout",
            help="Max wait for transiently reconciling or dependency-waiting Flux Kustomizations (e.g. 90s; 0s = snapshot).",
        ),
    ] = "0s",
) -> None:
    """Discover the live Istio ingress endpoint, workloads, mesh state, Flux status, and HTTP probes."""
    try:
        probe_targets = _resolve_probes(probe, probe_file)
        flux_wait_s = parse_duration_seconds(wait_timeout)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    report = collect_cluster_status(
        kubeconfig=kubeconfig,
        namespace=namespace,
        flux_namespace=flux_namespace,
        workload_namespaces=workload_namespace,
        analyze=analyze,
        allow_missing_flux=allow_missing_flux,
        flux_wait_timeout=flux_wait_s,
        probes=probe_targets,
    )
    rendered_md = format_cluster_status_markdown(report, title=title)
    _write_optional_markdown(markdown_out, rendered_md)

    effective_format: OutputFormat = "json" if json_output else output_format
    if effective_format == "json":
        typer.echo(report.model_dump_json(indent=2))
    elif effective_format == "markdown":
        typer.echo(rendered_md, nl=False)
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
        typer.Option("--json", help="Emit machine-readable JSON output (alias for --format json)."),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format: text, json, or markdown."),
    ] = "text",
    title: Annotated[
        str,
        typer.Option("--title", help="Heading title used for markdown output."),
    ] = DEFAULT_VALIDATE_TITLE,
    markdown_out: Annotated[
        Path | None,
        typer.Option("--markdown-out", help="Optional file path to also write rendered Markdown."),
    ] = None,
    require_istioctl: Annotated[
        bool,
        typer.Option("--require-istioctl", help="Fail if `istioctl` is not installed on PATH."),
    ] = False,
) -> None:
    """Validate downstream manifests offline against MVC conventions and bundled mvc-infra."""
    report = validate_manifests(path, require_istioctl=require_istioctl)
    rendered_md = format_validation_report_markdown(report, title=title)
    _write_optional_markdown(markdown_out, rendered_md)

    effective_format: OutputFormat = "json" if json_output else output_format
    if effective_format == "json":
        typer.echo(report.model_dump_json(indent=2))
    elif effective_format == "markdown":
        typer.echo(rendered_md, nl=False)
    else:
        typer.echo(format_validation_report(report))

    if not report.ok:
        raise typer.Exit(code=1)


@app.command("preview")
def preview_cmd(
    path: Annotated[
        Path,
        typer.Argument(help="Kustomize directory or YAML file to preview on an ephemeral kind+Istio cluster."),
    ],
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON output (alias for --format json)."),
    ] = False,
    output_format: Annotated[
        OutputFormat,
        typer.Option("--format", help="Output format: text, json, or markdown."),
    ] = "text",
    title: Annotated[
        str,
        typer.Option("--title", help="Heading title used for markdown output."),
    ] = "MVC Cloud Status (pre-merge)",
    markdown_out: Annotated[
        Path | None,
        typer.Option("--markdown-out", help="Optional file path to also write rendered Markdown."),
    ] = None,
    workload_namespace: Annotated[
        list[str] | None,
        typer.Option("--workload-namespace", help="Namespace(s) to inspect (auto-detected if omitted)."),
    ] = None,
    probe: Annotated[
        list[str] | None,
        typer.Option("--probe", help="Host or URL to probe through Istio ingress (repeatable/comma-separated)."),
    ] = None,
    probe_file: Annotated[
        Path | None,
        typer.Option("--probe-file", help="TSV file (`name<TAB>url`) of routes to probe through Istio ingress."),
    ] = None,
    include_observability: Annotated[
        bool,
        typer.Option(
            "--include-observability/--no-include-observability", help="Install full mvc-infra observability."
        ),
    ] = False,
    wait_timeout: Annotated[
        str,
        typer.Option("--wait-timeout", help="Max rollout wait timeout per workload (e.g. 180s)."),
    ] = DEFAULT_WAIT_TIMEOUT,
    keep_cluster: Annotated[
        bool,
        typer.Option("--keep-cluster/--no-keep-cluster", help="Leave the ephemeral kind cluster running after exit."),
    ] = False,
    cluster_name: Annotated[
        str,
        typer.Option("--cluster-name", help="Name of the ephemeral kind cluster."),
    ] = DEFAULT_CLUSTER_NAME,
    tools_dir: Annotated[
        Path | None,
        typer.Option("--tools-dir", help="Directory for caching pinned kind/istioctl/kubectl binaries."),
    ] = None,
    load_image: Annotated[
        list[str] | None,
        typer.Option(
            "--load-image",
            help="Image in the local Docker daemon to load into the kind cluster (repeatable/comma-separated).",
        ),
    ] = None,
) -> None:
    """Spin up an ephemeral kind+Istio cluster, deploy manifests, and report live Cloud Status."""
    try:
        probe_targets = _resolve_probes(probe, probe_file)
        report = run_preview(
            path,
            workload_namespaces=workload_namespace,
            probes=probe_targets,
            include_observability=include_observability,
            wait_timeout=wait_timeout,
            keep_cluster=keep_cluster,
            cluster_name=cluster_name,
            tools_dir=tools_dir,
            load_images=load_image,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        report = ClusterStatus(ok=False, errors=[str(exc)])

    rendered_md = format_cluster_status_markdown(report, title=title)
    _write_optional_markdown(markdown_out, rendered_md)

    effective_format: OutputFormat = "json" if json_output else output_format
    if effective_format == "json":
        typer.echo(report.model_dump_json(indent=2))
    elif effective_format == "markdown":
        typer.echo(rendered_md, nl=False)
    else:
        typer.echo(format_cluster_status(report))

    if not report.ok:
        raise typer.Exit(code=1)


@app.command("version")
def version_cmd() -> None:
    """Print the installed minimal-viable-cloud version."""
    typer.echo(f"minimal-viable-cloud {__version__}")
