"""Unified diff generation.

The diff is for **review**: PLAN.md § Fix Engine requires a fix to be reviewable before it is applied,
and a unified diff is what a machinist can actually read against their own file.

Nothing applies a diff. A fix computes the new text directly, and the preview is generated from that
same text, so the two cannot diverge.

A unified diff does not show line terminators. `fileio.loader` restores the endings of the file on save.
"""

import difflib


def unified_diff(before: str, after: str, *, path: str = "program.nc", context: int = 3) -> str:
    """A unified diff from ``before`` to ``after``, or ``""`` when they are identical.

    An empty string for "no change" is deliberate and load-bearing: the engine uses it to tell a fix that
    did nothing from one that did something, and a fix reporting success while changing nothing would send
    the user round the re-parse cycle for no reason.
    """
    if before == after:
        return ""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=context,
    )
    return "".join(_ensure_newline(line) for line in lines)


def _ensure_newline(line: str) -> str:
    """A diff line always ends in a newline, so a file with no trailing newline still renders correctly."""
    return line if line.endswith("\n") else line + "\n"
