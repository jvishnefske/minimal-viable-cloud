"""Offline checks for the mvc-infra artifact: Flux installs Istio (CRDs, istiod), Terraform only Flux."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness.config import IAC_DIR, MANIFESTS_DIR
from minimal_viable_cloud.infra_artifact import (
    INFRA_KUSTOMIZATIONS,
    INFRA_PATHS,
    main,
    render_infra_artifact,
    split_istio_manifest,
)

pytestmark = pytest.mark.unit

ISTIOCTL = shutil.which("istioctl")
KUBECTL = shutil.which("kubectl")
PINNED_TAG = str(yaml.safe_load((MANIFESTS_DIR / "istio-operator.yaml").read_text(encoding="utf-8"))["spec"]["tag"])

FAKE_ISTIO = f"""\
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: peerauthentications.security.istio.io
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingWebhookConfiguration
metadata:
  name: istio-validator-istio-system
webhooks: []
---
apiVersion: admissionregistration.k8s.io/v1
kind: MutatingWebhookConfiguration
metadata:
  name: istio-sidecar-injector
  annotations:
    keep: "yes"
webhooks: []
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: istiod
  namespace: istio-system
spec:
  template:
    spec:
      containers:
        - name: discovery
          image: docker.io/istio/pilot:{PINNED_TAG}
"""


def _kinds(docs: list[dict[str, Any]]) -> list[str]:
    return [d["kind"] for d in docs]


def test_split_puts_namespace_and_crds_first_and_pins_webhooks_to_create_only() -> None:
    crds, rest = split_istio_manifest(FAKE_ISTIO, pinned_tag=PINNED_TAG)
    assert _kinds(crds) == ["Namespace", "CustomResourceDefinition"]
    assert crds[0]["metadata"]["name"] == "istio-system"
    assert _kinds(rest) == ["ValidatingWebhookConfiguration", "MutatingWebhookConfiguration", "Deployment"]
    for hook in rest[:2]:
        assert hook["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/ssa"] == "IfNotPresent"
    assert rest[1]["metadata"]["annotations"]["keep"] == "yes"
    assert "annotations" not in rest[2]["metadata"]


@pytest.mark.parametrize(
    ("text", "match"),
    [
        (FAKE_ISTIO.replace("CustomResourceDefinition", "ConfigMap"), "no CustomResourceDefinitions"),
        (FAKE_ISTIO.replace("name: istiod", "name: other"), "no istiod Deployment"),
        (FAKE_ISTIO.replace(f"pilot:{PINNED_TAG}", "pilot:0.0.1"), "operator pins"),
    ],
)
def test_split_rejects_incomplete_or_unpinned_output(text: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        split_istio_manifest(text, pinned_tag=PINNED_TAG)


def test_render_writes_one_dir_per_kustomization(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        out = FAKE_ISTIO if cmd[0] == "istioctl" else "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: mvc\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    render_infra_artifact(MANIFESTS_DIR, tmp_path, runner=runner)
    assert calls == [
        ["istioctl", "manifest", "generate", "-f", str(MANIFESTS_DIR / "istio-operator.yaml")],
        ["kubectl", "kustomize", str(MANIFESTS_DIR / "infra")],
    ]
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.yaml")) == sorted(
        f"{INFRA_PATHS[ks]}/all.yaml" for ks in INFRA_KUSTOMIZATIONS
    )
    platform = list(yaml.safe_load_all((tmp_path / "platform" / "all.yaml").read_text(encoding="utf-8")))
    assert platform[0]["metadata"]["name"] == "mvc"


def test_main_usage_error() -> None:
    assert main([]) == 2


def test_flux_template_paths_match_rendered_dirs() -> None:
    text = (IAC_DIR / "gitops" / "flux-infra.yaml.tftpl").read_text(encoding="utf-8")
    paths = {d["metadata"]["name"]: d["spec"]["path"] for d in yaml.safe_load_all(text) if d["kind"] == "Kustomization"}
    assert paths == {ks: f"./{INFRA_PATHS[ks]}" for ks in INFRA_KUSTOMIZATIONS}


def test_terraform_installs_only_flux() -> None:
    platform = (IAC_DIR / "terraform" / "modules" / "k8s_platform" / "main.tf").read_text(encoding="utf-8")
    assert "flux-install.yaml" in platform
    assert "istio" not in platform.replace("Flux then installs Istio", "").lower()
    for tf in (IAC_DIR / "terraform").rglob("*.tf"):
        assert "enable_istio" not in tf.read_text(encoding="utf-8"), tf


@pytest.mark.skipif(ISTIOCTL is None or KUBECTL is None, reason="istioctl + kubectl required")
def test_real_istioctl_render_is_complete_and_pinned(tmp_path: Path) -> None:
    render_infra_artifact(MANIFESTS_DIR, tmp_path, istioctl=str(ISTIOCTL), kubectl=str(KUBECTL))
    crds = list(yaml.safe_load_all((tmp_path / "istio-crds" / "all.yaml").read_text(encoding="utf-8")))
    istiod = list(yaml.safe_load_all((tmp_path / "istiod" / "all.yaml").read_text(encoding="utf-8")))
    assert {d["kind"] for d in crds} == {"Namespace", "CustomResourceDefinition"}
    crd_names = {d["metadata"]["name"] for d in crds}
    assert {
        "peerauthentications.security.istio.io",
        "telemetries.telemetry.istio.io",
        "gateways.networking.istio.io",
    } <= crd_names
    assert "CustomResourceDefinition" not in {d["kind"] for d in istiod}
    images = {
        c["image"] for d in istiod if d["kind"] == "Deployment" for c in d["spec"]["template"]["spec"]["containers"]
    }
    assert images == {f"docker.io/istio/pilot:{PINNED_TAG}"}
