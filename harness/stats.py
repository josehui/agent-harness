"""`harness stats`: outcomes per month, so changes to the process are judged by results.

Reverts per 100 landed changes is the guardrail: loosen a lane or drop a step, and it should not rise.
Review rounds is the cost. Read from the main branch and, on GitHub, from PR comments.
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence

from harness import graph, tasks

REVERT = re.compile(r'^(revert\b|Revert ")', re.I)


def landed(months: int) -> tuple[Counter, Counter]:
    """(landed changes, reverts) per YYYY-MM on main, without graph bookkeeping commits."""
    log = graph.git(
        "log",
        "--first-parent",
        f"--since={months} months ago",
        "--date=format:%Y-%m",
        "--format=%ad%x09%s",
        graph.main_ref(),
    )
    total, reverts = Counter(), Counter()
    for line in log.stdout.splitlines():
        month, subject = line.split("\t", 1)
        if subject.startswith("chore(graph)"):
            continue
        total[month] += 1
        reverts[month] += bool(REVERT.match(subject))
    return total, reverts


def rounds(limit: int = 200) -> dict[str, list[int]]:
    """CHANGES verdicts per merged PR, by merge month. Only PRs that had any verdict count."""
    r = tasks.gh("pr", "list", "--state", "merged", "--limit", str(limit), "--json", "mergedAt,comments")
    out: dict[str, list[int]] = defaultdict(list)
    for pr in json.loads(r.stdout or "[]") if r.returncode == 0 else []:
        verdicts = [c["body"] for c in pr["comments"] if re.match(r"APPROVE|CHANGES:", c["body"])]
        if verdicts:
            out[pr["mergedAt"][:7]].append(sum(v.startswith("CHANGES:") for v in verdicts))
    return out


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="harness stats", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--months", type=int, default=6)
    a = p.parse_args(argv)
    tasks.fetch()
    total, reverts = landed(a.months)
    rs = rounds() if tasks.on_github() else {}
    print("month    landed  reverts  per 100  review rounds (mean, max)")
    for m in sorted(total):
        r = rs.get(m)
        cost = f"{sum(r) / len(r):.1f}, {max(r)} over {len(r)} PRs" if r else "-"
        print(f"{m}  {total[m]:>6}  {reverts[m]:>7}  {100 * reverts[m] / total[m]:>7.1f}  {cost}")
    if not total:
        print("nothing landed yet")
    return 0
