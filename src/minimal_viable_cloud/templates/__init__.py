"""Bundled IaC and Kubernetes manifest templates for Minimal Viable Cloud.

At wheel-build time, Hatchling packages ``manifests/`` and ``iac/`` into this
package directory via ``force-include`` so ``importlib.resources.files`` works
from any working directory (including ephemeral ``uvx`` environments). When
running directly from a source checkout without an installed wheel, lookups fall
back to the repository root without duplicating template files on disk.
"""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

_SKIP_DIR_NAMES = frozenset({".terraform", ".generated", "__pycache__"})
_SKIP_FILE_SUFFIXES = (".pyc", ".pyo", ".tfstate", ".tfvars")
_TEMPLATES_PACKAGE = "minimal_viable_cloud.templates"
_MANIFESTS_DIR = "manifests"
_IAC_DIR = "iac"


def _has_template_dirs(root: Traversable) -> bool:
    return root.joinpath(_MANIFESTS_DIR).is_dir() and root.joinpath(_IAC_DIR).is_dir()


def get_templates_root() -> Traversable:
    """Return the root Traversable containing bundled ``manifests/`` and ``iac/``."""
    pkg_root = resources.files(_TEMPLATES_PACKAGE)
    if _has_template_dirs(pkg_root):
        return pkg_root

    repo_root = Path(__file__).resolve().parents[3]
    if _has_template_dirs(repo_root):
        return repo_root

    raise FileNotFoundError(
        "Bundled Minimal Viable Cloud templates (manifests/ and iac/) were not found in "
        f"{_TEMPLATES_PACKAGE!r} or source root {repo_root}"
    )


def _should_skip_file(name: str) -> bool:
    if name.endswith(".tfstate.backup") or name.endswith(".tfvars.json"):
        return True
    return any(name.endswith(suffix) for suffix in _SKIP_FILE_SUFFIXES)


def read_template_text(relative_path: str) -> str:
    """Read a UTF-8 text template by POSIX-style relative path."""
    node = get_templates_root()
    for part in Path(relative_path).parts:
        node = node.joinpath(part)
    if not node.is_file():
        raise FileNotFoundError(f"Bundled template not found: {relative_path}")
    return node.read_text(encoding="utf-8")


def _copy_node(src: Traversable, dst: Path, rel_prefix: str, written: list[str]) -> None:
    if src.is_dir():
        if src.name in _SKIP_DIR_NAMES:
            return
        dst.mkdir(parents=True, exist_ok=True)
        for child in sorted(src.iterdir(), key=lambda item: item.name):
            child_rel = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
            _copy_node(child, dst / child.name, child_rel, written)
        return

    if src.is_file():
        if _should_skip_file(src.name):
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        written.append(rel_prefix)


def copy_templates_tree(source_subdir: str, destination: Path) -> list[str]:
    """Copy a bundled template directory into ``destination`` and return relative file paths."""
    node = get_templates_root()
    for part in Path(source_subdir).parts:
        node = node.joinpath(part)
    if not node.is_dir():
        raise FileNotFoundError(f"Bundled template directory not found: {source_subdir}")

    written: list[str] = []
    _copy_node(node, destination, source_subdir.strip("/"), written)
    return sorted(written)
