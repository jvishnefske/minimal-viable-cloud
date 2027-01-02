"""Offline checks for the mvc-infra artifact: Flux installs Istio ambient (CRDs, istiod), Terraform only Flux."""

from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

import pytest
import yaml

from harness.config import IAC_DIR, MANIFESTS_DIR
from minimal_viable_cloud import infra_artifact, upstream_manifests
from minimal_viable_cloud.infra_artifact import (
    GATEWAY_API_ENV,
    INFRA_KUSTOMIZATIONS,
    INFRA_PATHS,
    gateway_api_crds,
    gateway_api_pin,
    istioctl_generate_cmd,
    main,
    platform_for_os,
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
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: istio-cni-node
  namespace: istio-system
spec:
  template:
    spec:
      containers:
        - name: install-cni
          image: docker.io/istio/install-cni:{PINNED_TAG}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: ztunnel
  namespace: istio-system
spec:
  template:
    spec:
      containers:
        - name: istio-proxy
          image: docker.io/istio/ztunnel:{PINNED_TAG}
"""

FAKE_GATEWAY_API = b"""\
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: gateways.gateway.networking.k8s.io
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: safe-upgrades.gateway.networking.k8s.io
"""


@pytest.fixture
def fake_gateway_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Pin the Gateway API lock entry to FAKE_GATEWAY_API and stub the download; return fetched URLs."""
    fake_pin = replace(gateway_api_pin(), sha256=hashlib.sha256(FAKE_GATEWAY_API).hexdigest())
    monkeypatch.setattr(infra_artifact, "gateway_api_pin", lambda lock=None: fake_pin)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv(GATEWAY_API_ENV, raising=False)
    monkeypatch.delenv(upstream_manifests.BUNDLE_DIR_ENV, raising=False)
    fetched: list[str] = []

    def opener(url: str) -> AbstractContextManager[IO[bytes]]:
        fetched.append(url)
        return nullcontext(io.BytesIO(FAKE_GATEWAY_API))

    monkeypatch.setattr(upstream_manifests, "_https_open", opener)
    return fetched


def _kinds(docs: list[dict[str, Any]]) -> list[str]:
    return [d["kind"] for d in docs]


def test_split_puts_namespace_and_crds_first_and_pins_webhooks_to_create_only() -> None:
    crds, rest = split_istio_manifest(FAKE_ISTIO, pinned_tag=PINNED_TAG)
    assert _kinds(crds) == ["Namespace", "CustomResourceDefinition"]
    assert crds[0]["metadata"]["name"] == "istio-system"
    assert _kinds(rest) == [
        "ValidatingWebhookConfiguration",
        "MutatingWebhookConfiguration",
        "Deployment",
        "DaemonSet",
        "DaemonSet",
    ]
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
        (FAKE_ISTIO.replace(f"ztunnel:{PINNED_TAG}", f"ztunnel:{PINNED_TAG}-distroless"), "operator pins"),
        (FAKE_ISTIO.replace("istio/ztunnel", "other/ztunnel"), "must be ambient"),
    ],
)
def test_split_rejects_incomplete_sidecar_only_or_unpinned_output(text: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        split_istio_manifest(text, pinned_tag=PINNED_TAG)


def test_platform_per_os_and_generate_command() -> None:
    assert {platform_for_os(os) for os in ("fedora-coreos", "fedora-coreos-ha", "nixos")} == {"k3s"}
    assert platform_for_os("ubuntu-core") == "microk8s"
    assert platform_for_os("kind") == ""
    op = Path("op.yaml")
    assert istioctl_generate_cmd("istioctl", op) == ["istioctl", "manifest", "generate", "-f", "op.yaml"]
    assert istioctl_generate_cmd("istioctl", op, "k3s")[-2:] == ["--set", "values.global.platform=k3s"]
    with pytest.raises(ValueError, match="Unknown Istio platform"):
        istioctl_generate_cmd("istioctl", op, "openshift")


def test_gateway_api_crds_pinned_cached_and_overridable(
    fake_gateway_api: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_url = gateway_api_pin().url
    crds = gateway_api_crds()
    assert _kinds(crds) == ["CustomResourceDefinition"]  # the ValidatingAdmissionPolicy is dropped
    assert gateway_api_crds() == crds
    assert fake_gateway_api == [expected_url]  # the second call is served from the cache

    tampered = tmp_path / "tampered.yaml"
    tampered.write_bytes(FAKE_GATEWAY_API + b"# extra\n")
    monkeypatch.setenv(GATEWAY_API_ENV, str(tampered))
    with pytest.raises(upstream_manifests.ChecksumMismatchError, match="sha256"):
        gateway_api_crds()

    valid_override = tmp_path / "override.yaml"
    valid_override.write_bytes(FAKE_GATEWAY_API)
    monkeypatch.setenv(GATEWAY_API_ENV, str(valid_override))
    assert gateway_api_crds() == crds
    assert fake_gateway_api == [expected_url]


def test_gateway_api_crds_reads_airgap_bundle_without_network(
    fake_gateway_api: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "airgap-bundle"
    upstream = bundle / upstream_manifests.UPSTREAM_MANIFESTS_SUBDIR
    upstream.mkdir(parents=True)
    (upstream / gateway_api_pin().asset).write_bytes(FAKE_GATEWAY_API)
    monkeypatch.setenv(upstream_manifests.BUNDLE_DIR_ENV, str(bundle))

    crds = gateway_api_crds()
    assert _kinds(crds) == ["CustomResourceDefinition"]
    assert fake_gateway_api == []  # served from airgap-bundle/upstream-manifests/, zero network calls


def test_render_writes_one_dir_per_kustomization(tmp_path: Path, fake_gateway_api: list[str]) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        out = FAKE_ISTIO if cmd[0] == "istioctl" else "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: mvc\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    out = tmp_path / "out"
    render_infra_artifact(MANIFESTS_DIR, out, platform="k3s", runner=runner)
    operator = str(MANIFESTS_DIR / "istio-operator.yaml")
    assert calls == [
        ["istioctl", "manifest", "generate", "-f", operator, "--set", "values.global.platform=k3s"],
        ["kubectl", "kustomize", str(MANIFESTS_DIR / "infra")],
    ]
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*.yaml")) == sorted(
        f"{INFRA_PATHS[ks]}/all.yaml" for ks in INFRA_KUSTOMIZATIONS
    )
    crds = list(yaml.safe_load_all((out / "istio-crds" / "all.yaml").read_text(encoding="utf-8")))
    assert [d["metadata"]["name"] for d in crds] == [
        "istio-system",
        "peerauthentications.security.istio.io",
        "gateways.gateway.networking.k8s.io",
    ]
    platform = list(yaml.safe_load_all((out / "platform" / "all.yaml").read_text(encoding="utf-8")))
    assert platform[0]["metadata"]["name"] == "mvc"


def test_main_usage_error() -> None:
    assert main([]) == 2
    assert main(["m", "o", "--platform", "openshift"]) == 2


def test_flux_template_paths_match_rendered_dirs_and_gate_on_waypoint() -> None:
    text = (IAC_DIR / "gitops" / "flux-infra.yaml.tftpl").read_text(encoding="utf-8")
    kustomizations = {d["metadata"]["name"]: d for d in yaml.safe_load_all(text) if d["kind"] == "Kustomization"}
    assert {name: ks["spec"]["path"] for name, ks in kustomizations.items()} == {
        ks: f"./{INFRA_PATHS[ks]}" for ks in INFRA_KUSTOMIZATIONS
    }
    (expr,) = kustomizations["mvc-infra"]["spec"]["healthCheckExprs"]
    assert (expr["apiVersion"], expr["kind"]) == ("gateway.networking.k8s.io/v1", "Gateway")
    assert "Programmed" in expr["current"]


def test_ambient_namespace_waypoint_and_operator() -> None:
    (ns,) = [d for d in yaml.safe_load_all((MANIFESTS_DIR / "infra" / "namespace.yaml").read_text("utf-8")) if d]
    assert ns["metadata"]["labels"] == {"istio.io/dataplane-mode": "ambient", "istio.io/use-waypoint": "waypoint"}
    (gw,) = [d for d in yaml.safe_load_all((MANIFESTS_DIR / "infra" / "waypoint.yaml").read_text("utf-8")) if d]
    assert gw["metadata"]["name"] == ns["metadata"]["labels"]["istio.io/use-waypoint"]
    assert gw["spec"]["gatewayClassName"] == "istio-waypoint"
    assert gw["spec"]["listeners"] == [{"name": "mesh", "port": 15008, "protocol": "HBONE"}]
    operator = yaml.safe_load((MANIFESTS_DIR / "istio-operator.yaml").read_text(encoding="utf-8"))
    assert operator["spec"]["profile"] == "ambient"
    assert operator["spec"]["values"]["global"]["variant"] == ""


def test_terraform_installs_only_flux() -> None:
    platform = (IAC_DIR / "terraform" / "modules" / "k8s_platform" / "main.tf").read_text(encoding="utf-8")
    assert "flux-install.yaml" in platform
    assert "istio" not in platform.replace("Flux then installs Istio", "").lower()
    for tf in (IAC_DIR / "terraform").rglob("*.tf"):
        assert "enable_istio" not in tf.read_text(encoding="utf-8"), tf


@pytest.mark.skipif(ISTIOCTL is None or KUBECTL is None, reason="istioctl + kubectl required")
@pytest.mark.parametrize(
    ("platform", "cni_conf_dir"),
    [
        ("", "/etc/cni/net.d"),
        ("k3s", "/var/lib/rancher/k3s/agent/etc/cni/net.d"),
        ("microk8s", "/var/snap/microk8s/current/args/cni-network"),
    ],
)
def test_real_istioctl_render_is_ambient_complete_and_pinned(
    tmp_path: Path, fake_gateway_api: list[str], platform: str, cni_conf_dir: str
) -> None:
    out = tmp_path / "out"
    render_infra_artifact(MANIFESTS_DIR, out, platform=platform, istioctl=str(ISTIOCTL), kubectl=str(KUBECTL))
    crds = list(yaml.safe_load_all((out / "istio-crds" / "all.yaml").read_text(encoding="utf-8")))
    istiod = list(yaml.safe_load_all((out / "istiod" / "all.yaml").read_text(encoding="utf-8")))
    assert {d["kind"] for d in crds} == {"Namespace", "CustomResourceDefinition"}
    assert {
        "peerauthentications.security.istio.io",
        "telemetries.telemetry.istio.io",
        "gateways.networking.istio.io",
        "gateways.gateway.networking.k8s.io",
    } <= {d["metadata"]["name"] for d in crds}
    assert "CustomResourceDefinition" not in {d["kind"] for d in istiod}
    workloads = {(d["kind"], d["metadata"]["name"]): d for d in istiod if d["kind"] in ("Deployment", "DaemonSet")}
    assert set(workloads) == {("Deployment", "istiod"), ("DaemonSet", "istio-cni-node"), ("DaemonSet", "ztunnel")}
    images = {c["image"] for d in workloads.values() for c in d["spec"]["template"]["spec"]["containers"]}
    assert images == {f"docker.io/istio/{n}:{PINNED_TAG}" for n in ("pilot", "install-cni", "ztunnel")}
    cni_volumes = workloads[("DaemonSet", "istio-cni-node")]["spec"]["template"]["spec"]["volumes"]
    assert cni_conf_dir in {v["hostPath"]["path"] for v in cni_volumes if "hostPath" in v}


def test_every_k3s_config_leaves_gateway_api_crds_to_flux() -> None:
    """k3s >= 1.37 installs Gateway API CRDs itself, plus a VAP that rejects the version
    mvc-istio-crds ships; every k3s server config must disable that bundled chart."""
    from minimal_viable_cloud import usb_config

    fcos = (IAC_DIR / "terraform" / "modules" / "fedora_coreos" / "main.tf").read_text(encoding="utf-8")
    assert '"--disable=gateway-api-crd"' in fcos
    nixos = (IAC_DIR / "nixos" / "k3s-server.nix").read_text(encoding="utf-8")
    assert '"gateway-api-crd"' in nixos.split("disable = [", 1)[1].split("]", 1)[0]
    usb = yaml.safe_load(usb_config.render_k3s_config(usb_config.parse_mvc_env(usb_config.DEFAULT_MVC_ENV)))
    assert "gateway-api-crd" in usb["disable"]
