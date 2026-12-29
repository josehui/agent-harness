"""The merge-loop log (`~/.<project>/logs/merge_loop.log`): tail reads across rotated files + waste counters.

merge_loop.sh rotates it once per UTC day: merge_loop.log.1 (yesterday) … .7, then dropped. Readers seek
from the end, so cost follows the bytes needed (7 days), never the file size.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

KEEP = 7  # rotated generations merge_loop.sh keeps (ROTATE_KEEP there)

# Loop-waste counters, from lines "[HH:MM:SS] …". The log has no dates: a day ends where the time
# goes backwards, and the last day is the newest file's mtime date.
WASTE = {
    "builder": re.compile(r"builder started|started resume builder"),
    "reviewer": re.compile(r"reviewer started"),
    "fixer": re.compile(r"CI fixer started|started fixer for round|conflict fixer started|main fixer started"),
    "dup_prevented": re.compile(r"duplicate start prevented"),
    "rerun_green": re.compile(r"re-run went green"),
    "rereview_skipped": re.compile(r"re-review skipped"),
    "red_builder": re.compile(r"builder started: .*\(main red\)"),
}
ANY = re.compile("|".join(rx.pattern for rx in WASTE.values()))  # one scan per line; most lines miss
TIME = re.compile(r"^\[(\d\d:\d\d:\d\d)\]")


def files(path: Path) -> list[Path]:
    """Existing log files, newest first: path, path.1 … path.KEEP."""
    cands = [path, *(path.with_name(f"{path.name}.{i}") for i in range(1, KEEP + 1))]
    return [p for p in cands if p.exists()]


def tail(path: Path, nbytes: int) -> tuple[list[str], bool]:
    """(whole lines in the last `nbytes` of the log, oldest first, across rotated files; True if that is
    all of it). A line cut by the byte limit is dropped."""
    chunks, left, start, fs = [], nbytes, 0, files(path)
    for p in fs:
        with p.open("rb") as f:
            size = f.seek(0, 2)
            start = max(0, size - left)
            f.seek(start)
            chunks.append(f.read())
        left -= size - start
        if left <= 0:
            break
    lines = b"".join(reversed(chunks)).decode(errors="replace").splitlines()
    whole = start == 0 and len(chunks) == len(fs)
    return (lines, True) if whole else (lines[1:], False)


def waste_counters(lines: list[str], last_day: date) -> list[dict[str, Any]]:
    """Per-day counts (oldest first): agents started by role, duplicate starts prevented, re-runs that
    went green, re-reviews skipped. `fixer` = fixers started."""
    days: list[dict[str, Any]] = [dict.fromkeys(WASTE, 0)]
    prev = ""
    for ln in lines:
        m = TIME.match(ln)
        if m:
            if prev and m[1] < prev:
                days.append(dict.fromkeys(WASTE, 0))
            prev = m[1]
        if ANY.search(ln):
            for k, rx in WASTE.items():
                if rx.search(ln):
                    days[-1][k] += 1
    n = len(days)
    return [{"day": (last_day - timedelta(days=n - 1 - i)).isoformat(), **d} for i, d in enumerate(days)]


_MEMO: dict[tuple, list[dict[str, Any]]] = {}


def waste_from_log(path: Path, days: int = 7, chunk: int = 1 << 20) -> list[dict[str, Any]]:
    """The last `days` full days. Reads a growing tail until it holds one more day break than needed
    (the oldest, cut day is dropped); memoised on the newest file's size + mtime."""
    fs = files(path)
    if not fs:
        return []
    st = fs[0].stat()
    key = (str(path), days, st.st_size, st.st_mtime_ns)
    if key not in _MEMO:
        last = datetime.fromtimestamp(st.st_mtime).date()
        n = chunk
        while True:
            lines, whole = tail(path, n)
            rows = waste_counters(lines, last)
            if whole or len(rows) > days:
                break
            n *= 2
        _MEMO.clear()
        _MEMO[key] = rows[-days:]
    return _MEMO[key]


def waste_table(rows: list[dict[str, Any]]) -> str:
    cols = ["day", *WASTE]
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(str(r[c]) for c in cols) + " |" for r in rows]
    tot = {k: sum(r[k] for r in rows) for k in WASTE}
    out.append("| **total** | " + " | ".join(str(tot[k]) for k in WASTE) + " |")
    return "\n".join(out)
