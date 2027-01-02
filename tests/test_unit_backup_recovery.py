"""Offline checks for MVC backup & recovery (k3s S3 etcd snapshots + CNPG RDBMS backup/PITR)."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from harness.config import MANIFESTS_DIR, REPO_ROOT
from harness.flux_examples import operator_manifest_docs

# Resolved at import: other tests prepend fake binaries to PATH.
KUBECTL = shutil.which("kubectl")
NIX_INSTANTIATE = shutil.which("nix-instantiate")

# The CRD schemas come from the CNPG release manifest pinned in ci/manifests.lock.
pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("pinned_upstream_manifests")]

EXAMPLE = "examples/cnpg-postgres"
DIGEST_REF = re.compile(r"@sha256:[0-9a-f]{64}$")


def _render(path: str) -> list[dict[str, Any]]:
    if KUBECTL is None:
        pytest.skip("kubectl required for kustomize")
    out = subprocess.run(
        [str(KUBECTL), "kustomize", str(MANIFESTS_DIR / path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == kind]


def _crd_spec_schema(kind: str) -> dict[str, Any]:
    crd = next(
        d
        for d in _kind(list(operator_manifest_docs()), "CustomResourceDefinition")
        if d["spec"]["names"]["kind"] == kind
    )
    version = next(v for v in crd["spec"]["versions"] if v["name"] == "v1")
    return version["schema"]["openAPIV3Schema"]["properties"]["spec"]


def _unknown_fields(value: Any, schema: dict[str, Any], path: str = "spec") -> list[str]:
    """Return field paths in `value` that the CRD structural schema does not declare."""
    if schema.get("x-kubernetes-preserve-unknown-fields"):
        return []
    if isinstance(value, list) and "items" in schema:
        bad: list[str] = []
        for idx, item in enumerate(value):
            bad.extend(_unknown_fields(item, schema["items"], f"{path}[{idx}]"))
        return bad
    if not isinstance(value, dict):
        return []
    props = schema.get("properties")
    if props is None:
        return []
    bad = []
    for key, child in value.items():
        if key not in props:
            bad.append(f"{path}.{key}")
        else:
            bad.extend(_unknown_fields(child, props[key], f"{path}.{key}"))
    return bad


def test_cnpg_backup_overlay_configures_s3_wal_archiving_and_scheduled_backup() -> None:
    docs = _render(f"{EXAMPLE}/backup")
    (cluster,) = _kind(docs, "Cluster")
    (sched,) = _kind(docs, "ScheduledBackup")

    backup = cluster["spec"]["backup"]
    assert backup["retentionPolicy"] == "30d"
    store = backup["barmanObjectStore"]
    assert store["destinationPath"].startswith("s3://")
    assert store["endpointURL"].startswith("https://")
    assert store["wal"]["compression"] == "gzip"
    assert store["data"]["compression"] == "gzip"
    creds = store["s3Credentials"]
    assert creds["accessKeyId"] == {"name": "example-pg-backup-s3", "key": "ACCESS_KEY_ID"}
    assert creds["secretAccessKey"] == {"name": "example-pg-backup-s3", "key": "ACCESS_SECRET_KEY"}

    assert sched["metadata"]["name"] == "example-pg-daily"
    assert sched["spec"]["cluster"]["name"] == "example-pg"
    assert sched["spec"]["method"] == "barmanObjectStore"
    assert sched["spec"]["immediate"] is True
    assert sched["spec"]["backupOwnerReference"] == "self"

    # No inline Secrets in the overlay: S3 credentials must be provisioned out of band.
    assert _kind(docs, "Secret") == []

    assert _unknown_fields(cluster["spec"], _crd_spec_schema("Cluster")) == []
    assert _unknown_fields(sched["spec"], _crd_spec_schema("ScheduledBackup")) == []


def test_cnpg_restore_bundle_bootstraps_from_s3_archive_and_verifies() -> None:
    docs = _render(f"{EXAMPLE}/restore")
    (cluster,) = _kind(docs, "Cluster")
    (job,) = _kind(docs, "Job")

    spec = cluster["spec"]
    assert cluster["metadata"]["name"] == "example-pg-restored"
    assert spec["instances"] >= 3
    assert spec["enableSuperuserAccess"] is False
    assert DIGEST_REF.search(spec["imageName"])

    recovery = spec["bootstrap"]["recovery"]
    assert recovery["source"] == "example-pg-archive"
    assert recovery["database"] == "app"
    assert recovery["owner"] == "app"

    (ext,) = spec["externalClusters"]
    assert ext["name"] == "example-pg-archive"
    store = ext["barmanObjectStore"]
    assert store["serverName"] == "example-pg"
    assert store["destinationPath"].startswith("s3://")
    assert store["s3Credentials"]["accessKeyId"]["name"] == "example-pg-backup-s3"

    container = job["spec"]["template"]["spec"]["containers"][0]
    assert DIGEST_REF.search(container["image"])
    assert container["env"][0]["valueFrom"]["secretKeyRef"] == {
        "name": "example-pg-restored-app",
        "key": "uri",
    }
    assert "pg_is_in_recovery()" in " ".join(container["command"])
    assert _kind(docs, "Secret") == []

    assert _unknown_fields(spec, _crd_spec_schema("Cluster")) == []


def test_nixos_k3s_server_exposes_s3_etcd_backup_options_without_nix_store_secrets() -> None:
    nix_file = REPO_ROOT / "iac" / "nixos" / "k3s-server.nix"
    text = nix_file.read_text(encoding="utf-8")
    for token in (
        "etcdBackup = {",
        "s3CredentialsFile =",
        "--etcd-s3",
        "--etcd-snapshot-schedule-cron=",
        "--etcd-snapshot-retention=",
        "--etcd-s3-endpoint=",
        "--etcd-s3-bucket=",
        "EnvironmentFile =",
    ):
        assert token in text, f"Missing expected etcd backup token in k3s-server.nix: {token}"

    if NIX_INSTANTIATE is not None:
        subprocess.run([str(NIX_INSTANTIATE), "--parse", str(nix_file)], check=True, capture_output=True)
