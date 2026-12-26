"""Fuzz the SLOC counter's comment/docstring state machine (scripts/compare_os_sloc.py)."""

from __future__ import annotations

import sys

import atheris

with atheris.instrument_imports():
    from scripts.compare_os_sloc import _CommentSyntax, count_text_sloc

SYNTAXES = [
    _CommentSyntax(c_style=c, hash_lines=h, python=p)
    for c in (False, True)
    for h in (False, True)
    for p in (False, True)
]


def test_one_input(data: bytes) -> None:
    if not data:
        return
    # First byte picks the comment syntax; the rest is the file content.
    syn = SYNTAXES[data[0] % len(SYNTAXES)]
    text = data[1:].decode("utf-8", errors="replace")

    sloc, total = count_text_sloc(text, syn)
    lines = text.splitlines()
    if total != len(lines):
        raise AssertionError(f"total {total} != {len(lines)} lines")
    non_blank = sum(1 for line in lines if line.strip())
    if not 0 <= sloc <= non_blank:
        raise AssertionError(f"sloc {sloc} outside [0, {non_blank}]")
    # Blank lines carry no code and never change the comment state.
    if count_text_sloc(text + "\n\n", syn)[0] != sloc:
        raise AssertionError("trailing blank lines changed the SLOC count")


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
