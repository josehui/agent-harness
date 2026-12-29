"""`harness verify`: run the gate and the task's own verify commands, and keep the result as evidence.

The commands come from the graph on the MAIN branch, so a branch cannot weaken its own definition of done.
Evidence is tied to one commit: a new commit needs a new run. In CI the BASE checkout's harness runs this
inside the PR checkout (`--ci`). The commands still execute the PR's code, so this raises the cost of cheating; it
does not make it impossible. The `pr-guards` job runs no PR code.

A verify item starting with `manual:` is not run; it is listed for whoever reviews the change.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from harness import graph

MANUAL = "manual:"
TAIL_LINES = 15


def work_root() -> Path:
    """The checkout we run in. In CI it differs from graph.ROOT, which is the base branch's checkout."""
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(r.stdout.strip()) if r.returncode == 0 else graph.ROOT


def current_branch(root: Path) -> str:
    return graph.git("branch", "--show-current", cwd=root).stdout.strip()


def find_task(tid: str) -> dict | None:
    """The task as main defines it."""
    g, arch = graph.main_graph()
    return graph.tasks_by_id(graph.combine(g, arch)).get(tid)


def commands(task: dict | None, check: bool = True) -> list[str]:
    """The gate plus the task's own commands. check=False (CI) leaves out exactly what CI's gate step runs."""
    gate = graph._cfg.check
    in_ci = {gate.ci_cmd} | ({gate.cmd} if gate.ci_cmd == f"CI=true {gate.cmd}" else set())
    out = [gate.cmd] if check else []
    for c in (task or {}).get("verify", []):
        if c not in out and (check or c not in in_ci):
            out.append(c)
    return out


def run_one(cmd: str, root: Path, log: Path, timeout: float) -> dict:
    t0 = time.monotonic()
    with log.open("w") as f:
        p = subprocess.Popen(
            ["bash", "-c", cmd], cwd=root, stdin=subprocess.DEVNULL, stdout=f, stderr=f, start_new_session=True
        )
        try:
            code = p.wait(timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)  # the whole group: bash's children would outlive it
            p.wait()
            code = 124
    return {
        "cmd": cmd,
        "exit": code,
        "seconds": round(time.monotonic() - t0, 1),
        "log": str(log.relative_to(root) if log.is_relative_to(root) else log),
    }


def evidence_file(root: Path, tid: str | None) -> Path:
    return root / ".harness" / "evidence" / f"{tid or 'no-task'}.json"


def is_clean(root: Path) -> bool:
    return not graph.git("status", "--porcelain", cwd=root).stdout.strip()


def fresh_evidence(root: Path, tid: str, task: dict) -> dict | None:
    """Evidence that every current command passed on exactly this commit, else None."""
    try:
        ev = json.loads(evidence_file(root, tid).read_text())
    except (OSError, ValueError):
        return None
    head = graph.git("rev-parse", "HEAD", cwd=root).stdout.strip()
    want = [c for c in commands(task) if not c.startswith(MANUAL)]
    ok = ev.get("commit") == head and ev.get("clean") and ev.get("ok") and [r["cmd"] for r in ev["results"]] == want
    return ev if ok and is_clean(root) else None


def run(root: Path, tid: str | None, task: dict | None, check: bool = True, timeout: float = 1800) -> dict:
    logs = root / ".logs"
    logs.mkdir(exist_ok=True)
    cmds = commands(task, check)
    ev: dict = {
        "task": tid,
        "commit": graph.git("rev-parse", "HEAD", cwd=root).stdout.strip(),
        "clean": is_clean(root),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "manual": [c[len(MANUAL) :].strip() for c in cmds if c.startswith(MANUAL)],
        "results": [],
    }
    for i, cmd in enumerate([c for c in cmds if not c.startswith(MANUAL)], 1):
        res = run_one(cmd, root, logs / f"verify-{i}.log", timeout)
        ev["results"].append(res)
        if res["exit"] == 0:
            print(f"ok    {res['seconds']:>6}s  {cmd}")
            continue
        why = f"timed out after {timeout:.0f}s" if res["exit"] == 124 else f"exit {res['exit']}"
        print(f"ERROR verify: {cmd} ({why}; full log {res['log']})")
        for line in (root / res["log"]).read_text(errors="replace").splitlines()[-TAIL_LINES:]:
            print(f"  | {line}")
    ev["ok"] = all(r["exit"] == 0 for r in ev["results"])
    out = evidence_file(root, tid)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(ev, indent=2) + "\n")
    return ev


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="harness verify", description=(__doc__ or "").split("\n")[0])
    p.add_argument("id", nargs="?", help="task id (default: from the branch name t/<ID>-...)")
    p.add_argument("--branch", help="branch to take the task id from (CI: the PR's head branch)")
    p.add_argument("--ci", action="store_true", help="only the task's own commands; the gate runs separately")
    p.add_argument("--timeout", type=float, default=1800, help="seconds per command (default 1800)")
    a = p.parse_args(argv)
    root = work_root()
    branch = a.branch or current_branch(root)
    tid = a.id or graph.task_of_branch(branch)
    if a.ci:  # the files of the checkout this tool is in (the base commit), not a ref the PR's code could move
        task = graph.tasks_by_id(graph.load_all()).get(tid or "")
    else:
        task = find_task(tid) if tid else None
    if task is None and (tid or (a.ci and re.match(r"t[/-]", branch))):
        print(f"ERROR verify: '{a.id or branch}' names no task in the graph on {graph.MAIN}")
        return 2
    if a.ci and task is None:
        print(f"verify: branch '{branch}' is not a task branch; no task commands to run")
        return 0
    ev = run(root, tid, task, check=not a.ci, timeout=a.timeout)
    for m in ev["manual"]:
        print(f"manual (not run): {m}")
    n = len(ev["results"])
    bad = sum(r["exit"] != 0 for r in ev["results"])
    dirty = "" if ev["clean"] else "; tree has uncommitted changes, so this does not count as evidence"
    print(f"verify {tid or '(no task)'}: {n - bad}/{n} passed at {ev['commit'][:7]}{dirty}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
