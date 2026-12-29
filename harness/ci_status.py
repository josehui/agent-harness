"""Reduce a GitHub PR statusCheckRollup to one word: green | pending | red.

Reads `gh pr view N --json statusCheckRollup` JSON on stdin; prints the verdict.

Rules:
  * Each check is keyed by (workflow, name) for CheckRuns and by context for StatusContexts,
    so a failing status context can never be hidden behind a passing check of another name.
  * Only the newest non-SKIPPED entry per key counts (a skipped re-run, e.g. `ci` on a label event,
    never hides the real result; GitHub also keeps CANCELLED runs that were superseded
    when a push or label retriggered CI). Exception: a newer SKIPPED replaces an older CANCELLED
    (superseded run, then skipped by design, e.g. `graph-only`).
    Newest = latest startedAt/createdAt; ties keep order.
  * Any newest entry that is FAILURE/ERROR/CANCELLED/TIMED_OUT/ACTION_REQUIRED/STARTUP_FAILURE → red.
  * Else any still running/queued/pending/expected (or no conclusion yet) → pending.
  * Else (SUCCESS/SKIPPED/NEUTRAL) → green. No checks at all → pending (never merge blind).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence

RED = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
GREEN = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def key(entry: dict) -> str:
    if entry.get("__typename") == "StatusContext" or ("context" in entry and "name" not in entry):
        return f"status:{entry.get('context', '?')}"
    return f"check:{entry.get('workflowName', '')}/{entry.get('name', '?')}"


def when(entry: dict) -> str:
    # No timestamp = queued/not started yet = the newest run. "~" sorts after any ISO date.
    return entry.get("startedAt") or entry.get("createdAt") or "~"


def outcome(entry: dict) -> str:
    # CheckRun: conclusion is empty until it finishes; status tells us it's still going.
    concl = (entry.get("conclusion") or "").upper()
    if concl:
        return concl
    state = (entry.get("state") or "").upper()  # StatusContext
    if state:
        return state
    return "PENDING"


def verdict(rollup: list[dict]) -> str:
    latest: dict[str, dict] = {}
    for e in rollup:
        k = key(e)
        # A SKIPPED run never replaces a real one: label events skip the full `ci` job by design, and
        # "newest = SKIPPED" would otherwise turn a failed (or never-run) suite green. A CANCELLED run
        # is not a real result: a newer SKIPPED replaces it, an older one never replaces a SKIPPED.
        if k in latest and outcome(e) == "SKIPPED" and outcome(latest[k]) not in ("SKIPPED", "CANCELLED"):
            continue
        if (
            k not in latest
            or when(e) >= when(latest[k])
            or (outcome(latest[k]) == "SKIPPED" and outcome(e) != "CANCELLED")
        ):
            latest[k] = e
    if not latest:
        return "pending"
    outs = [outcome(e) for e in latest.values()]
    if any(o in RED for o in outs):
        return "red"
    if all(o in GREEN for o in outs):
        return "green"
    return "pending"


def main(argv: Sequence[str] | None = None) -> int:
    del argv  # unused, reads from sys.stdin
    data = json.load(sys.stdin)
    rollup = data.get("statusCheckRollup", data) if isinstance(data, dict) else data
    print(verdict(rollup or []))
    return 0


if __name__ == "__main__":
    sys.exit(main())
