"""Unit tests for .github/workflows/mirror-images.yml configuration."""

from __future__ import annotations

import pytest
import yaml

from harness.config import REPO_ROOT

pytestmark = pytest.mark.unit


def test_mirror_workflow_has_no_repo_wide_concurrency_group() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "mirror-images.yml").read_text(encoding="utf-8"))
    # PyYAML 1.1 loads unquoted `on:` as boolean True.
    triggers = wf.get("on", wf.get(True))
    assert "schedule" in triggers
    assert "skip-mirror" in triggers["workflow_call"]["inputs"]
    assert "concurrency" not in wf
    mirror_job = wf["jobs"]["mirror"]
    assert "concurrency" not in mirror_job
    assert any(step.get("if") == "${{ inputs.skip-mirror == true }}" for step in mirror_job["steps"])
