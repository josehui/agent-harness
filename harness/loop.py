"""`harness loop`: the loop that starts builders and reviewers, fixes red PRs and merges by policy.

start    run it from cron, in its own clone (~/.<project>/loop/)
stop     take it out of cron; agents that are running finish
status   is it on, what did it do last, which agents run
once     one pass now
run      stay in the foreground, one pass every [loop].interval_minutes (no cron needed)
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path

from harness import graph, runner, tasks
from harness.config import HarnessConfigError, agent_models

TOOLS = ("git", "gh", "jq", "flock", "perl")


def script(*a: str) -> int:
    return subprocess.run(["bash", str(graph.ROOT / "harness/agents/merge_loop.sh"), *a], cwd=graph.ROOT).returncode


def agents_in_use() -> list[str]:
    """Agent CLIs the policy names, e.g. ["claude", "codex"]."""
    cfg = graph._cfg
    models = agent_models(graph.ROOT / cfg.policy.file, cfg.project.name)
    return sorted({m["provider"].partition("/")[0] for m in models.values()})


def problems() -> list[tuple[str, str]]:
    """[(what is missing, how to fix)] before the loop can do anything useful."""
    cfg, out = graph._cfg, []
    if platform.system() != "Linux":
        out.append((f"the loop needs Linux (this is {platform.system()})", "run it in WSL, a VM or on a server"))
    if missing := [t for t in TOOLS if not shutil.which(t)]:
        out.append((f"not installed: {', '.join(missing)}", "harness setup"))
    if runner.kind(cfg) == "paseo":
        if not shutil.which("paseo"):
            out.append(("runner is paseo, which is not installed", "harness setup --runner paseo"))
    else:
        known = runner.COMMANDS | cfg.agents.commands
        for name in agents_in_use():
            if name not in known:
                out.append((f"unknown agent '{name}'", "add it to [agents.commands] in .harness.toml"))
            elif not shutil.which(known[name].split()[0]):
                out.append((f"agent '{name}' is not installed", "harness setup"))
    if not tasks.on_github():
        out.append(("no GitHub remote", f"gh repo create {cfg.project.name} --private --source . --push"))
    elif subprocess.run(["gh", "auth", "status"], capture_output=True).returncode:
        out.append(("gh is not logged in", "gh auth login"))
    elif graph.git("cat-file", "-e", f"origin/{graph.MAIN}:harness/loop.py").returncode:
        out.append((f"origin/{graph.MAIN} does not have this harness yet", "commit and push it first"))
    if graph.MAIN != "main":
        out.append((f"the loop needs a branch called main, not '{graph.MAIN}'", "rename it on GitHub and here"))
    return out


def cron_line() -> str:
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True) if shutil.which("crontab") else None
    tag = f"# {graph._cfg.project.name}-merge-loop"
    return next((x for x in (r.stdout.splitlines() if r else []) if x.endswith(tag)), "")


def refuse_unless_ready() -> None:
    if found := problems():
        for what, fix in found:
            print(f"missing  {what}\n         fix: {fix}")
        raise HarnessConfigError("the loop cannot run here yet", hint="fix the above, then try again")


def agree(yes: bool) -> None:
    cfg = graph._cfg
    print(
        f"The loop starts {', '.join(agents_in_use())} by itself on tasks that are ready, on your account and your quota.\n"
        "Agents run commands as you on this machine without asking. Prefer a machine or user without anything private."
    )
    if runner.kind(cfg) == "paseo":
        print("Agents run in Paseo.")
    if yes:
        return
    if not sys.stdin.isatty():
        raise HarnessConfigError("not started", hint="harness loop start --yes")
    if input("Start it? [y/N] ").strip().lower() not in ("y", "yes"):
        raise HarnessConfigError("not started")


def cmd_start(a: argparse.Namespace) -> int:
    refuse_unless_ready()
    if not shutil.which("crontab"):
        raise HarnessConfigError(
            "no cron here", hint="harness loop run keeps it in the foreground; harness setup adds cron"
        )
    agree(a.yes)
    tasks.create_labels()
    if script("--install"):
        raise HarnessConfigError(
            "cron did not take the entry", hint="harness loop run keeps the loop in the foreground"
        )
    print("first pass within a few minutes; watch it with: harness loop status")
    return 0


def cmd_stop(_a: argparse.Namespace) -> int:
    return script("--uninstall")


def cmd_once(_a: argparse.Namespace) -> int:
    refuse_unless_ready()
    tasks.create_labels()
    return script("--clone") or script()


def cmd_run(a: argparse.Namespace) -> int:
    refuse_unless_ready()
    agree(a.yes)
    tasks.create_labels()
    if rc := script("--clone"):
        return rc
    try:
        while True:
            script()
            time.sleep(60 * interval())
    except KeyboardInterrupt:
        print("\nloop stopped; agents that are running finish")
        return 0


def interval() -> int:
    pol = tomllib.loads((graph.ROOT / graph._cfg.policy.file).read_text())
    return int(pol.get("loop", {}).get("interval_minutes", 5))


def cmd_status(_a: argparse.Namespace) -> int:
    cfg = graph._cfg
    line = cron_line()
    state = Path.home() / f".{cfg.project.name}" / "state"
    paused = [p for p in ("pause-dispatch", "pause-automerge") if (state / p).exists()]
    print(
        f"loop    {'on, every ' + line.split()[0].removeprefix('*/') + ' min' if line else 'off (harness loop start)'}"
    )
    if paused:
        print(f"paused  {', '.join(paused)} (remove the file in {state} to go on)")
    for what, fix in problems():
        print(f"missing {what}; fix: {fix}")
    print(f"runner  {runner.kind(cfg)}; agents: {', '.join(agents_in_use())}")
    if runner.kind(cfg) == "local":
        d = runner.home(cfg)
        for r in runner.records(d)[-10:]:
            end = "" if r["status"] == "running" else f" exit {r['exit']}"
            print(f"  {r['status']}{end}  {r['name']}  log {d / r['id']}.log")
    log = Path.home() / f".{cfg.project.name}" / "logs" / "merge_loop.log"
    if log.is_file():
        print(f"last lines of {log}")
        for x in log.read_text(errors="replace").splitlines()[-8:]:
            print(f"  {x[:160]}")
    try:
        fails = json.loads((state / "launch-failures.json").read_text())
    except (OSError, ValueError):
        fails = {}
    for title, f in fails.items():
        print(f"FAILED  {title}: {f['reason']} ({f['count']}x)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="harness loop", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, f in (
        ("start", cmd_start),
        ("stop", cmd_stop),
        ("status", cmd_status),
        ("once", cmd_once),
        ("run", cmd_run),
    ):
        s = sub.add_parser(name)
        s.set_defaults(f=f)
        if name in ("start", "run"):
            s.add_argument("--yes", action="store_true", help="do not ask")
    a = p.parse_args(argv)
    try:
        if graph.CONFIG_ERROR is not None:
            raise graph.CONFIG_ERROR
        return a.f(a)
    except HarnessConfigError as err:
        print(f"ERROR loop: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["agents"]:  # for merge_loop.sh: the executables cron must be able to find
        known = runner.COMMANDS | graph._cfg.agents.commands
        print(" ".join(known[a].split()[0] for a in agents_in_use() if a in known))
        sys.exit(0)
    sys.exit(main())
