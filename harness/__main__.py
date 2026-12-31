"""Entry points: `python -m harness` (a repo's pinned copy) and `harness` (the installed command)."""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from harness import __version__
from harness.config import HarnessConfigError, get_config_value, load_config

# name -> (module, function, arguments put in front, help)
COMMANDS: dict[str, tuple[str, str, list[str], str]] = {
    "init": ("harness.init", "main", [], "add the harness to a new or existing repo"),
    "upgrade": ("harness.init", "upgrade_main", [], "refresh a repo's pinned harness to this version"),
    "install-skill": ("harness.init", "skill_main", [], "install the `harness` skill for your agents"),
    "setup": ("harness.setup", "main", [], "install what the loop needs, choose your agent, check that it answers"),
    "loop": (
        "harness.loop",
        "main",
        [],
        "start | stop | status | once | run: builders, reviews and merges by themselves",
    ),
    "doctor": ("harness.doctor", "main", [], "is this repo ready for unattended agents?"),
    "status": ("harness.tasks", "main", ["status"], "CI, milestones, work in flight, next tasks"),
    "add": ("harness.tasks", "main", ["add"], "add one task to the graph"),
    "start": ("harness.tasks", "main", ["start"], "claim a task, create its branch, print its brief"),
    "verify": ("harness.verify", "main", [], "run the gate and the task's verify commands; keep evidence"),
    "finish": ("harness.tasks", "main", ["finish"], "verify, push, open the PR, set in_review"),
    "land": ("harness.tasks", "main", ["land"], "repos without GitHub: re-check on main, squash-merge, mark done"),
    "sync": ("harness.tasks", "main", ["sync"], "mark tasks done whose PR merged"),
    "stats": ("harness.stats", "main", [], "reverts and review rounds per month"),
    "report": ("harness.tasks", "main", ["report"], "log a problem with the harness or environment"),
    "prompt": ("harness.init", "prompt_main", [], "print a role prompt (planner, builder, reviewer, ...)"),
    "graph": ("harness.graph", "main", [], "low-level graph commands (check, next, claim, status, show, ...)"),
    "classify": ("harness.policy", "main", ["classify"], "merge lane of a diff or PR"),
    "explain": ("harness.policy", "main", ["explain"], "print the merge-lane rules"),
    "policy": ("harness.policy", "main", [], "classify / explain with --policy"),
    "ci-status": ("harness.ci_status", "main", [], "reduce a PR status rollup to green | pending | red"),
    "docs-check": ("harness.docs_check", "main", [], "AGENTS.md size and relative links"),
    "dash": ("harness.dash", "main", [], "live dashboard of the loop"),
    "runner": ("harness.runner", "main", [], "built-in agent runner (what the loop calls when Paseo is not used)"),
}
OUTSIDE_A_REPO = ("init", "upgrade", "install-skill")


def cmd_config(argv: Sequence[str]) -> int:
    p = argparse.ArgumentParser(prog="harness config", description="Inspect the resolved configuration")
    p.add_argument("--json", action="store_true", help="print as JSON")
    p.add_argument("--get", metavar="KEY", help="one dotted key")
    p.add_argument("--file", metavar="PATH", help="path to .harness.toml (default: auto-discover)")
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.file)
        val = get_config_value(cfg, args.get) if args.get else dataclasses.asdict(cfg)
    except HarnessConfigError as err:
        print(f"ERROR harness: {err}", file=sys.stderr)
        return 1
    if not args.get:
        print(json.dumps(val, indent=2))
    elif args.json or isinstance(val, dict):
        print(json.dumps(val))
    elif isinstance(val, list):
        print(",".join(str(x) for x in val))
    elif isinstance(val, bool):
        print("true" if val else "false")
    else:
        print(val)
    return 0


def usage() -> str:
    rows = "\n".join(f"  {n:<14} {c[3]}" for n, c in COMMANDS.items())
    title = f"harness {__version__}: engineering process for agent-built repos"
    return f"{title}\n\n{rows}\n  {'config':<14} print the resolved configuration\n"


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    if argv[0] in ("-V", "--version", "version"):
        print(__version__)
        return 0
    if argv[0] == "config":
        return cmd_config(argv[1:])
    if argv[0] not in COMMANDS:
        print(f"ERROR harness: unknown command '{argv[0]}'\n\n{usage()}", file=sys.stderr)
        return 2
    if argv[0] in OUTSIDE_A_REPO and not (Path(__file__).parent / "templates").is_dir():
        print(
            f"ERROR harness: a repo's pinned copy cannot {argv[0]}\n  hint: use the installed `harness`",
            file=sys.stderr,
        )
        return 2
    module, func, front, _ = COMMANDS[argv[0]]
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as err:
        if err.name != module:
            raise
        print(f"ERROR harness: '{argv[0]}' is not installed here\n  hint: harness upgrade", file=sys.stderr)
        return 2
    return getattr(mod, func)([*front, *argv[1:]])


def repo_root() -> Path | None:
    """The repo we are in, if it carries a pinned harness."""
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = Path(r.stdout.strip()) if r.returncode == 0 else None
    return root if root and (root / ".harness.toml").is_file() and (root / "scripts/harness").is_file() else None


def cli() -> int:
    """The installed `harness`: repo commands run the repo's own pinned copy, so every agent and CI agree."""
    argv = sys.argv[1:]
    cmd = argv[0] if argv else "help"
    if cmd in OUTSIDE_A_REPO or cmd.lstrip("-") in ("h", "help", "V", "version"):
        return main(argv)
    root = repo_root()
    if root is None:
        print("ERROR harness: not in a repo that has the harness\n  hint: harness init", file=sys.stderr)
        return 2
    shim = str(root / "scripts" / "harness")
    os.execv(shim, [shim, *argv])


if __name__ == "__main__":
    sys.exit(main())
