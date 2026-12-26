"""Fast unit tests for scripts.compare_os_sloc (no Proxmox VM required)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from scripts.compare_os_sloc import compare_os_sloc, count_file_sloc, format_sloc_table, main


@pytest.mark.unit
def test_count_file_sloc_ignores_blanks_and_comments(tmp_path: Path) -> None:
    tf = tmp_path / "main.tf"
    tf.write_text(
        "# hash comment\n"
        "// slash comment\n"
        "/* single line block */\n"
        "/* multi\n"
        "   line block */\n"
        "\n"
        'resource "null_resource" "a" {\n'
        "}\n",
        encoding="utf-8",
    )
    sloc, total = count_file_sloc(tf)
    assert sloc == 2
    assert total == 8

    nix = tmp_path / "configuration.nix"
    nix.write_text(
        "# NixOS module\n/* block\n   comment */\n{ pkgs, ... }: {\n  services.k3s.enable = true;\n}\n",
        encoding="utf-8",
    )
    assert count_file_sloc(nix) == (3, 6)

    py = tmp_path / "helper.py"
    py.write_text(
        '"""Module docstring."""\n\n# comment\ndef f():\n    return 1\n',
        encoding="utf-8",
    )
    assert count_file_sloc(py) == (2, 5)


@pytest.mark.unit
def test_compare_os_sloc_across_three_os_targets(tmp_path: Path) -> None:
    (tmp_path / "iac/terraform/modules/fedora_coreos").mkdir(parents=True)
    (tmp_path / "iac/terraform/modules/fedora_coreos/main.tf").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

    (tmp_path / "iac/terraform/modules/ubuntu_core").mkdir(parents=True)
    (tmp_path / "iac/terraform/modules/ubuntu_core/main.tf").write_text("a = 1\nb = 2\n", encoding="utf-8")

    (tmp_path / "iac/nixos").mkdir(parents=True)
    (tmp_path / "iac/nixos/configuration.nix").write_text("{ }: {\n  boot.isContainer = false;\n}\n", encoding="utf-8")

    res = compare_os_sloc(tmp_path)
    assert set(res.keys()) == {"fedora-coreos", "ubuntu-core", "nixos"}
    assert res["fedora-coreos"]["sloc"] == 3
    assert res["ubuntu-core"]["sloc"] == 2
    assert res["nixos"]["sloc"] == 3
    assert res["ubuntu-core"]["delta_vs_min_sloc"] == 0
    assert res["fedora-coreos"]["delta_vs_min_sloc"] == 1
    assert res["nixos"]["delta_vs_min_sloc"] == 1

    table = format_sloc_table(res)
    assert "| fedora-coreos |" in table
    assert "| ubuntu-core |" in table
    assert "| nixos |" in table


@pytest.mark.unit
def test_main_prints_table_and_json_for_confined_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "iac/nixos").mkdir(parents=True)
    (tmp_path / "iac/nixos/configuration.nix").write_text("{ }: { }\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(sys, "argv", ["compare_os_sloc.py", "--root", str(tmp_path)])
    assert main() == 0
    assert "| nixos | 1 |" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["compare_os_sloc.py", "--root", str(tmp_path), "--json"])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["nixos"]["sloc"] == 1


@pytest.mark.unit
def test_main_rejects_root_outside_cwd_and_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(sys, "argv", ["compare_os_sloc.py", "--root", "/"])
    assert main() == 2
    assert "must be inside" in capsys.readouterr().err


@pytest.mark.unit
def test_symlinked_source_outside_root_is_not_counted(tmp_path: Path) -> None:
    outside = tmp_path / "outside.tf"
    outside.write_text("a = 1\n", encoding="utf-8")
    root = tmp_path / "repo"
    (root / "iac/nixos").mkdir(parents=True)
    (root / "iac/nixos/inside.nix").write_text("{ }\n", encoding="utf-8")
    (root / "iac/nixos/escape.tf").symlink_to(outside)
    res = compare_os_sloc(root, {"nixos": ("iac/nixos", "../outside.tf")})
    assert res["nixos"]["files"] == {"iac/nixos/inside.nix": 1}


@pytest.mark.unit
def test_block_comment_edge_cases(tmp_path: Path) -> None:
    go = tmp_path / "main.go"
    go.write_text("/* a */ x := 1\n/*/ still comment */\n/* open\n*/ // tail\n/* c */ y\n", encoding="utf-8")
    assert count_file_sloc(go) == (2, 4 + 1)
