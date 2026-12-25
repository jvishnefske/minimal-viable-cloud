#!/usr/bin/env python3
"""Compare source lines of code (SLOC) across the 3 OS targets (Fedora CoreOS, Ubuntu Core, NixOS)."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

IGNORED_DIR_NAMES = {
    ".git",
    ".terraform",
    ".generated",
    "__pycache__",
    ".pytest_cache",
}

DEFAULT_OS_PATHS: dict[str, tuple[str, ...]] = {
    "fedora-coreos": (
        "iac/butane",
        "iac/terraform/modules/fedora_coreos",
        "manifests/overlays/fedora-coreos",
        "tests/test_iac_fedora_coreos.py",
    ),
    "ubuntu-core": (
        "iac/cloud-init",
        "iac/terraform/modules/ubuntu_core",
        "manifests/overlays/ubuntu-core",
        "tests/test_iac_ubuntu_core.py",
    ),
    "nixos": (
        "iac/nixos",
        "iac/terraform/modules/nixos",
        "manifests/overlays/nixos",
        "tests/test_iac_nixos.py",
    ),
}

C_STYLE_EXTS = {".tf", ".tfvars", ".hcl", ".nix", ".go", ".js", ".ts"}
HASH_COMMENT_EXTS = {".py", ".sh", ".yaml", ".yml", ".tftpl", ".tf", ".hcl", ".nix", ".toml"}


def count_file_sloc(path: Path) -> tuple[int, int]:
    """Return (sloc, total_lines) for a source file, ignoring blank lines and comments."""
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    suffix = path.suffix.lower()

    use_c_block = suffix in C_STYLE_EXTS
    use_slash_slash = suffix in C_STYLE_EXTS
    use_hash = suffix in HASH_COMMENT_EXTS or not suffix
    is_python = suffix == ".py"

    sloc = 0
    in_c_block = False
    py_triple: str | None = None

    for raw in lines:
        s = raw.strip()
        if not s:
            continue

        if in_c_block:
            if "*/" in s:
                after = s.split("*/", 1)[1].strip()
                in_c_block = False
                if (
                    after
                    and not (use_slash_slash and after.startswith("//"))
                    and not (use_hash and after.startswith("#"))
                ):
                    sloc += 1
            continue

        if is_python and py_triple is not None:
            if py_triple in s:
                py_triple = None
            continue

        if is_python:
            for quote in ('"""', "'''"):
                if s.startswith(quote):
                    rest = s[3:]
                    if quote not in rest:
                        py_triple = quote
                    s = ""
                    break
            if not s:
                continue

        if use_c_block and s.startswith("/*"):
            if "*/" in s[2:]:
                after = s.split("*/", 1)[1].strip()
                if (
                    after
                    and not (use_slash_slash and after.startswith("//"))
                    and not (use_hash and after.startswith("#"))
                ):
                    sloc += 1
            else:
                in_c_block = True
            continue

        if use_slash_slash and s.startswith("//"):
            continue
        if use_hash and s.startswith("#"):
            continue

        sloc += 1

    return sloc, len(lines)


def _iter_source_files(root: Path, rel_paths: Sequence[Path | str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for rel in rel_paths:
        target = Path(rel)
        if not target.is_absolute():
            target = root / target
        if not target.exists():
            continue
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for p in candidates:
            if not p.is_file():
                continue
            if any(part in IGNORED_DIR_NAMES for part in p.parts):
                continue
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(p)
    return files


def _categorize(rel_str: str) -> str:
    if rel_str.startswith("iac/"):
        return "iac"
    if rel_str.startswith("manifests/"):
        return "manifests"
    if rel_str.startswith("tests/"):
        return "tests"
    return "other"


def compare_os_sloc(
    repo_root: Path | str | None = None,
    os_paths: Mapping[str, Sequence[Path | str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compare SLOC metrics across the 3 OS implementations.

    Returns a dictionary keyed by OS name with:
      - sloc: total non-blank, non-comment source lines
      - total_lines: raw line count
      - file_count: number of tracked source files
      - by_category: SLOC broken down by iac / manifests / tests / other
      - files: per-file SLOC mapping (repo-relative paths)
      - delta_vs_min_sloc: SLOC difference relative to the smallest implemented OS
    """
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    mapping = os_paths if os_paths is not None else DEFAULT_OS_PATHS

    results: dict[str, dict[str, Any]] = {}
    for os_name, paths in mapping.items():
        by_category = {"iac": 0, "manifests": 0, "tests": 0, "other": 0}
        per_file: dict[str, int] = {}
        total_sloc = 0
        total_lines = 0

        for f in _iter_source_files(root, paths):
            sloc, lines = count_file_sloc(f)
            try:
                rel_str = str(f.relative_to(root))
            except ValueError:
                rel_str = str(f)
            per_file[rel_str] = sloc
            by_category[_categorize(rel_str)] += sloc
            total_sloc += sloc
            total_lines += lines

        results[os_name] = {
            "sloc": total_sloc,
            "total_lines": total_lines,
            "file_count": len(per_file),
            "by_category": by_category,
            "files": per_file,
        }

    nonzero = [r["sloc"] for r in results.values() if r["sloc"] > 0]
    min_sloc = min(nonzero) if nonzero else 0
    for r in results.values():
        r["delta_vs_min_sloc"] = (r["sloc"] - min_sloc) if r["sloc"] > 0 else None

    return results


def format_sloc_table(results: Mapping[str, Mapping[str, Any]]) -> str:
    """Format compare_os_sloc() results as a readable Markdown table."""
    header = "| OS | Files | IaC SLOC | Manifests SLOC | Tests SLOC | Total SLOC | Raw Lines | Delta vs Min |"
    sep = "|---|---:|---:|---:|---:|---:|---:|---:|"
    rows = [header, sep]
    for os_name, data in results.items():
        cat = data["by_category"]
        delta = data["delta_vs_min_sloc"]
        delta_str = "N/A (not yet added)" if delta is None else f"+{delta}" if delta > 0 else "0"
        rows.append(
            f"| {os_name} | {data['file_count']} | {cat['iac']} | {cat['manifests']} | "
            f"{cat['tests']} | {data['sloc']} | {data['total_lines']} | {delta_str} |"
        )
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare SLOC across Fedora CoreOS, Ubuntu Core, and NixOS.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root directory")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args()

    results = compare_os_sloc(args.root)
    if args.as_json:
        print(json.dumps(results, indent=2))
    else:
        print(format_sloc_table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
