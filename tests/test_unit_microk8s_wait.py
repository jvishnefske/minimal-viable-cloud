"""Regression for MicroK8s readiness watcher process cleanup."""

import os
import signal
import subprocess
from pathlib import Path

import pytest


@pytest.mark.unit
def test_microk8s_readiness_waits_do_not_leave_children_holding_ssh_open(tmp_path: Path) -> None:
    source = (Path(__file__).resolve().parents[1] / "iac/terraform/modules/ubuntu_core/main.tf").read_text()
    section = source.split("sudo microk8s enable dns:${var.dns_server}\n", 1)[1].split(
        "        sudo microk8s kubectl get nodes\n", 1
    )[0]
    sudo = tmp_path / "sudo"
    sudo.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$*" == *" get "* ]]; then\n'
        "  bash -c 'printf \"node Ready Running\\n\"; exec sleep 60' &\n"
        "  wait\n"
        'elif [[ "$*" == *" wait "* ]]; then\n'
        "  printf 'condition met\\n'\n"
        "else\n"
        "  exit 1\n"
        "fi\n"
    )
    sudo.chmod(0o755)
    proc = subprocess.Popen(
        ["bash", "-euo", "pipefail", "-c", section],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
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
