#!/usr/bin/env python3
"""Compare source lines of code (SLOC) across the 3 OS targets (Fedora CoreOS, Ubuntu Core, NixOS)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _CommentSyntax:
    c_style: bool  # `/* ... */` blocks and `//` line comments
    hash_lines: bool  # `#` line comments
    python: bool  # leading triple-quoted docstrings


@dataclass
class _ScanState:
    in_c_block: bool = False
    py_triple: str | None = None


def _syntax_for(path: Path) -> _CommentSyntax:
    suffix = path.suffix.lower()
    return _CommentSyntax(
        c_style=suffix in C_STYLE_EXTS,
        hash_lines=suffix in HASH_COMMENT_EXTS or not suffix,
        python=suffix == ".py",
    )


def _is_line_comment(s: str, syn: _CommentSyntax) -> bool:
    return (syn.c_style and s.startswith("//")) or (syn.hash_lines and s.startswith("#"))


def _code_after(rest: str, syn: _CommentSyntax) -> bool:
    """True when text following a closing `*/` is code rather than blank or another comment."""
    after = rest.split("*/", 1)[1].strip()
    return bool(after) and not _is_line_comment(after, syn)


def _is_code_line(s: str, syn: _CommentSyntax, state: _ScanState) -> bool:
    """Classify one stripped, non-blank line, updating the multi-line comment state."""
    if state.in_c_block:
        if "*/" not in s:
            return False
        state.in_c_block = False
        return _code_after(s, syn)
    if state.py_triple is not None:
        if state.py_triple in s:
            state.py_triple = None
        return False
    if syn.python and s.startswith(('"""', "'''")):
        quote = s[:3]
        if quote not in s[3:]:
            state.py_triple = quote
        return False
    if syn.c_style and s.startswith("/*"):
        body = s[2:]
        if "*/" in body:
            return _code_after(body, syn)
        state.in_c_block = True
        return False
    return not _is_line_comment(s, syn)


def count_text_sloc(text: str, syn: _CommentSyntax) -> tuple[int, int]:
    """Return (sloc, total_lines) for source text using the given comment syntax."""
    lines = text.splitlines()
    state = _ScanState()
    sloc = sum(1 for raw in lines if (s := raw.strip()) and _is_code_line(s, syn, state))
    return sloc, len(lines)


def count_file_sloc(path: Path) -> tuple[int, int]:
    """Return (sloc, total_lines) for a source file, ignoring blank lines and comments."""
    return count_text_sloc(path.read_text(encoding="utf-8", errors="replace"), _syntax_for(path))


def _within(base: str, candidate: str) -> bool:
    """True when the real path candidate is base or lies below it (base must be a real path)."""
    return os.path.commonpath([base, candidate]) == base


def confine_root(requested: Path | str, allowed_bases: Sequence[Path | str]) -> Path:
    """Resolve a user-supplied repository root and require it to be an existing directory
    inside one of allowed_bases (after resolving symlinks and `..`)."""
    real = os.path.realpath(requested)
    for base in allowed_bases:
        real_base = os.path.realpath(base)
        if _within(real_base, real):
            if not os.path.isdir(real):
                raise ValueError(f"--root {requested} is not a directory")
            return Path(real)
    raise ValueError(f"--root {requested} must be inside one of: {', '.join(str(b) for b in allowed_bases)}")


def _candidate_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(p for p in target.rglob("*") if p.is_file())
    return []


def _iter_source_files(root: Path, rel_paths: Sequence[Path | str]) -> list[Path]:
    """Source files under root for the given root-relative paths.

    Ignored directories are skipped, and so is any path whose real location (after symlinks and
    `..`) is outside root, so a mapping entry can never read files elsewhere on the host.
    """
    real_root = os.path.realpath(root)
    files: list[Path] = []
    seen: set[str] = set()
    for rel in rel_paths:
        for p in _candidate_files(root / rel):
            if any(part in IGNORED_DIR_NAMES for part in p.parts):
                continue
            real = os.path.realpath(p)
            if os.path.commonpath([real_root, real]) != real_root or real in seen:
                continue
            seen.add(real)
            files.append(Path(real))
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
    root = Path(os.path.realpath(repo_root if repo_root is not None else REPO_ROOT))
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


def _format_delta(delta: int | None) -> str:
    if delta is None:
        return "N/A (not yet added)"
    if delta > 0:
        return f"+{delta}"
    return "0"


def format_sloc_table(results: Mapping[str, Mapping[str, Any]]) -> str:
    """Format compare_os_sloc() results as a readable Markdown table."""
    header = "| OS | Files | IaC SLOC | Manifests SLOC | Tests SLOC | Total SLOC | Raw Lines | Delta vs Min |"
    sep = "|---|---:|---:|---:|---:|---:|---:|---:|"
    rows = [header, sep]
    for os_name, data in results.items():
        cat = data["by_category"]
        delta = data["delta_vs_min_sloc"]
        delta_str = _format_delta(delta)
        rows.append(
            f"| {os_name} | {data['file_count']} | {cat['iac']} | {cat['manifests']} | "
            f"{cat['tests']} | {data['sloc']} | {data['total_lines']} | {delta_str} |"
        )
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare SLOC across Fedora CoreOS, Ubuntu Core, and NixOS.")
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (must be inside the current directory or this repository)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = parser.parse_args()

    try:
        root = confine_root(args.root, [Path.cwd(), REPO_ROOT])
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    results = compare_os_sloc(root)
    if args.as_json:
        print(json.dumps(results, indent=2))
    else:
        print(format_sloc_table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
