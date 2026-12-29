"""perf-nightly status: latest runs → state file; two red nights in a row → one `needs-human` issue.

`python3 -m harness.perf_nightly [--state PATH]` (merge_loop.sh, every few minutes; one `gh run list`, and
`gh run view --log-failed` (green: `--log`) once per new run; an expired log → `unreadable`, never retried).
Does nothing when the repo has no `.github/workflows/perf-nightly.yml`.
State (`~/.<project>/state/perf-nightly.json`, read by the dashboard and the morning brief): status, run
url/sha/time, failing tests, busy-skipped tests, red streak,
the open issue number. Streak ≥ 2 → one issue (label needs-human); later red nights comment on it; green
closes it. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from harness.config import HarnessConfigError, load_runtime_config

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = "perf-nightly.yml"
TITLE = "perf-nightly red"
Runner = Callable[[list[str]], str]


def state_file(project: str) -> Path:
    return Path.home() / f".{project}" / "state" / "perf-nightly.json"


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60).stdout


def failing(log: str) -> tuple[list[str], list[str]]:
    """(failed, busy-skipped) test ids in a run log: the conftest's PERF-NIGHTLY line, else pytest headers."""
    for line in reversed(log.splitlines()):
        if m := re.search(r"PERF-NIGHTLY: \d+ failed: (.*) · \d+ busy-skipped: (.*)$", line):
            return [t for t in m[1].split() if t != "-"], [t for t in m[2].split() if t != "-"]
    heads = re.findall(r"_{3,} (test_\S+) _{3,}", log)
    return list(dict.fromkeys(heads)), []


def update(state: dict[str, Any], runner: Runner = run) -> dict[str, Any]:
    fields = "databaseId,conclusion,status,createdAt,url,headSha"
    cmd = ["gh", "run", "list", "--workflow", WORKFLOW, "--branch", "main", "--limit", "10", "--json", fields]
    runs = json.loads(runner(cmd))  # main only: a dispatched branch run is not a night
    done = [r for r in runs if r["status"] == "completed"]  # cancelled (45 min timeout) counts as red
    if not done:
        return state | {"status": "unknown"}
    last = done[0]
    streak = next((i for i, r in enumerate(done) if r["conclusion"] == "success"), len(done))
    out = dict(state)
    out.update(
        status="green" if last["conclusion"] == "success" else "red",
        run=last["databaseId"], url=last["url"], sha=last["headSha"][:7], at=last["createdAt"], streak=streak,
    )  # fmt: skip
    if (
        state.get("run") != last["databaseId"]
    ):  # a new night: read its log once (busy-skips show on green too, and green has no failed step)
        view = [
            "gh",
            "run",
            "view",
            str(last["databaseId"]),
            "--log" if out["status"] == "green" else "--log-failed",
        ]
        try:
            out["failed"], out["busy"] = failing(runner(view))
            out.pop("unreadable", None)
        except subprocess.CalledProcessError:  # expired / missing log blob: record it unreadable, never retry
            out["failed"], out["busy"], out["unreadable"] = ["(run log unavailable)"], [], last["databaseId"]
        out["noted"] = None
    return escalate(out, runner)


def escalate(state: dict[str, Any], runner: Runner) -> dict[str, Any]:
    issue = state.get("issue")
    if state["status"] == "green" and issue:
        runner(["gh", "issue", "close", str(issue), "--comment", f"perf-nightly green again: {state['url']}"])
        return state | {"issue": None}
    if state["status"] != "red" or state["streak"] < 2 or state.get("noted") == state["run"]:
        return state
    body = (
        f"perf-nightly red {state['streak']} nights in a row (latest {state['url']}, main {state['sha']}).\n"
        f"Failing: {', '.join(state['failed']) or '(see log)'}"
    )
    if not issue:  # one issue for the whole red streak, also across state-file loss
        found = json.loads(
            runner(
                [
                    "gh",
                    "issue",
                    "list",
                    "--state",
                    "open",
                    "--label",
                    "needs-human",
                    "--search",
                    f"{TITLE} in:title",
                    "--json",
                    "number,title",
                ]
            )  # fmt: skip
        )
        issue = next((i["number"] for i in found if i["title"].startswith(TITLE)), None)
    if issue:
        runner(["gh", "issue", "comment", str(issue), "--body", body])
    else:
        title = f"{TITLE}: {', '.join(state['failed'][:3]) or 'see log'}"
        url = runner(["gh", "issue", "create", "--title", title, "--label", "needs-human", "--body", body])
        issue = int(url.strip().rsplit("/", 1)[-1])
    return state | {"issue": issue, "noted": state["run"]}


def load(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def main(argv: Sequence[str] | None = None, runner: Runner = run) -> int:
    ap = argparse.ArgumentParser(prog="perf_nightly")
    ap.add_argument("--state", type=Path, help="default: ~/.<project>/state/perf-nightly.json")
    a = ap.parse_args(argv)
    if not (ROOT / ".github" / "workflows" / WORKFLOW).is_file():
        return 0
    try:
        a.state = a.state or state_file(load_runtime_config(ROOT).project.name)
        s = update(load(a.state), runner)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, HarnessConfigError) as err:
        print(f"ERROR perf-nightly: {err}")
        return 1
    a.state.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.state.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(a.state)
    fails, issue = " ".join(s.get("failed") or []) or "-", s.get("issue") or "-"
    print(f"perf-nightly: {s['status']} streak={s.get('streak', 0)} failed={fails} issue={issue}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
