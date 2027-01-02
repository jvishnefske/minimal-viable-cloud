"""Kind e2e: Flux pulls the CloudNativePG operator by digest, then a signed database artifact.

Applies the Flux objects from manifests/examples/cnpg-postgres/flux. The operator source is the
upstream release manifest mirrored as a Flux OCI artifact (pushed by the workflow with
`python -m harness.upstream_manifests mirror`) and pinned by the digest in ci/manifests.lock. The
database example is pushed to GHCR and signed with a throwaway cosign key (offline: no
Rekor/Fulcio). Asserts that source-controller fetched exactly the pinned operator digest and runs
the controller image by digest, that it verified the database signature, that the database
Kustomization became Ready only through its dependency on the operator, that the CNPG Cluster runs
3 ready instances and the smoke Job connected with the generated credentials, and that an unsigned
revision under the same verification policy is rejected.

Requires the kind cluster with Flux installed by .github/workflows/kind-e2e.yml and `cosign` on PATH.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from harness.flux_examples import (
    ARTIFACTS,
    OPERATOR,
    UNSIGNED_PROBE,
    cosign_public_key_secret,
    load_example_docs,
    operator_pin,
    render_flux_example,
    render_unsigned_probe,
    source_verification_state,
)

log = logging.getLogger(__name__)

pytestmark = pytest.mark.kind

OCI_SOURCE_URL = "https://github.com/jvishnefske/minimal-viable-cloud"
DB_NAMESPACE = "example-db"


def _run(
    cmd: list[str], *, input_text: str | None = None, timeout: int = 360, env: dict[str, str] | None = None
) -> str:
    log.info("+ %s", " ".join(cmd))
    res = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout, env=env)
    if res.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res.stdout


def _repo_for(name: str) -> str:
    source = next(d for d in load_example_docs() if d["kind"] == "OCIRepository" and d["metadata"]["name"] == name)
    return str(source["spec"]["url"]).rsplit("/", 1)[1]


def _push(work_dir: Path, registry: str, repo: str, tag: str, src: Path, revision: str) -> str:
    out_dir = work_dir / f"{repo}-{tag}"
    out_dir.mkdir(parents=True)
    (out_dir / "all.yaml").write_text(_run(["kubectl", "kustomize", str(src)], timeout=60), encoding="utf-8")
    pushed = json.loads(
        _run(
            [
                "flux",
                "push",
                "artifact",
                f"oci://{registry}/{repo}:{tag}",
                f"--path={out_dir}",
                f"--source={OCI_SOURCE_URL}",
                f"--revision={revision}",
                f"--annotations=org.opencontainers.image.source={OCI_SOURCE_URL}",
                "--output=json",
            ],
            timeout=180,
        )
    )
    digest = str(pushed["digest"])
    assert digest.startswith("sha256:"), pushed
    return digest


def _get_json(args: list[str]) -> dict[str, Any]:
    return dict(json.loads(_run(["kubectl", *args, "-o", "json"], timeout=30)))


def _log_diagnostics() -> None:
    for args in (
        ["-n", "flux-system", "get", "ocirepository,kustomization", "-o", "yaml"],
        ["get", "pods", "-n", "cnpg-system", "-o", "wide"],
        ["get", "pods", "-n", DB_NAMESPACE, "-o", "wide"],
        ["-n", DB_NAMESPACE, "get", "cluster", "-o", "yaml"],
        ["-n", DB_NAMESPACE, "get", "events", "--sort-by=.lastTimestamp"],
        ["-n", "flux-system", "logs", "deploy/source-controller", "--tail=80"],
        ["-n", "flux-system", "logs", "deploy/kustomize-controller", "--tail=80"],
    ):
        res = subprocess.run(["kubectl", "--request-timeout=15s", *args], capture_output=True, text=True, timeout=60)
        log.error("kubectl %s\n%s%s", " ".join(args), res.stdout, res.stderr)


def test_kind_flux_digest_pinned_operator_then_signed_database(tmp_path: Path) -> None:
    registry = os.environ.get("MVC_KIND_GHCR_REGISTRY", "ghcr.io/jvishnefske").strip().rstrip("/")
    tag = os.environ.get("MVC_KIND_ARTIFACT_TAG", "kind-local").strip()
    revision = os.environ.get("MVC_KIND_GIT_REV", f"{tag}@sha1:0000000000000000000000000000000000000001").strip()
    pull_secret = os.environ.get("MVC_KIND_FLUX_SECRET", "").strip() or None
    cosign = shutil.which("cosign")
    assert cosign, "cosign must be on PATH (installed by the kind-e2e workflow)"

    # Throwaway signing key; an empty signing config means no transparency log or Fulcio, i.e. the
    # same offline key-based flow an airgapped registry uses.
    cosign_env = {**os.environ, "COSIGN_PASSWORD": ""}
    _run([cosign, "generate-key-pair", f"--output-key-prefix={tmp_path / 'cosign'}"], env=cosign_env, timeout=60)
    signing_config = tmp_path / "signing-config.json"
    _run([cosign, "signing-config", "create", f"--out={signing_config}"], timeout=60)

    signed: dict[str, str] = {}
    for name, src in ARTIFACTS:
        repo = _repo_for(name)
        digest = _push(tmp_path, registry, repo, tag, src, revision)
        _run(
            [
                cosign,
                "sign",
                "--yes",
                f"--key={tmp_path / 'cosign.key'}",
                f"--signing-config={signing_config}",
                f"{registry}/{repo}@{digest}",
            ],
            env=cosign_env,
            timeout=180,
        )
        signed[name] = digest

    # Same database content, different revision annotation -> different digest that nobody signed.
    unsigned_tag = f"unsigned-{tag}"[:128]
    unsigned_digest = _push(
        tmp_path, registry, _repo_for("example-db"), unsigned_tag, dict(ARTIFACTS)["example-db"], f"unsigned-{revision}"
    )
    assert unsigned_digest != signed["example-db"]

    secret = cosign_public_key_secret((tmp_path / "cosign.pub").read_text(encoding="utf-8"))
    _run(["kubectl", "apply", "-f", "-"], input_text=yaml.safe_dump(secret), timeout=60)
    _run(
        ["kubectl", "apply", "-f", "-"],
        input_text=render_flux_example(registry=registry, tag=tag, pull_secret=pull_secret),
        timeout=60,
    )
    _run(
        ["kubectl", "apply", "-f", "-"],
        input_text=render_unsigned_probe(registry=registry, tag=unsigned_tag, pull_secret=pull_secret),
        timeout=60,
    )

    try:
        # Flux CLI timeouts exceed the Kustomization timeouts (5m operator, 15m database).
        _run(["flux", "reconcile", "source", "oci", OPERATOR, "--timeout=3m"], timeout=210)
        _run(["flux", "reconcile", "kustomization", OPERATOR, "--timeout=6m"], timeout=390)
        _run(
            ["flux", "reconcile", "kustomization", "example-db", "--with-source", "--timeout=16m"],
            timeout=1020,
        )

        for name, digest in signed.items():
            source = _get_json(["-n", "flux-system", "get", "ocirepository", name])
            assert source_verification_state(source) == "verified", source.get("status")
            # artifact.digest hashes the extracted tarball; the OCI manifest digest is in the revision.
            assert str(source["status"]["artifact"]["revision"]).endswith(f"@{digest}"), source["status"]["artifact"]
            applied = _get_json(["-n", "flux-system", "get", "kustomization", name])["status"]
            assert str(applied.get("lastAppliedRevision", "")).endswith(f"@{digest}"), applied

        # The operator is exactly the mirrored release manifest pinned in ci/manifests.lock ...
        pinned = operator_pin().oci_digest
        operator_source = _get_json(["-n", "flux-system", "get", "ocirepository", OPERATOR])
        assert operator_source["spec"]["ref"] == {"digest": pinned}
        assert str(operator_source["status"]["artifact"]["revision"]).endswith(pinned), operator_source["status"]
        operator_ks = _get_json(["-n", "flux-system", "get", "kustomization", OPERATOR])
        assert str(operator_ks["status"].get("lastAppliedRevision", "")).endswith(pinned), operator_ks["status"]
        # ... and its controller runs the image digest pinned in the Kustomization, not the release's tag.
        (image_pin,) = operator_ks["spec"]["images"]
        controller = _get_json(["-n", "cnpg-system", "get", "deployment", "cnpg-controller-manager"])
        (container,) = controller["spec"]["template"]["spec"]["containers"]
        assert container["image"] == f"{image_pin['name']}:{image_pin['newTag']}@{image_pin['digest']}"
        assert controller["status"].get("readyReplicas") == 1, controller["status"]

        db_ks = _get_json(["-n", "flux-system", "get", "kustomization", "example-db"])
        assert db_ks["spec"]["dependsOn"] == [{"name": OPERATOR}]
        ready = next(c for c in db_ks["status"]["conditions"] if c["type"] == "Ready")
        assert ready["status"] == "True", ready

        cluster = _get_json(["-n", DB_NAMESPACE, "get", "cluster", "example-pg"])
        assert cluster["status"].get("readyInstances") == 3, cluster["status"]
        assert cluster["status"].get("currentPrimary"), cluster["status"]

        _run(
            ["kubectl", "-n", DB_NAMESPACE, "wait", "--for=condition=complete", "job/example-pg-smoke", "--timeout=5m"],
            timeout=330,
        )
        smoke_log = _run(["kubectl", "-n", DB_NAMESPACE, "logs", "job/example-pg-smoke"], timeout=60)
        log.info("example-pg-smoke:\n%s", smoke_log)
        # Connected to the primary (replica = f) as the generated application owner.
        assert "PostgreSQL 18" in smoke_log, smoke_log
        assert re.search(r"\|\s*f\s*\|\s*app\s*$", smoke_log, re.MULTILINE), smoke_log

        # Unsigned revision: source-controller must refuse it and never expose an artifact.
        _run(
            [
                "kubectl",
                "-n",
                "flux-system",
                "wait",
                "--for=condition=SourceVerified=False",
                f"ocirepository/{UNSIGNED_PROBE}",
                "--timeout=3m",
            ],
            timeout=210,
        )
        probe = _get_json(["-n", "flux-system", "get", "ocirepository", UNSIGNED_PROBE])
        assert source_verification_state(probe) == "rejected", probe.get("status")
        assert "artifact" not in probe["status"], probe["status"]
    except BaseException:
        _log_diagnostics()
        raise
    finally:
        # The probe is Ready=False by design; remove it so later `mvc status` checks see only real sources.
        _run(
            ["kubectl", "-n", "flux-system", "delete", "ocirepository", UNSIGNED_PROBE, "--ignore-not-found", "--wait"],
            timeout=120,
        )
