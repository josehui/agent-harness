#!/usr/bin/env python3
"""Docs checks: AGENTS.md size budget and relative links resolve (stdlib only).

Checks AGENTS.md, README.md and docs/**/*.md (except docs/archive/, which is frozen).
Output: one summary line; failures as `ERROR <where>: <why>`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTS_MAX_LINES = 120
# [text](target) — skip images' alt syntax nuance; we check the target either way.
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^\s*(```|~~~)")


def doc_files() -> list[Path]:
    files = [ROOT / "AGENTS.md", ROOT / "README.md"]
    files += sorted(p for p in (ROOT / "docs").rglob("*.md") if "archive" not in p.relative_to(ROOT).parts)
    return [f for f in files if f.exists()]


def links(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    in_fence = False
    for n, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = re.sub(r"`[^`]*`", "", line)  # ignore inline code
        out += [(n, m.group(1)) for m in LINK.finditer(line)]
    return out


def is_external(target: str) -> bool:
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target)) or target.startswith("#")


def check() -> tuple[int, list[str]]:
    errs: list[str] = []
    agents = ROOT / "AGENTS.md"
    if not agents.exists():
        errs.append("ERROR AGENTS.md: missing")
    else:
        n = len(agents.read_text().splitlines())
        if n > AGENTS_MAX_LINES:
            errs.append(f"ERROR AGENTS.md: {n} lines > {AGENTS_MAX_LINES}; move detail into docs/ and link to it")
    files = doc_files()
    for f in files:
        rel = f.relative_to(ROOT)
        for line_no, target in links(f.read_text()):
            if is_external(target):
                continue
            path = target.split("#", 1)[0]
            if not path:
                continue
            resolved = (ROOT / path.lstrip("/")) if path.startswith("/") else (f.parent / path)
            if not resolved.exists():
                errs.append(f"ERROR {rel}:{line_no}: broken link '{target}' (fix the path or remove the link)")
    return len(files), errs


def main(_argv: object = None) -> int:
    n, errs = check()
    for e in errs:
        print(e)
    print(f"docs check: {n} files, {len(errs)} errors")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
