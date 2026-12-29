"""Regression for the remote Istio webhook readiness check."""

import os
import signal
import subprocess
from pathlib import Path

import pytest


@pytest.mark.unit
def test_webhook_readiness_wait_does_not_leave_child_holding_ssh_open(tmp_path: Path) -> None:
    source = (Path(__file__).resolve().parents[1] / "iac/terraform/modules/k8s_platform/main.tf").read_text()
    section = source.split("deployment/istiod --timeout=4m\n", 1)[1].split("\nWAITISTIO", 1)[0]
    section = section.replace("\\$", "$")
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = get ]; then\n'
        "  bash -c 'printf \"ready\\n\"; exec sleep 60' &\n"
        "  wait\n"
        'elif [[ "$*" == *"jsonpath={.webhooks[0].clientConfig.caBundle}"* && "$*" == *"mutatingwebhookconfiguration/istio-sidecar-injector"* ]]; then\n'
        "  printf 'condition met\\n'\n"
        "else\n"
        "  exit 1\n"
        "fi\n"
    )
    kubectl.chmod(0o755)
    proc = subprocess.Popen(
        ["bash", "-euo", "pipefail", "-c", section],
        env={**os.environ, "KUBECTL": str(kubectl)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, stderr = proc.communicate(timeout=3)
        assert proc.returncode == 0, stderr.decode()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
