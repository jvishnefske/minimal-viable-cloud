"""Unit tests for ci/images.lock, GHCR Flux rendering, and Istio manifest/proxy helpers."""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

from harness.config import APP_OCI_IMAGES, MANIFESTS_DIR, REPO_ROOT
from harness.kind_ci import (
    MESH_APPS,
    assert_istio_version_synced,
    assert_mesh_pods_ambient,
    assert_proxies_synced,
    extract_mesh_config_yaml,
    load_image_lock,
    parse_image_lock,
    parse_proxy_status_json,
    render_ghcr_flux_manifests,
)
from minimal_viable_cloud.infra_artifact import AMBIENT_ISTIO_IMAGES

pytestmark = pytest.mark.unit


def _sample_lock() -> dict[str, Any]:
    return {
        "images": {
            "istio_pilot": {
                "source": "docker.io/istio/pilot:1.31.3",
                "digest": "sha256:" + "a" * 64,
                "mirror": "ghcr.io/jvishnefske/mirror/istio/pilot:1.31.3",
                "load_as": "docker.io/istio/pilot:1.31.3",
            }
        }
    }


def test_images_lock_matches_repo_manifests_and_config() -> None:
    pins = load_image_lock()
    assert {"kind_node", "istio_pilot", "istio_proxyv2", "prometheus", "grafana", "tempo"} <= set(pins)
    for pin in pins.values():
        assert pin.mirror.startswith("ghcr.io/jvishnefske/mirror/")
        assert pin.source_digest_ref.endswith(f"@{pin.digest}")
        assert pin.mirror_digest_ref == f"{pin.mirror}@{pin.digest}"

    operator = yaml.safe_load((MANIFESTS_DIR / "istio-operator.yaml").read_text(encoding="utf-8"))
    istio_tag = str(operator["spec"]["tag"])
    # Every image the ambient render uses (plus proxyv2 for gateway/waypoint) is mirrored at the pin.
    for name in (*sorted(AMBIENT_ISTIO_IMAGES), "proxyv2"):
        key = "istio_" + name.replace("-", "_")
        assert pins[key].source == f"docker.io/istio/{name}:{istio_tag}"
        assert pins[key].load_as == pins[key].source

    mirrored_sources = {pin.source for pin in pins.values()}
    for app_img in APP_OCI_IMAGES:
        assert app_img in mirrored_sources, f"{app_img} from harness/config.py missing in ci/images.lock"


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("source", "docker.io/istio/pilot"),
        ("digest", "sha256:not-a-digest"),
        ("mirror", "docker.io/jvishnefske/mirror/istio/pilot:1.31.3"),
        ("mirror", "ghcr.io/jvishnefske/mirror/istio/pilot"),
        ("load_as", "untagged-image"),
    ],
)
def test_parse_image_lock_rejects_invalid_entries(field: str, bad_value: str) -> None:
    doc = _sample_lock()
    doc["images"]["istio_pilot"][field] = bad_value
    with pytest.raises(ValueError):
        parse_image_lock(doc)


def test_parse_image_lock_requires_images_table() -> None:
    with pytest.raises(ValueError):
        parse_image_lock({})


def test_render_ghcr_flux_manifests_sets_tls_secret_and_keeps_depends_on() -> None:
    infra_docs = list(
        yaml.safe_load_all(
            render_ghcr_flux_manifests(
                "infra",
                registry="ghcr.io/jvishnefske",
                repo="mvc-infra",
                tag="abc123",
                secret_name="ghcr-auth",
            )
        )
    )
    app_docs = list(
        yaml.safe_load_all(
            render_ghcr_flux_manifests(
                "app",
                registry="ghcr.io/jvishnefske",
                repo="mvc-app",
                tag="abc123",
                secret_name="ghcr-auth",
            )
        )
    )

    infra_oci = next(d for d in infra_docs if d["kind"] == "OCIRepository")
    assert infra_oci["spec"]["url"] == "oci://ghcr.io/jvishnefske/mvc-infra"
    assert infra_oci["spec"]["insecure"] is False
    assert infra_oci["spec"]["ref"]["tag"] == "abc123"
    assert infra_oci["spec"]["secretRef"] == {"name": "ghcr-auth"}

    app_ks = next(d for d in app_docs if d["kind"] == "Kustomization")
    assert app_ks["spec"]["dependsOn"] == [{"name": "mvc-infra"}]


def test_extract_mesh_config_yaml_contains_otel_provider() -> None:
    mesh_cfg = yaml.safe_load(extract_mesh_config_yaml())
    assert mesh_cfg["accessLogFile"] == "/dev/stdout"
    providers = [p["name"] for p in mesh_cfg["extensionProviders"]]
    assert "otel-tempo" in providers


def _ambient_pod(app: str, *, redirected: bool = True, extra: tuple[str, ...] = (), ready: bool = True) -> dict:
    annotations = {"ambient.istio.io/redirection": "enabled"} if redirected else {}
    names = (app, *extra)
    return {
        "metadata": {"name": f"{app}-abc", "labels": {"app": app}, "annotations": annotations},
        "status": {"containerStatuses": [{"name": n, "ready": ready} for n in names]},
    }


def test_assert_mesh_pods_ambient_requires_ztunnel_capture_and_no_sidecar() -> None:
    terminating = _ambient_pod("time-server", redirected=False, ready=False)
    terminating["metadata"]["deletionTimestamp"] = "2027-01-01T00:00:00Z"
    pods = [terminating, *(_ambient_pod(app) for app in MESH_APPS)]
    assert_mesh_pods_ambient(pods)

    with pytest.raises(AssertionError, match="not captured by ztunnel"):
        assert_mesh_pods_ambient([_ambient_pod("time-server", redirected=False)], apps=("time-server",))
    with pytest.raises(AssertionError, match="istio-proxy sidecar"):
        assert_mesh_pods_ambient([_ambient_pod("time-server", extra=("istio-proxy",))], apps=("time-server",))
    with pytest.raises(AssertionError, match="not ready"):
        assert_mesh_pods_ambient([_ambient_pod("time-server", ready=False)], apps=("time-server",))
    with pytest.raises(AssertionError, match="No active"):
        assert_mesh_pods_ambient([terminating], apps=("time-server",))


def _proxy_status_payload(entries: list[tuple[str, str]]) -> str:
    resources = []
    for proxy_id, status in entries:
        resources.append(
            {
                "node": {"id": proxy_id},
                "genericXdsConfigs": [
                    {"typeUrl": "type.googleapis.com/envoy.config.cluster.v3.Cluster", "configStatus": status},
                    {"typeUrl": "type.googleapis.com/envoy.config.listener.v3.Listener", "configStatus": status},
                    {
                        "typeUrl": "type.googleapis.com/envoy.config.endpoint.v3.ClusterLoadAssignment",
                        "configStatus": status,
                    },
                    {"typeUrl": "type.googleapis.com/envoy.config.route.v3.RouteConfiguration", "configStatus": status},
                ],
            }
        )
    return json.dumps({"resources": resources})


def test_parse_and_assert_proxies_synced() -> None:
    # Ambient: the xDS clients are the waypoint, the ingress gateway and ztunnel, not app pods.
    good = _proxy_status_payload(
        [
            ("waypoint-7d9-abc.mvc", "SYNCED"),
            ("mvc-ingressgateway-5f-def.mvc", "SYNCED"),
            ("ztunnel-x1.istio-system", "SYNCED"),
        ]
    )
    parsed = parse_proxy_status_json(good)
    assert parsed["waypoint-7d9-abc.mvc"]["CDS"] == "SYNCED"
    assert_proxies_synced(good)

    stale = _proxy_status_payload([("waypoint-7d9-abc.mvc", "STALE")])
    with pytest.raises(AssertionError, match="STALE"):
        assert_proxies_synced(stale)
    with pytest.raises(AssertionError, match="Missing proxy-status entry for waypoint"):
        assert_proxies_synced(_proxy_status_payload([("time-server-abc.mvc", "SYNCED")]))


def test_assert_istio_version_synced() -> None:
    good = json.dumps(
        {
            "clientVersion": {"version": "1.31.3"},
            "meshVersion": [{"Component": "pilot", "Info": {"version": "1.31.3"}}],
            "dataPlaneVersion": [
                {"ID": "waypoint-7d9-abc.mvc", "IstioVersion": "1.31.3"},
                {"ID": "ztunnel-x1.istio-system", "IstioVersion": "1.31.3"},
            ],
        }
    )
    assert assert_istio_version_synced(good) == "1.31.3"

    skewed = json.dumps(
        {
            "clientVersion": {"version": "1.31.3"},
            "meshVersion": [{"Component": "pilot", "Info": {"version": "1.31.2"}}],
            "dataPlaneVersion": [],
        }
    )
    with pytest.raises(AssertionError, match="Control-plane version mismatch"):
        assert_istio_version_synced(skewed)


def test_infra_workloads_opt_out_of_ambient_and_ha_outlier_detection_valid() -> None:
    for name in ("prometheus", "tempo", "grafana"):
        docs = [d for d in yaml.safe_load_all((MANIFESTS_DIR / "infra" / f"{name}.yaml").read_text("utf-8")) if d]
        dep = next(d for d in docs if d["kind"] == "Deployment")
        pod_meta = dep["spec"]["template"]["metadata"]
        # Out-of-mesh backends in the ambient `mvc` namespace: not ztunnel-captured, not behind the waypoint.
        assert pod_meta.get("labels", {}).get("istio.io/dataplane-mode") == "none"
        svc = next(d for d in docs if d["kind"] == "Service")
        assert svc["metadata"]["labels"]["istio.io/use-waypoint"] == "none"

    ha_docs = [
        d
        for d in yaml.safe_load_all(
            (MANIFESTS_DIR / "overlays" / "fedora-coreos-ha" / "ha-resilience.yaml").read_text("utf-8")
        )
        if d
    ]
    for doc in ha_docs:
        if doc["kind"] == "DestinationRule":
            od = doc["spec"]["trafficPolicy"]["outlierDetection"]
            if "consecutiveLocalOriginFailures" in od:
                assert od.get("splitExternalLocalOriginErrors") is True


def test_kind_e2e_failure_diagnostics_capture_flux_events_and_controller_logs() -> None:
    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "kind-e2e.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["kind-e2e"]["steps"]
    diag_step = next(s for s in steps if s.get("name") == "Collect cluster diagnostics on failure")
    run_script = diag_step["run"]
    assert "-n flux-system get events --sort-by=.lastTimestamp" in run_script
    assert "-n flux-system logs deploy/kustomize-controller" in run_script
    assert "-n flux-system logs deploy/source-controller" in run_script
