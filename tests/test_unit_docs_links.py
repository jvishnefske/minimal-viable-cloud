"""Offline unit test verifying relative Markdown links and anchors across repo docs."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote

import pytest

from harness.config import REPO_ROOT

pytestmark = pytest.mark.unit

EXPECTED_DOCS = (
    "README.md",
    "DESIGN.md",
    "docs/getting-started.md",
    "docs/topologies.md",
    "docs/hybrid-cloud.md",
    "docs/onboarding-istio.md",
    "docs/adding-a-service.md",
    "docs/roadmap.md",
    "manifests/README.md",
    "iac/README.md",
    "harness/README.md",
    "services/README.md",
    "tests/README.md",
    "fuzz/README.md",
)

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_INLINE_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*(\S+)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_EXTERNAL_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_NON_SLUG_CHARS_RE = re.compile(r"[^\w\s-]")


def _doc_files() -> list[Path]:
    paths: set[Path] = set()
    for name in ("README.md", "DESIGN.md"):
        p = REPO_ROOT / name
        if p.is_file():
            paths.add(p)
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        paths.update(docs_dir.glob("*.md"))
    for child in REPO_ROOT.iterdir():
        if child.is_dir() and not child.name.startswith("."):
            readme = child / "README.md"
            if readme.is_file():
                paths.add(readme)
    return sorted(paths)


def _strip_fenced_code_blocks(text: str) -> list[tuple[int, str]]:
    """Return (1-based line_no, line) pairs outside fenced code blocks."""
    kept: list[tuple[int, str]] = []
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(text.splitlines(), start=1):
        match = _FENCE_RE.match(line)
        if match:
            marker = match.group(1)
            if not fence_char:
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not line[match.end() :].strip():
                fence_char = ""
                fence_len = 0
                continue
        if not fence_char:
            kept.append((idx, line))
    return kept


def _github_heading_anchors(path: Path) -> set[str]:
    """Compute GitHub-flavored Markdown heading anchors for a file."""
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in _strip_fenced_code_blocks(path.read_text(encoding="utf-8")):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        heading = _INLINE_CODE_RE.sub(lambda match: match.group(0).strip("`"), m.group(1))
        heading = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", heading)
        slug = _NON_SLUG_CHARS_RE.sub("", heading.strip().lower()).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _clean_link_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        return target[1 : target.index(">")].strip()
    return target.split()[0] if target else ""


def _extract_relative_links(md_path: Path) -> list[tuple[int, str]]:
    links: list[tuple[int, str]] = []
    for line_no, line in _strip_fenced_code_blocks(md_path.read_text(encoding="utf-8")):
        cleaned = _INLINE_CODE_RE.sub("", line)
        ref_match = _REF_DEF_RE.match(cleaned)
        if ref_match:
            target = _clean_link_target(ref_match.group(1))
            if target and not _EXTERNAL_SCHEME_RE.match(target):
                links.append((line_no, target))
            continue
        for match in _INLINE_LINK_RE.finditer(cleaned):
            target = _clean_link_target(match.group(1))
            if target and not _EXTERNAL_SCHEME_RE.match(target):
                links.append((line_no, target))
    return links


def test_expected_documentation_files_exist() -> None:
    missing = [rel for rel in EXPECTED_DOCS if not (REPO_ROOT / rel).is_file()]
    assert not missing, f"Missing expected documentation files: {missing}"


def test_readme_stays_concise_front_door() -> None:
    lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 125, f"README.md should stay concise (<= 125 lines), found {len(lines)}"


def test_all_relative_markdown_links_resolve() -> None:
    repo_resolved = REPO_ROOT.resolve()
    anchor_cache: dict[Path, set[str]] = {}
    broken: list[str] = []

    for md_path in _doc_files():
        rel_src = md_path.relative_to(REPO_ROOT)
        for line_no, raw_target in _extract_relative_links(md_path):
            path_part, _, fragment = raw_target.partition("#")
            path_part = unquote(path_part)
            target_path = md_path if not path_part else (md_path.parent / path_part).resolve()

            try:
                target_path.relative_to(repo_resolved)
            except ValueError:
                broken.append(f"{rel_src}:{line_no} -> {raw_target} (escapes repo root)")
                continue

            if not target_path.exists():
                broken.append(f"{rel_src}:{line_no} -> {raw_target} (target not found)")
                continue

            if fragment and target_path.is_file() and target_path.suffix.lower() == ".md":
                anchors = anchor_cache.setdefault(target_path, _github_heading_anchors(target_path))
                if unquote(fragment).lower() not in anchors:
                    broken.append(f"{rel_src}:{line_no} -> {raw_target} (missing anchor #{fragment})")

    assert not broken, "Broken relative Markdown links:\n" + "\n".join(broken)
