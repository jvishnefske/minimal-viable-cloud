"""Unit tests for ci/images.lock, GHCR Flux rendering, and Istio manifest/proxy helpers."""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml

from harness.config import APP_OCI_IMAGES, MANIFESTS_DIR
from harness.kind_ci import (
    assert_istio_version_synced,
    assert_mesh_pods_injected_2_of_2,
    assert_proxies_synced,
    extract_mesh_config_yaml,
    load_image_lock,
    parse_image_lock,
    parse_proxy_status_json,
    render_ghcr_flux_manifests,
)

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
    assert pins["istio_pilot"].source == f"docker.io/istio/pilot:{istio_tag}"
    assert pins["istio_proxyv2"].source == f"docker.io/istio/proxyv2:{istio_tag}"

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


def test_assert_mesh_pods_injected_2_of_2_accepts_regular_and_native_sidecars() -> None:
    pods = [
        {
            "metadata": {"labels": {"app": "time-server"}},
            "status": {
                "containerStatuses": [
                    {"name": "time-server", "ready": True},
                    {"name": "istio-proxy", "ready": True},
                ]
            },
        },
        {
            "metadata": {"labels": {"app": "time-interval-server"}},
            "status": {
                "initContainerStatuses": [
                    {"name": "istio-init", "ready": True},
                    {"name": "istio-proxy", "ready": True},
                ],
                "containerStatuses": [{"name": "time-interval-server", "ready": True}],
            },
        },
        {
            "metadata": {"labels": {"app": "time-interval-client"}},
            "status": {
                "containerStatuses": [
                    {"name": "time-interval-client", "ready": True},
                    {"name": "istio-proxy", "ready": True},
                ]
            },
        },
    ]
    assert_mesh_pods_injected_2_of_2(pods)

    uninjected = [
        {
            "metadata": {"labels": {"app": "time-server"}},
            "status": {"containerStatuses": [{"name": "time-server", "ready": True}]},
        }
    ]
    with pytest.raises(AssertionError, match="Expected 2 containers"):
        assert_mesh_pods_injected_2_of_2(uninjected, apps=("time-server",))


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
    good = _proxy_status_payload(
        [
            ("time-server-abc.mvc", "SYNCED"),
            ("time-interval-server-def.mvc", "SYNCED"),
            ("time-interval-client-ghi.mvc", "SYNCED"),
        ]
    )
    parsed = parse_proxy_status_json(good)
    assert parsed["time-server-abc.mvc"]["CDS"] == "SYNCED"
    assert_proxies_synced(good)

    stale = _proxy_status_payload(
        [
            ("time-server-abc.mvc", "STALE"),
            ("time-interval-server-def.mvc", "SYNCED"),
            ("time-interval-client-ghi.mvc", "SYNCED"),
        ]
    )
    with pytest.raises(AssertionError, match="STALE"):
        assert_proxies_synced(stale)


def test_assert_istio_version_synced() -> None:
    good = json.dumps(
        {
            "clientVersion": {"version": "1.31.3"},
            "meshVersion": [{"Component": "pilot", "Info": {"version": "1.31.3"}}],
            "dataPlaneVersion": [
                {"ID": "time-server-abc.mvc", "IstioVersion": "1.31.3"},
                {"ID": "time-interval-server-def.mvc", "IstioVersion": "1.31.3"},
                {"ID": "time-interval-client-ghi.mvc", "IstioVersion": "1.31.3"},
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


def test_infra_workloads_use_sidecar_inject_label_and_ha_outlier_detection_valid() -> None:
    for name in ("prometheus", "tempo", "grafana"):
        docs = [d for d in yaml.safe_load_all((MANIFESTS_DIR / "infra" / f"{name}.yaml").read_text("utf-8")) if d]
        dep = next(d for d in docs if d["kind"] == "Deployment")
        pod_meta = dep["spec"]["template"]["metadata"]
        assert pod_meta.get("labels", {}).get("sidecar.istio.io/inject") == "false"
        assert "sidecar.istio.io/inject" not in (pod_meta.get("annotations") or {})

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
