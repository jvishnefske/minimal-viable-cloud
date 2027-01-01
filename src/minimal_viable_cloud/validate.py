"""Offline contract validation for downstream MVC Kustomize/YAML manifests (`mvc validate`)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from minimal_viable_cloud.status import CLOUD_STATUS_MARKER
from minimal_viable_cloud.templates import get_templates_root

DEFAULT_VALIDATE_TITLE = "MVC Manifest Validation"

CheckStatus = Literal["OK", "FAIL", "SKIP"]
CommandRunner = Callable[..., subprocess.CompletedProcess[str]]

_WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"})
_SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease", "flux-system", "istio-system"})
_UNNAMED = "<unnamed>"
AMBIENT_LABEL = "istio.io/dataplane-mode"


class ValidationCheck(BaseModel):
    """Single validation check result."""

    name: str
    status: CheckStatus
    detail: str


class ValidationReport(BaseModel):
    """Structured output for `mvc validate --json`."""

    ok: bool
    path: str
    document_count: int = 0
    checks: list[ValidationCheck] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


def _render_kustomize(target: Path, *, runner: CommandRunner) -> tuple[str | None, str | None]:
    cmd = ["kubectl", "kustomize", str(target)]
    result = runner(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
        return None, f"`{' '.join(cmd)}` failed: {detail}"
    return result.stdout, None


def render_target_yaml(target: Path, *, runner: CommandRunner) -> tuple[str | None, str | None]:
    """Render a Kustomize directory or read a single YAML manifest file."""
    if not target.exists():
        return None, f"Path does not exist: {target}"
    if target.is_file():
        return target.read_text(encoding="utf-8"), None
    return _render_kustomize(target, runner=runner)


def _extract_containers(doc: dict[str, Any]) -> list[dict[str, Any]]:
    spec = doc.get("spec") or {}
    if doc.get("kind") == "CronJob":
        pod_spec = ((spec.get("jobTemplate") or {}).get("spec") or {}).get("template", {}).get("spec") or {}
    else:
        pod_spec = (spec.get("template") or {}).get("spec") or {}
    containers = list(pod_spec.get("containers") or []) + list(pod_spec.get("initContainers") or [])
    return [c for c in containers if isinstance(c, dict)]


def _is_image_pinned(image: str) -> bool:
    if "@" in image:
        return True
    last_segment = image.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return False
    tag = last_segment.rsplit(":", 1)[-1].strip()
    return bool(tag) and tag != "latest"


def check_gitless(docs: list[dict[str, Any]]) -> ValidationCheck:
    """Reject Flux GitRepository resources to enforce gitless OCI delivery."""
    bad = [str((d.get("metadata") or {}).get("name") or _UNNAMED) for d in docs if d.get("kind") == "GitRepository"]
    if bad:
        return ValidationCheck(
            name="gitless",
            status="FAIL",
            detail=f"Found GitRepository resource(s): {', '.join(bad)} (use OCIRepository)",
        )
    return ValidationCheck(name="gitless", status="OK", detail="No GitRepository resources found")


def check_pinned_images(docs: list[dict[str, Any]]) -> ValidationCheck:
    """Verify every workload container image is pinned by tag (not :latest) or digest."""
    unpinned: list[str] = []
    for doc in docs:
        if doc.get("kind") not in _WORKLOAD_KINDS:
            continue
        workload = f"{doc['kind']}/{(doc.get('metadata') or {}).get('name', _UNNAMED)}"
        for container in _extract_containers(doc):
            image = str(container.get("image") or "").strip()
            if not image or not _is_image_pinned(image):
                unpinned.append(f"{workload} ({container.get('name', '?')}: {image or '<empty>'})")
    if unpinned:
        return ValidationCheck(
            name="pinned-images",
            status="FAIL",
            detail=f"Unpinned or :latest image(s): {', '.join(unpinned)}",
        )
    return ValidationCheck(name="pinned-images", status="OK", detail="All workload images are pinned")


def _invalid_service_ports(doc: dict[str, Any]) -> list[str]:
    svc_name = str((doc.get("metadata") or {}).get("name") or _UNNAMED)
    bad: list[str] = []
    for port in (doc.get("spec") or {}).get("ports") or []:
        if not isinstance(port, dict):
            continue
        pname = str(port.get("name") or "")
        pnum = port.get("port")
        if not (pname == "http" or pname.startswith("http") or pnum == 80):
            continue
        valid_name = pname == "http" or pname.startswith("http-")
        if not valid_name or port.get("appProtocol") != "http":
            bad.append(f"Service/{svc_name} port {pnum} (name={pname!r}, appProtocol={port.get('appProtocol')!r})")
    return bad


def check_istio_ports(docs: list[dict[str, Any]]) -> ValidationCheck:
    """Verify HTTP Service ports declare `http`/`http-*` names and `appProtocol: http`."""
    bad = [item for doc in docs if doc.get("kind") == "Service" for item in _invalid_service_ports(doc)]
    if bad:
        return ValidationCheck(
            name="istio-ports",
            status="FAIL",
            detail=f"HTTP Service port(s) missing `http`/`http-*` name or `appProtocol: http`: {', '.join(bad)}",
        )
    return ValidationCheck(name="istio-ports", status="OK", detail="All HTTP Service ports follow Istio conventions")


def namespace_in_mesh(labels: dict[str, Any]) -> bool:
    """A Namespace joins the mesh via ambient mode (MVC default) or legacy sidecar injection."""
    return labels.get(AMBIENT_LABEL) == "ambient" or labels.get("istio-injection") == "enabled"


def check_namespace_mesh(docs: list[dict[str, Any]]) -> ValidationCheck:
    """Verify declared application Namespaces join the Istio mesh (ambient, or legacy sidecars)."""
    missing: list[str] = []
    for doc in docs:
        if doc.get("kind") != "Namespace":
            continue
        meta = doc.get("metadata") or {}
        name = str(meta.get("name") or _UNNAMED)
        if name in _SYSTEM_NAMESPACES:
            continue
        if not namespace_in_mesh(meta.get("labels") or {}):
            missing.append(name)
    if missing:
        return ValidationCheck(
            name="istio-mesh",
            status="FAIL",
            detail=f"Namespace(s) missing label `{AMBIENT_LABEL}: ambient`: {', '.join(missing)}",
        )
    return ValidationCheck(
        name="istio-mesh",
        status="OK",
        detail="All declared application namespaces join the Istio mesh",
    )


def run_istioctl_analyze(
    app_yaml: str,
    *,
    runner: CommandRunner,
    require_istioctl: bool = False,
    istioctl_bin: str | None = None,
) -> ValidationCheck:
    """Analyze rendered manifests together with bundled `manifests/infra` via `istioctl analyze`."""
    binary = istioctl_bin if istioctl_bin is not None else shutil.which("istioctl")
    if not binary:
        if require_istioctl:
            return ValidationCheck(
                name="istioctl-analyze",
                status="FAIL",
                detail="`istioctl` not found on PATH (--require-istioctl set)",
            )
        return ValidationCheck(
            name="istioctl-analyze",
            status="SKIP",
            detail="`istioctl` not found on PATH; skipped offline mesh analysis",
        )

    infra_dir = get_templates_root() / "manifests" / "infra"
    infra_yaml, infra_err = _render_kustomize(infra_dir, runner=runner)
    if infra_err or infra_yaml is None:
        return ValidationCheck(
            name="istioctl-analyze",
            status="FAIL",
            detail=f"Failed to render bundled mvc-infra: {infra_err}",
        )

    with tempfile.TemporaryDirectory(prefix="mvc-validate-") as tmp:
        tmp_path = Path(tmp)
        infra_file = tmp_path / "infra.yaml"
        app_file = tmp_path / "app.yaml"
        infra_file.write_text(infra_yaml, encoding="utf-8")
        app_file.write_text(app_yaml, encoding="utf-8")
        cmd = [binary, "analyze", "--use-kube=false", "--all-namespaces", str(infra_file), str(app_file)]
        result = runner(cmd, capture_output=True, text=True, check=False)

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
        return ValidationCheck(name="istioctl-analyze", status="FAIL", detail=detail)
    return ValidationCheck(
        name="istioctl-analyze",
        status="OK",
        detail="istioctl analyze found no issues against bundled mvc-infra",
    )


def validate_manifests(
    target: Path,
    *,
    require_istioctl: bool = False,
    runner: CommandRunner | None = None,
    istioctl_bin: str | None = None,
) -> ValidationReport:
    """Render and validate downstream manifests against MVC and Istio conventions."""
    exec_runner = subprocess.run if runner is None else runner
    rendered, render_err = render_target_yaml(target, runner=exec_runner)
    if render_err or rendered is None:
        return ValidationReport(
            ok=False,
            path=str(target),
            checks=[ValidationCheck(name="render", status="FAIL", detail=render_err or "render failed")],
            errors=[render_err or "render failed"],
        )

    try:
        docs = [d for d in yaml.safe_load_all(rendered) if isinstance(d, dict)]
    except yaml.YAMLError as exc:
        msg = f"Invalid YAML in rendered manifests: {exc}"
        return ValidationReport(
            ok=False,
            path=str(target),
            checks=[ValidationCheck(name="render", status="FAIL", detail=msg)],
            errors=[msg],
        )

    checks = [
        ValidationCheck(name="render", status="OK", detail=f"Rendered {len(docs)} Kubernetes document(s)"),
        check_gitless(docs),
        check_pinned_images(docs),
        check_istio_ports(docs),
        check_namespace_mesh(docs),
        run_istioctl_analyze(
            rendered,
            runner=exec_runner,
            require_istioctl=require_istioctl,
            istioctl_bin=istioctl_bin,
        ),
    ]
    errors = [f"{c.name}: {c.detail}" for c in checks if c.status == "FAIL"]
    return ValidationReport(
        ok=not errors,
        path=str(target),
        document_count=len(docs),
        checks=checks,
        errors=errors,
    )


def format_validation_report(report: ValidationReport) -> str:
    """Render a human-readable summary of `ValidationReport`."""
    lines = [f"Validate: {report.path} ({report.document_count} document(s))"]
    for item in report.checks:
        tag = f"[{item.status}]"
        lines.append(f"{tag:<6} {item.name:<18} {item.detail}")
    lines.append(f"Summary: {'PASS' if report.ok else 'FAIL'} ({len(report.checks)} checks)")
    return "\n".join(lines)


def _md_escape(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").strip()


def format_validation_report_markdown(report: ValidationReport, *, title: str = DEFAULT_VALIDATE_TITLE) -> str:
    """Render `ValidationReport` as GitHub-flavored Markdown with a sticky PR comment marker."""
    badge = "✅ PASS" if report.ok else "❌ FAIL"
    icon_map = {"OK": "✅ OK", "FAIL": "❌ FAIL", "SKIP": "⏭️ SKIP"}
    lines = [
        CLOUD_STATUS_MARKER,
        f"## {title}",
        "",
        f"**Status:** {badge}",
        "",
        f"- **Path:** `{_md_escape(report.path)}`",
        f"- **Documents:** {report.document_count}",
        "",
        "| Check | Status | Detail |",
        "|---|---|---|",
    ]
    for item in report.checks:
        lines.append(f"| `{_md_escape(item.name)}` | {icon_map[item.status]} | {_md_escape(item.detail)} |")
    if report.errors:
        lines.extend(["", "### Errors", ""])
        lines.extend(f"- {_md_escape(err)}" for err in report.errors)
    return "\n".join(lines).rstrip() + "\n"
