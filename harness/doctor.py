"""`harness doctor`: is this repo ready for agents to work in unattended? Read-only."""

from __future__ import annotations

import argparse
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path

from harness import docs_check, graph, loop, tasks, verify
from harness.config import HarnessConfigError, load_config_with_warnings

# Capable models over-apply shouted rules (claude.dev "Unhobbling agent harnesses", Dec 2026).
SHOUT = re.compile(r"\b(IMPORTANT|CRITICAL|MUST|ALWAYS|NEVER)\b")
MAX_SHOUTS = 3


def checks(offline: bool, quick: bool) -> list[tuple[str, str, str]]:
    """[(level ok|warn|error, what, how to fix)]"""
    root, cfg = graph.ROOT, graph._cfg
    out: list[tuple[str, str, str]] = []

    def add(ok: bool, what: str, fix: str = "", level: str = "warn") -> None:
        out.append(("ok" if ok else level, what, "" if ok else fix))

    _, warns = load_config_with_warnings(root / ".harness.toml")
    add(not warns, "config: " + ("; ".join(warns) or "valid"), "fix .harness.toml")
    try:
        g, arch = graph.main_graph()
        errs = graph.errors_for(g, arch)
        add(
            not errs,
            f"graph on {graph.main_ref()}: {len(g['tasks'])} tasks, {len(errs)} errors",
            "harness graph check",
            "error",
        )
        add(bool(g["tasks"] or arch), "graph has tasks", "harness add, or give an agent `harness prompt planner`")
    except HarnessConfigError as err:
        add(False, err.message, err.hint, "error")

    script = root / "scripts" / "check.sh"
    if cfg.check.cmd == "bash scripts/check.sh":
        tested = script.is_file() and "nothing tests this project yet" not in script.read_text()
        add(tested, "gate runs project tests", "add test, lint and type steps to scripts/check.sh")
    if not quick:
        r = verify.run_one(cfg.check.cmd, root, Path(tempfile.gettempdir()) / f"doctor-{cfg.project.name}.log", 900)
        add(
            r["exit"] == 0,
            f"gate passes: {cfg.check.cmd} ({r['seconds']}s)",
            f"exit {r['exit']}, see {r['log']}",
            "error",
        )

    pol = root / cfg.policy.file
    listed = pol.is_file() and '# name = "irreversible"' not in pol.read_text()
    add(
        listed,
        "merge policy lists what cannot be undone",
        f"fill in the commented example in {cfg.policy.file}, or delete it if nothing qualifies",
    )

    _, doc_errs = docs_check.check()
    add(not doc_errs, "AGENTS.md size and doc links", "; ".join(doc_errs[:3]))
    agents = root / "AGENTS.md"
    text = agents.read_text() if agents.is_file() else ""
    add("<One paragraph" not in text, "AGENTS.md says what the project is", "replace the placeholder paragraph")
    for f in [agents, root / "CLAUDE.md", *sorted((root / cfg.prompts.dir).glob("*.md"))]:
        if f.is_file() and (n := len(SHOUT.findall(f.read_text()))) > MAX_SHOUTS:
            add(
                False,
                f"{f.relative_to(root)}: {n} shouted rules",
                "plain sentences with a reason; a hard rule belongs in CI",
            )
    review = root / "REVIEW.md"
    ok = review.is_file() and "<the worst thing" not in review.read_text()
    add(ok, "REVIEW.md says what failure means here", "fill it in; the reviewer reads it from the main branch")

    if not graph.has_origin():
        add(True, "no remote: finish with `harness land` (it re-runs the checks on top of main)")
    elif not tasks.on_github():
        add(False, "remote is not GitHub, or gh is missing", "PR commands are off; `harness land` pushes to origin")
    else:
        wf = root / ".github" / "workflows" / cfg.check.workflow
        add(wf.is_file(), f"CI workflow {cfg.check.workflow}", "set check.workflow in .harness.toml", "error")
        if not offline:
            out += [protection(), labels()]
    # An offline check skips the loop: whether it can run is a question about this machine and GitHub, not the repo.
    if not offline:
        found = loop.problems()
        for what, fix in found:
            add(False, f"loop: {what}", fix)
        if not found:
            add(bool(loop.cron_line()), "loop is on", "harness loop start")
    return out


def protection() -> tuple[str, str, str]:
    """Is main guarded? Claims are pushed to main, so a rule without a bypass would block them."""
    r = tasks.gh("api", f"repos/{{owner}}/{{repo}}/rules/branches/{graph.MAIN}", "--jq", "length")
    old = tasks.gh("api", f"repos/{{owner}}/{{repo}}/branches/{graph.MAIN}", "--jq", ".protected")
    if r.returncode and old.returncode:
        return "warn", "branch protection: cannot read", "gh auth status"
    # a failed call prints GitHub's error on stdout
    rules = r.returncode == 0 and r.stdout.strip() not in ("", "0")
    if rules or (old.returncode == 0 and old.stdout.strip() == "true"):
        return "ok", f"{graph.MAIN} is protected (whoever claims tasks needs a bypass to push graph commits)", ""
    fix = "require a PR and the `ci` job; see docs/PROCESS.md in the harness repo for the graph-commit bypass"
    return "warn", f"{graph.MAIN} is not protected: anything with your token can push code to it", fix


def labels() -> tuple[str, str, str]:
    try:
        missing = tasks.missing_labels()
    except HarnessConfigError as err:
        return "warn", f"labels: {err.message}", err.hint
    if missing:
        return "warn", f"labels missing on GitHub: {', '.join(missing)}", "harness setup"
    return "ok", "GitHub has the labels the process uses", ""


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="harness doctor", description=__doc__)
    p.add_argument("--offline", action="store_true", help="skip GitHub API checks")
    p.add_argument("--quick", action="store_true", help="do not run the gate")
    a = p.parse_args(argv)
    if graph.CONFIG_ERROR is not None:
        print(f"ERROR harness-config: {graph.CONFIG_ERROR}")
        return 2
    rows = checks(a.offline, a.quick)
    for level, what, fix in rows:
        print(f"{level:<5} {what}" + (f"\n      fix: {fix}" if fix else ""))
    n = {lv: sum(r[0] == lv for r in rows) for lv in ("error", "warn")}
    print(f"doctor: {n['error']} errors, {n['warn']} warnings")
    return 1 if n["error"] else 0
