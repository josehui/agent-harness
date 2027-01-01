"""Working one task end to end: status, add, start, finish, land, sync, report.

These wrap graph + verify + policy + git/gh so an agent or a human needs five commands, not a ritual:
  harness status            where things stand
  harness start [ID]        claim a ready task, create its branch, print its brief (--resume to continue one)
  harness verify            run the gate and the task's verify commands, keep evidence for this commit
  harness finish            need passing evidence, then push + open the PR (or, without GitHub, mark in_review)
  harness land ID           repos without GitHub: re-check on top of main, squash-merge, mark done
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from harness import graph, policy, verify
from harness.config import HarnessConfigError

CONTRACT_TIERS = ("T0", "T1")
KEEP = "--no-overwrite-ignore"  # git replaces ignored files (.env) without a word unless told not to
CONTRACT_TEMPLATE = "work/contracts/_TEMPLATE.md"
# The PR and issue labels the process reads or sets. `gh` refuses a label the repo does not have.
LABELS = {
    "director-approved": ("0E8A16", "The Director approves this PR (a new push removes it)"),
    "needs-director": ("D93F0B", "Waits for the Director"),
    "needs-human": ("B60205", "Agents are stuck: needs a decision"),
    "plan": ("1D76DB", "Changes tasks or what done means"),
    "fast-lane": ("FBCA04", "The Director skips the reviewer on an agent-lane PR"),
    "automerged": ("C5DEF5", "Merged by the loop"),
    "tier:T2": ("EDEDED", "Ordinary code; set on the loop's own revert PRs"),
}


def _fail(cmd: str, why: str, hint: str = "", code: int = 3) -> int:
    print(f"ERROR {cmd}: {why}")
    if hint:
        print(f"  hint: {hint}")
    return code


def agent_id() -> str:
    return os.environ.get("AGENT_ID") or getpass.getuser()


def on_github() -> bool:
    return "github.com" in graph.git("remote", "get-url", "origin").stdout and shutil.which("gh") is not None


def gh(*a: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *a], cwd=cwd or graph.ROOT, capture_output=True, text=True)


def missing_labels() -> list[str]:
    r = gh("label", "list", "--limit", "1000", "--json", "name", "--jq", ".[].name")
    if r.returncode:
        raise HarnessConfigError("cannot read the repo's labels", hint=r.stderr.strip() or "gh auth status")
    have = {x.lower() for x in r.stdout.splitlines()}  # GitHub ignores case in label names
    return [name for name in LABELS if name.lower() not in have]


def create_labels() -> None:
    """Add what is missing; labels that exist keep their color and description."""
    for name in (missing := missing_labels()):
        color, about = LABELS[name]
        r = gh("label", "create", name, "--color", color, "--description", about)
        if r.returncode:
            raise HarnessConfigError(f"cannot create the label {name}", hint=r.stderr.strip() or "gh auth status")
    if missing:
        print(f"created labels on GitHub: {', '.join(missing)}")


def fetch() -> None:
    if graph.has_origin() and graph.git("fetch", "-q", "origin").returncode != 0:
        raise HarnessConfigError("cannot fetch origin", hint="check network and credentials")


def slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower())[:30].strip("-")


def sha(ref: str) -> str:
    return graph.git("rev-parse", "-q", "--verify", ref).stdout.strip()


def on_some_branch(root: Path) -> bool:
    refs = graph.git("for-each-ref", "--contains", "HEAD", "refs/heads", "refs/remotes", "refs/tags", cwd=root)
    return bool(refs.stdout.strip())


def is_ancestor(a: str, b: str) -> bool:
    return graph.git("merge-base", "--is-ancestor", a, b).returncode == 0


def branch_of(tid: str) -> tuple[str, str, str] | None:
    """(name, local tip or "", origin tip or "") of the task's branch. Two differently named branches are an error."""
    names = set()
    for prefix in ("refs/heads/", "refs/remotes/origin/"):
        low = tid.lower()  # t-<id>-slug: a Paseo worktree name used as the branch
        pats = [f"{prefix}t/{tid}", f"{prefix}t/{tid}-*", f"{prefix}t-{low}", f"{prefix}t-{low}-*"]
        out = graph.git("for-each-ref", "--format=%(refname)", *pats).stdout.split()
        names |= {r.removeprefix(prefix) for r in out}
    if len(names) > 1:
        raise HarnessConfigError(
            f"{tid} has several branches: {', '.join(sorted(names))}", hint="delete or rename the wrong one"
        )
    if not names:
        return None
    name = names.pop()
    return name, sha(f"refs/heads/{name}"), sha(f"refs/remotes/origin/{name}")


# --- sync ------------------------------------------------------------------------------------------


def sync() -> list[str]:
    """Mark tasks done whose recorded PR was merged. The loop does this too, while it runs."""
    if not on_github():
        return []
    g, _ = graph.main_graph()
    waiting = {t["pr"]: t["id"] for t in g["tasks"] if t["status"] in ("claimed", "in_review") and t.get("pr")}
    merged = [
        n
        for n in waiting
        if json.loads(gh("pr", "view", str(n), "--json", "state").stdout or "{}").get("state") == "MERGED"
    ]
    ids = [waiting[n] for n in merged]
    if not ids:
        return []

    def edit(g: dict, _arch: list[dict]) -> int | None:
        for t in g["tasks"]:
            if t["id"] in ids and t.get("pr") in merged:
                t["status"] = "done"
        return None

    rc, _sha = graph.mutate_main("sync", f"chore(graph): {', '.join(ids)} done", edit)
    return ids if rc == 0 else []


def cmd_sync(_a: argparse.Namespace) -> int:
    fetch()
    ids = sync()
    print(f"sync: {', '.join(ids)} done" if ids else "sync: nothing to update")
    return 0


# --- status ----------------------------------------------------------------------------------------


def reports_file() -> Path:
    return Path.home() / f".{graph._cfg.project.name or graph.ROOT.name}" / "state" / "reports.jsonl"


def main_ci() -> str:
    if not on_github():
        return "none"
    wf = graph._cfg.check.workflow
    r = gh("run", "list", "--branch", graph.MAIN, "--workflow", wf, "--limit", "1", "--json", "status,conclusion")
    try:
        run = json.loads(r.stdout)[0]
    except (ValueError, IndexError):
        return "unknown"
    return {"success": "green", "": run["status"]}.get(run["conclusion"] or "", "RED")


def cmd_status(_a: argparse.Namespace) -> int:
    root = verify.work_root()
    fetch()
    g, arch = graph.main_graph()
    every = graph.combine(g, arch)
    branch = verify.current_branch(root) or "(detached)"
    dirty = "clean" if verify.is_clean(root) else "uncommitted changes"
    print(f"{graph._cfg.project.name}: on {branch} ({dirty}); {graph.MAIN} CI {main_ci()}")
    for line in graph.git("log", "-5", "--format=  %h %s", graph.main_ref()).stdout.splitlines():
        print(line)
    try:
        extra_ids = {t["id"] for t in graph.load()["tasks"]} - {t["id"] for t in every["tasks"]}
    except (OSError, ValueError):
        extra_ids = set()
    if extra_ids:
        print(
            f"note: {len(extra_ids)} planned task(s) on this branch are not on {graph.MAIN} yet, so not counted below"
        )
    for m in g.get("milestones", []):
        ts = [t for t in every["tasks"] if t["milestone"] == m]
        print(f"{m}: {sum(t['status'] == 'done' for t in ts)}/{len(ts)} done")
    for t in g["tasks"]:
        if t["status"] in ("claimed", "in_review", "blocked", "needs-human"):
            extra = f" PR #{t['pr']}" if t.get("pr") else ""
            note = f" | {t['notes']}" if t.get("notes") and t["status"] in ("blocked", "needs-human") else ""
            print(f"{t['status']:<11} {t['id']} [{t['tier']}] {t['title']} ({t.get('claimed_by') or '-'}){extra}{note}")
    if on_github():  # what the loop has parked for the Director
        r = gh(
            "pr", "list", "--label", "needs-director", "--json", "number,title", "-q", '.[] | "#\\(.number) \\(.title)"'
        )
        for line in r.stdout.splitlines() if r.returncode == 0 else []:
            print(f"needs you   PR {line}")
    nxt = graph.ready(every)
    for t in nxt[:3]:
        print(f"ready       {t['id']} [{t['tier']}] {t['title']}")
    if not nxt:
        print("ready       none")
    try:
        n = len(reports_file().read_text().splitlines())
        print(f"reports     {n} harness problem(s) in {reports_file()}")
    except OSError:
        pass
    return 0


# --- add ------------------------------------------------------------------------------------------


def cmd_add(a: argparse.Namespace) -> int:
    """One task, straight onto main (like every graph change). A whole milestone goes through a plan PR."""
    new_id: list[str] = []

    def edit(g: dict, arch: list[dict]) -> int | None:
        ms = g.setdefault("milestones", [])
        m = a.milestone or (ms[-1] if ms else "M0")
        if m not in ms:
            ms.append(m)
        nums = [int(x[1]) for t in g["tasks"] + arch if (x := re.fullmatch(re.escape(m) + r"-(\d+)", t["id"]))]
        tid = f"{m}-{max(nums, default=0) + 1:02d}"
        g["tasks"].append(
            {
                "id": tid,
                "milestone": m,
                "title": a.title,
                "tier": a.tier,
                "deps": a.dep,
                "status": "todo",
                "claimed_by": None,
                "pr": None,
                "acceptance": a.accept,
                "verify": a.verify or [graph._cfg.check.cmd],
                "touches": a.touches,
                "notes": a.why,
            }
        )
        errs = [e for e in [graph.bad_id(tid)] if e] + graph.errors_for(g, arch)
        for e in errs:
            print(e)
        new_id[:] = [tid]
        return 1 if errs else None

    rc, _ = graph.mutate_main("add", f"chore(graph): add {a.title[:60]}", edit)
    if rc == 0:
        print(f"added {new_id[0]} [{a.tier}] {a.title}")
    return rc


# --- start ----------------------------------------------------------------------------------------


def brief(t: dict, root: Path) -> None:
    print(f"\n# {t['id']} [{t['tier']}] {t['title']}")
    if t.get("notes"):
        print(f"why: {t['notes']}")
    print("done when:")
    for x in t["acceptance"]:
        print(f"  - {x}")
    print("verify (from main, fixed):")
    for x in t["verify"]:
        print(f"  - {x}")
    if t["touches"]:
        print(f"expected files (a guide, not a limit): {', '.join(t['touches'])}")
    if t["tier"] in CONTRACT_TIERS:
        c = root / "work" / "contracts" / f"{t['id']}.md"
        if not c.exists() and (root / CONTRACT_TEMPLATE).exists():
            text = (root / CONTRACT_TEMPLATE).read_text()
            c.write_text(text.replace("<ID>", t["id"]).replace("<title>", t["title"]).replace("T?", t["tier"]))
        who = "a reviewer and the Director" if t["tier"] == "T0" else "a reviewer"
        print(
            f"{t['tier']}: write {c.relative_to(root)}, commit it (push if there is a remote), and get approval by {who} before coding"
        )
    first = "once the contract is approved, build it" if t["tier"] in CONTRACT_TIERS else "build it"
    print(f'next: {first}, commit, then `scripts/harness finish --note "..."` (it runs all of the above)')


def cmd_start(a: argparse.Namespace) -> int:
    root = verify.work_root()
    fetch()
    here = verify.current_branch(root)
    on_task = graph.task_of_branch(here)
    graph.main_graph()  # fails with the right hint when the harness is not committed yet
    if not verify.is_clean(root):
        return _fail("start", "uncommitted changes in this checkout", "commit or stash them, or work in a new worktree")
    if not here and not on_some_branch(root):
        return _fail("start", "HEAD is detached and its commits are on no branch", "git switch -c <name> keeps them")
    if done := sync():
        print(f"sync: {', '.join(done)} done")
    if main_ci() == "RED":
        print(f"WARN start: CI on {graph.MAIN} is red; fixing it comes before new work")
    g, arch = graph.main_graph()
    every = graph.combine(g, arch)
    if a.id:
        t = graph.tasks_by_id(every).get(a.id)
        if t is None:
            return _fail("start", f"unknown task {a.id}", "see `scripts/harness status`", 2)
    else:
        if a.resume:
            return _fail("start", "--resume needs a task id", code=2)
        active = [x for x in g["tasks"] if x["status"] in ("claimed", "in_review")]
        tiers = set(a.tiers.split(",")) if a.tiers else None
        t = next((x for x in graph.ready(every, tiers) if not any(graph.overlaps(x, o) for o in active)), None)
        if t is None:
            return _fail("start", "no ready task that is free of overlap", "`scripts/harness status`, or `harness add`")

    if a.resume:
        if t["status"] in ("todo", "done"):
            return _fail("start", f"{t['id']} is {t['status']}; there is nothing to resume")
        found = branch_of(t["id"])
        if found is None:
            return _fail(
                "start",
                f"{t['id']} has no branch to resume",
                f"scripts/harness graph status {t['id']} todo, then start it",
            )
        name, local, remote = found
        if local and remote and not is_ancestor(remote, local) and not is_ancestor(local, remote):
            return _fail(
                "start", f"{name} and origin/{name} have diverged", "reconcile them by hand; both have commits"
            )
        r = graph.git("switch", "-q", KEEP, name, cwd=root)  # a remote-only branch is created and tracked by git
        if r.returncode == 0 and local and remote and is_ancestor(local, remote):
            r = graph.git("merge", "-q", "--ff-only", KEEP, remote, cwd=root)
        if r.returncode:
            return _fail("start", f"cannot switch to {name}: {r.stderr.strip()}")

        def take(g: dict, _arch: list[dict]) -> int | None:
            x = graph.tasks_by_id(g)[t["id"]]
            x["status"], x["claimed_by"] = "claimed", a.agent
            return None

        rc, _ = graph.mutate_main("start", f"chore(graph): claim {t['id']} by {a.agent} (resume)", take)
        if rc:
            return rc
    else:
        if t["status"] != "todo":
            return _fail(
                "start",
                f"{t['id']} is {t['status']} by {t.get('claimed_by')}",
                f"to take it over: scripts/harness start {t['id']} --resume",
            )
        name = here if on_task == t["id"] else f"t/{t['id']}-{slug(t['title'])}".rstrip("-")
        if name != here and (old := branch_of(t["id"])):
            return _fail(
                "start", f"a branch for {t['id']} already exists: {old[0]}", "delete it, or continue it by hand"
            )
        rc = graph.cmd_claim(argparse.Namespace(id=t["id"], agent=a.agent, no_push=False))
        if rc:
            return rc
        if name != here:
            r = graph.git("switch", "-q", KEEP, "-c", name, "--no-track", graph.main_ref(), cwd=root)
            if r.returncode:
                return _fail("start", f"claimed, but cannot create {name}: {r.stderr.strip()}")
    print(f"on branch {name}")
    if a.resume:
        for line in graph.git("log", "--format=  %h %s", f"{graph.main_ref()}..HEAD", cwd=root).stdout.splitlines():
            print(line)
    brief(t, root)
    return 0


# --- finish ---------------------------------------------------------------------------------------


def contract_gap(t: dict, root: Path) -> str:
    """What a T0/T1 contract still lacks, or ""."""
    if t["tier"] not in CONTRACT_TIERS:
        return ""
    f = root / "work" / "contracts" / f"{t['id']}.md"
    verdict, signed = graph.contract_state(f.read_text() if f.is_file() else "")
    if verdict != "APPROVED":
        return "a line starting with CONTRACT APPROVED, by a reviewer"
    return "a line starting with DIRECTOR APPROVED" if t["tier"] == "T0" and not signed else ""


def lane_of(root: Path, branch: str) -> policy.Result:
    base = graph.main_ref()
    files = policy.git_numstat(base, "HEAD", cwd=root)
    return policy.classify(files, [], branch, policy.load_policy())


def pr_body(t: dict, ev: dict, res: policy.Result, root: Path, note: str) -> str:
    log = graph.git("log", "--reverse", "--format=- %s", f"{graph.main_ref()}..HEAD", cwd=root).stdout.strip()
    rows = "\n".join(
        f"| `{r['cmd'].replace('|', chr(92) + '|')}` | {r['exit']} | {r['seconds']}s |" for r in ev["results"]
    )
    manual = "".join(f"\n- [ ] manual: {m}" for m in ev["manual"])
    accept = "\n".join(f"- [ ] {x}" for x in t["acceptance"])
    why = "\n".join(f"- {x}" for x in res.reasons[:8])
    return f"""## What and why
{note or t.get("notes") or t["title"]}

{log}

## Acceptance (the reviewer ticks these)
{accept}{manual}

## Testing
Ran at `{ev["commit"][:12]}`. CI runs the task's verify commands again from the base branch.

| Command | Exit | Time |
|---|---|---|
{rows}

## Risk
Merge lane: **{policy.effective_lane(res)}**
{why}

## How to revert
`git revert` the squash commit of this PR. Say here if that is not enough (migrations, published data).
"""


def cmd_finish(a: argparse.Namespace) -> int:
    root = verify.work_root()
    branch = verify.current_branch(root)
    tid = graph.task_of_branch(branch)
    if not tid:
        return _fail("finish", f"branch '{branch}' is not a task branch (t/<ID>-...)", "scripts/harness start")
    fetch()
    t = verify.find_task(tid)
    if t is None:
        return _fail("finish", f"task {tid} is not on {graph.main_ref()}", code=2)
    if t["status"] == "done":
        return _fail("finish", f"{tid} is already done", "new work needs a new task: scripts/harness add")
    if gap := contract_gap(t, root):
        return _fail("finish", f"work/contracts/{tid}.md lacks {gap}", f"{t['tier']} work agrees on the approach first")
    if not verify.is_clean(root):
        return _fail("finish", "uncommitted changes", "commit them, or remove stray files")
    if graph.git("rev-list", "--count", f"{graph.main_ref()}..HEAD", cwd=root).stdout.strip() == "0":
        return _fail("finish", "no commits on this branch yet")
    ev = verify.fresh_evidence(root, tid, t)
    if ev is None:
        print(f"no passing evidence for this commit; running verify for {tid}")
        ev = verify.run(root, tid, t)
        if not ev["ok"]:
            return _fail(
                "finish", "verify failed; nothing was pushed", "fix the cause, commit, and run finish again", 1
            )
        if not verify.is_clean(root):
            return _fail(
                "finish", "verify left uncommitted files behind", "commit or gitignore them, then finish again"
            )
    if errs := graph.frozen_changes(graph.main_ref(), root / graph.GRAPH_REL_PATH):
        for e in errs:
            print(e)
        return _fail("finish", "this branch edits the task graph", f"git checkout {graph.main_ref()} -- work/", 1)
    res = lane_of(root, branch)
    lane = policy.effective_lane(res)
    pr = None
    if graph.has_origin():
        push = graph.git("push", "-q", "-u", "origin", f"HEAD:refs/heads/{branch}", cwd=root)
        if push.returncode:
            return _fail(
                "finish", f"push rejected: {push.stderr.strip()}", "someone else may have resumed this task", 4
            )
    if on_github():
        found = gh("pr", "list", "--head", branch, "--state", "open", "--json", "number", "-q", ".[0].number", cwd=root)
        if found.returncode:
            return _fail("finish", f"gh failed: {found.stderr.strip()}", "gh auth status", 4)
        body = pr_body(t, ev, res, root, a.note)
        if not found.stdout.strip():
            made = gh(
                "pr", "create", "--base", graph.MAIN, "--head", branch,
                "--title", a.title or f"{tid}: {t['title']}", "--body", body, cwd=root,
            )  # fmt: skip
            if made.returncode:
                return _fail("finish", f"gh pr create failed: {made.stderr.strip()}", code=4)
            pr = int(made.stdout.strip().rsplit("/", 1)[-1])
        else:
            pr = int(found.stdout)
            gh("pr", "comment", str(pr), "--body", f"Updated.\n\n{body}", cwd=root)
    rc = graph.cmd_status(argparse.Namespace(id=tid, state="in_review", pr=pr, reason=None if pr else a.note or None))
    if rc:
        return rc
    print(f"{tid}: lane {lane}" + (f", PR #{pr}" if pr else ""))
    for reason in res.reasons[:5]:
        print(f"  {reason}")
    if lane != "auto":
        print("next: a fresh-context reviewer (`scripts/harness prompt reviewer`), not the author")
    if not on_github():
        print(f"then: scripts/harness land {tid}" + ("" if lane == "auto" else " --approved-by <who>"))
    return 0


# --- land (no GitHub) -----------------------------------------------------------------------------


def cmd_land(a: argparse.Namespace) -> int:
    """A one-machine merge queue. Everything happens in a throwaway worktree of the current main, run by main's own
    harness and policy. Your checkouts and branches are not touched until all checks have passed."""
    if a.inside:
        return land_inside(a)
    if on_github():
        return _fail(
            "land", "this repo has a GitHub remote; merge the PR there", "scripts/harness sync marks it done", 2
        )
    fetch()
    tmp = Path(tempfile.mkdtemp(prefix="harness-land-"))
    wt = tmp / "main"
    try:
        r = graph.git("worktree", "add", "-q", "--detach", str(wt), graph.main_ref())
        if r.returncode:
            return _fail("land", f"cannot create a worktree: {r.stderr.strip()}")
        cmd = [str(wt / "scripts" / "harness"), "land", a.id, "--inside", "--approved-by", a.approved_by]
        env = dict(os.environ)
        url = graph.git("remote", "get-url", "origin").stdout.strip()
        if url.startswith("."):  # git resolves it from the current worktree, which is now somewhere else
            env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{(graph.ROOT / url).resolve()}.insteadOf",
                "GIT_CONFIG_VALUE_0": url,
            }
        return subprocess.run(cmd, cwd=wt, env=env).returncode
    finally:
        graph.git("worktree", "remove", "--force", str(wt))
        shutil.rmtree(tmp, ignore_errors=True)


def land_inside(a: argparse.Namespace) -> int:
    """The part that runs in the throwaway worktree: graph.ROOT is a clean checkout of main."""
    wt = graph.ROOT
    base = sha(graph.main_ref())
    if not base or sha("HEAD") != base or not verify.is_clean(wt):
        return _fail("land", f"internal: not a clean checkout of {graph.main_ref()}", f"scripts/harness land {a.id}", 2)
    t = verify.find_task(a.id)
    if t is None:
        return _fail("land", f"unknown task {a.id}", code=2)
    if t["status"] != "in_review":
        return _fail("land", f"{a.id} is {t['status']}, not in_review", "run `scripts/harness finish` on its branch")
    found = branch_of(a.id)
    if found is None:
        return _fail("land", f"no branch for {a.id}")
    name, local, remote = found
    if local and remote and not is_ancestor(local, remote):
        return _fail(
            "land",
            f"{name} has commits that are not on origin",
            "push them (scripts/harness finish), or delete the local branch",
        )
    tip = remote or local
    if errs := graph.frozen_changes(base, wt / graph.GRAPH_REL_PATH, tip):
        for e in errs:
            print(e)
        return _fail("land", f"{name} edits the task graph", "that goes in separately, approved by the Director", 1)
    res = policy.classify(policy.git_numstat(base, tip, cwd=wt), [], name, policy.load_policy())
    lane = policy.effective_lane(res)
    if lane != "auto" and not a.approved_by:
        for reason in res.reasons[:5]:
            print(f"  {reason}")
        who = "the Director" if lane == "director" else "a reviewer who did not write it"
        return _fail("land", f"lane {lane} needs approval by {who}", f"land {a.id} --approved-by <who>")
    redo = f"bring {name} up to date with {graph.MAIN}, fix, finish, and land again"
    if graph.git("merge", "--squash", tip, cwd=wt).returncode:
        return _fail("land", f"{name} conflicts with {graph.MAIN}", redo, 1)
    msg = f"{a.id}: {t['title']}\n\nLane: {lane}\n" + (f"Approved-by: {a.approved_by}\n" if a.approved_by else "")
    # Commit before the checks run, so whatever they write cannot end up in the result.
    c = graph.git("commit", "-q", "--no-verify", "-m", msg, cwd=wt)
    if c.returncode:
        return _fail("land", f"nothing to land from {name}: {(c.stdout or c.stderr).strip()}", code=1)
    commit = sha("HEAD")
    setup = ["bash scripts/init.sh"] if (wt / "scripts" / "init.sh").is_file() else []
    logs = Path.home() / f".{graph._cfg.project.name}" / "logs"  # outlives this worktree
    logs.mkdir(parents=True, exist_ok=True)
    for i, cmd in enumerate(setup + [c for c in verify.commands(t) if not c.startswith(verify.MANUAL)]):
        r = verify.run_one(cmd, wt, logs / f"land-{a.id}-{i}.log", 1800)
        print(f"{'ok' if r['exit'] == 0 else 'ERROR land:'}  {cmd}")
        if r["exit"]:
            return _fail("land", f"`{cmd}` fails on top of current {graph.MAIN} (log {r['log']})", redo, 1)
    if rc := publish(commit, base, wt, t):
        return rc
    rc = graph.cmd_done(argparse.Namespace(id=a.id, pr=None))
    print(f"landed {a.id}; when you no longer need the branch: git branch -D {name}")
    return rc


def in_the_way(home: Path, base: str, commit: str) -> list[str]:
    """Files in `home` that git would destroy without a word while updating it: it protects local edits by itself,
    but not files it ignores (.env), nor an ignored file where a directory has to go."""
    added = graph.git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", base, commit).stdout
    out = []
    for f in filter(None, added.split("\0")):
        if os.path.lexists(home / f):
            out.append(f)
        for d in list(Path(f).parents)[:-1]:
            p = home / d
            blocked = os.path.lexists(p) and (p.is_symlink() or not p.is_dir())
            if blocked and graph.git("cat-file", "-e", f"{base}:{d.as_posix()}").returncode:
                out.append(d.as_posix())
    return sorted(set(out))


def publish(commit: str, base: str, wt: Path, task: dict) -> int:
    """Move main from `base` to `commit`. Claims land on main while checks run; those touch only the graph, so the
    commit is replayed on top of them. If code moved, or this task itself changed, what was checked no longer holds."""
    for _ in range(5):
        fetch()
        now = sha(graph.main_ref())
        if now != base:
            moved = graph.git("diff", "--name-only", base, now, cwd=wt).stdout.split()
            if moved != [graph.GRAPH_REL_PATH]:
                return _fail("land", f"{graph.MAIN} moved while the checks ran", "run the same command again", 4)
            t = verify.find_task(task["id"]) or {}
            if any(t.get(k) != task.get(k) for k in ("status", *graph.PROTECTED)):
                why = (
                    f"{task['id']} changed while the checks ran (now {t.get('status')}; {t.get('notes') or 'no note'})"
                )
                return _fail("land", why, "scripts/harness graph show " + task["id"])
            graph.git("checkout", "-q", "--force", "--detach", now, cwd=wt)
            if graph.git("cherry-pick", commit, cwd=wt).returncode:
                return _fail("land", "cannot replay on top of new graph commits", "run the same command again", 4)
            base, commit = now, sha("HEAD")
        if graph.has_origin():
            if graph.git("push", "-q", "origin", f"{commit}:refs/heads/{graph.MAIN}").returncode == 0:
                fetch()
                home = graph.main_worktree()
                if home and graph.git("merge", "-q", "--ff-only", KEEP, graph.main_ref(), cwd=home).returncode:
                    print(f"note: {home} was not updated (local changes or commits there); git pull when ready")
                return 0
            continue
        home = graph.main_worktree()
        if home and (mine := in_the_way(home, base, commit)):
            return _fail(
                "land", f"your files in {home} are in the way: {', '.join(mine[:5])}", "move them, then land again"
            )
        step = ["read-tree", "-m", "-u"]  # refuses to overwrite local edits
        if home and (r := graph.git(*step, "-n", base, commit, cwd=home)).returncode:
            return _fail(
                "land",
                f"your files in {home} are in the way: {r.stderr.strip()}",
                "commit or move them, then land again",
            )
        if graph.git("update-ref", f"refs/heads/{graph.MAIN}", commit, base).returncode == 0:
            if home:
                graph.git(*step, base, commit, cwd=home)
            return 0
    return _fail("land", f"{graph.MAIN} kept moving, or it rejects pushes", "run the same command again", 4)


# --- report ---------------------------------------------------------------------------------------


def cmd_report(a: argparse.Namespace) -> int:
    f = reports_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    root = verify.work_root()
    row = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "agent": agent_id(),
        "task": graph.task_of_branch(verify.current_branch(root)),
        "text": a.text,
    }
    with f.open("a") as out:
        out.write(json.dumps(row) + "\n")
    print(f"reported ({f})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="harness", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="where the repo stands: CI, milestones, work in flight, next tasks")
    s.set_defaults(f=cmd_status)
    s = sub.add_parser("add", help="add one task to the graph on main")
    s.add_argument("title")
    s.add_argument("--accept", action="append", required=True, help="observable result (repeatable)")
    s.add_argument("--verify", action="append", default=[], help="command proving it; `manual: ...` for a human check")
    s.add_argument("--tier", default="T2", choices=sorted(graph.TIERS), help="T0 most critical, T3 docs (default T2)")
    s.add_argument("--dep", action="append", default=[])
    s.add_argument("--touches", action="append", default=[], help="narrowest files it will change (repeatable)")
    s.add_argument("--milestone")
    s.add_argument("--why", default="", help="the reason; the builder decides better when it knows it")
    s.set_defaults(f=cmd_add)
    s = sub.add_parser("start", help="claim a task and create its branch")
    s.add_argument("id", nargs="?")
    s.add_argument("--resume", action="store_true", help="take over a claimed / blocked / reviewed task on its branch")
    s.add_argument("--tiers", help="only these tiers, e.g. T2,T3")
    s.add_argument("--agent", default=agent_id(), help="default $AGENT_ID or your user name")
    s.set_defaults(f=cmd_start)
    s = sub.add_parser("finish", help="verify, push, open or update the PR, set in_review")
    s.add_argument("--title")
    s.add_argument("--note", default="", help="what changed and why, for the reviewer")
    s.set_defaults(f=cmd_finish)
    s = sub.add_parser("land", help="repos without GitHub: re-check on main, squash-merge, mark done")
    s.add_argument("id")
    s.add_argument("--approved-by", default="")
    s.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(f=cmd_land)
    s = sub.add_parser("sync", help="mark tasks done whose PR merged")
    s.set_defaults(f=cmd_sync)
    s = sub.add_parser(
        "report", help="log a problem with the harness or environment (missing tool, bad docs, broken step)"
    )
    s.add_argument("text")
    s.set_defaults(f=cmd_report)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if graph.CONFIG_ERROR is not None:
        print(f"ERROR harness-config: {graph.CONFIG_ERROR}")
        return 2
    try:
        return a.f(a)
    except HarnessConfigError as err:
        return _fail(a.cmd, err.message, err.hint, 2)


if __name__ == "__main__":
    sys.exit(main())
