"""Work-graph tool for agent-driven development (stdlib only).

Usage:
  harness graph check [--base REF]          validate DAG; with --base, fail if protected fields changed
  harness graph next [--tiers T2,T3] [--parallel N] [--json]   ready tasks no task in work holds back
  harness graph claim ID --agent NAME [--no-push]
  harness graph status ID STATE [--pr N] [--reason TEXT]
  harness graph done ID [--pr N]            mark done directly on main (post-merge)
  harness graph show ID
  harness graph summary
  harness graph dot
  harness graph archive MILESTONE [--apply] move a done milestone's tasks to work/archive/graph-<M>.json and its
                                       contracts/reviews/progress to work/archive/<M>/
  harness graph ids [--status S,S] [--tiers T0,T1] [--with-tier]   task ids (archived tasks count as done)
  harness graph deps-open ID                deps of ID that are not done (space-separated; empty = ready)
  harness graph add --from TASK.json        add task(s) to the local graph if `check` passes (planners; plan PR)

Archived tasks (work/archive/graph-*.json) are done and stay resolvable: deps, show, summary, check.
Never open work/graph.json or the archive files whole: use these commands.

Output: one summary line; failures as `ERROR <where>: <why>` (greppable).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path

from harness.config import HarnessConfig, HarnessConfigError, archived_tasks, load_runtime_config

# The repo this harness lives in, never the CWD: running the shim from another git repo
# must not read or mutate that repo's graph.
ROOT = Path(__file__).resolve().parent.parent

# Invalid config is fatal for the CLI (main() exits 2); only a missing file means defaults.
CONFIG_ERROR: HarnessConfigError | None = None
try:
    _cfg = load_runtime_config(ROOT)
except HarnessConfigError as _err:
    CONFIG_ERROR, _cfg = _err, HarnessConfig()
GRAPH_REL_PATH = _cfg.project.graph_file
TASK_ID_REGEX = _cfg.project.task_id_regex
MAIN = _cfg.project.main_branch
LOOP = _cfg.loop

GRAPH = ROOT / GRAPH_REL_PATH
STATES = {"todo", "claimed", "in_review", "done", "blocked", "needs-human"}
TIERS = {"T0", "T1", "T2", "T3"}
PROTECTED = ("acceptance", "verify", "tier", "deps", "milestone", "title")
REQUIRED = ("id", "milestone", "title", "tier", "deps", "status", "acceptance", "verify", "touches")


def _graph_path(args: argparse.Namespace) -> Path:
    g = getattr(args, "graph", None)
    return Path(g) if g else GRAPH


def load(path: Path | None = None) -> dict:
    return json.loads((path or GRAPH).read_text())


def save(g: dict, path: Path | None = None) -> None:
    (path or GRAPH).write_text(json.dumps(g, indent=2) + "\n")


# How prompts/inbox.md records an answer; a note that only cites an earlier decision does not start like this
DECISION = re.compile(r"^Director 20\d\d-\d\d-\d\d:")
# `status --reason` appends ` | <state>: <reason>` to a task's notes
STATUS_NOTE = re.compile(r"^(todo|claimed|in_review|done|blocked|needs-human): ")


def newest_note(notes: str) -> str:
    return STATUS_NOTE.sub("", notes.split(" | ")[-1].strip())


def parked(notes: str) -> str | None:
    """Why a blocked / needs-human task asks nothing of the Director now, or None if it does: its newest note starts
    with `parked:`, or it is a Director decision (DECISION) that leaves the Director nothing to do (`Director: `)."""
    note = newest_note(notes)
    if note.startswith("parked:"):
        return note.removeprefix("parked:").strip() or "no reason given"
    segs = notes.split(" | ")  # the Director's words may hold a " | " too: read from where the last note starts
    start = max((i for i, x in enumerate(segs) if STATUS_NOTE.match(x) or DECISION.match(x)), default=0)
    note = STATUS_NOTE.sub("", " | ".join(segs[start:]))
    return note if DECISION.match(note) and "Director: " not in note else None


def tasks_by_id(g: dict) -> dict[str, dict]:
    return {t["id"]: t for t in g["tasks"]}


def archived(path: Path | None = None) -> list[dict]:
    """Tasks moved out of the graph by `archive` (done milestones), from <graph dir>/archive/."""
    return archived_tasks(path or GRAPH)


def _archive_rel(graph_rel: str) -> str:
    return (Path(graph_rel).parent / "archive").as_posix()


def archived_at(ref: str, graph_rel: str = GRAPH_REL_PATH, cwd: Path | None = None) -> list[dict]:
    """archived() as of a git ref (e.g. origin/main), without touching the working tree."""
    d = _archive_rel(graph_rel)
    names = git("ls-tree", "--name-only", f"{ref}:{d}", cwd=cwd).stdout.split()
    out: list[dict] = []
    for n in names:
        if re.fullmatch(r"graph-.+\.json", n):
            out += json.loads(git("show", f"{ref}:{d}/{n}", cwd=cwd).stdout).get("tasks", [])
    return out


def combine(g: dict, arch: list[dict]) -> dict:
    """Read-only view: graph tasks plus archived ones (marked `archived`). Never save() it."""
    return {**g, "tasks": g["tasks"] + [t | {"archived": True} for t in arch]}


def load_all(path: Path | None = None) -> dict:
    return combine(load(path), archived(path))


def task_of_branch(branch: str) -> str | None:
    """t/<ID>-slug -> ID; also t-<id>-slug, a Paseo worktree name that can end up in a pushed branch.
    The one parser for policy, verify and tasks: if they disagree, a branch name can dodge a check."""
    m = re.match(TASK_ID_REGEX, branch or "")
    if m:
        return m.group(1)
    d = re.match(r"^t-([a-z][a-z0-9]*-[0-9][0-9a-z]*)(-|$)", branch or "")
    return d.group(1).upper() if d else None


# A verdict or sign-off is a line of its own that starts with the words; inside a sentence they mean nothing
# ("once CONTRACT APPROVED is there ..."). Keep both in step with harness/agents/_common.sh.
VERDICT = re.compile(r"^[ *_>#-]*CONTRACT (APPROVED|CHANGES)([^A-Za-z0-9 ]| *$| +[^A-Za-z ])", re.M)
DIRECTOR_OK = re.compile(r"^[\s*_>-]*DIRECTOR APPROVED(?:[^\w\s]|\s*$|\s+[^A-Za-z\s])", re.M)


def contract_state(text: str) -> tuple[str, bool]:
    """(the last reviewer verdict: APPROVED, CHANGES or "", did the Director sign off) under `## Review`."""
    review = re.sub(r"<!--.*?-->", "", text.partition("## Review")[2], flags=re.S)  # the template names the words
    return ([""] + [m[1] for m in VERDICT.finditer(review)])[-1], bool(DIRECTOR_OK.search(review))


def bad_id(tid: str) -> str | None:
    """Why a new id would not survive the trip through a branch name, or None."""
    ok = task_of_branch(f"t/{tid}-x") == tid and task_of_branch(f"t/{tid}") == tid
    return None if ok else f"ERROR {tid}: id does not match project.task_id_regex (use capitals, like M1-02 or API0-01)"


def has_origin() -> bool:
    return git("remote", "get-url", "origin").returncode == 0


def main_ref() -> str:
    """Where graph state lives: origin/<main>, or the local <main> branch in a repo without a remote."""
    return f"origin/{MAIN}" if has_origin() else f"refs/heads/{MAIN}"


def main_graph(graph_rel: str = GRAPH_REL_PATH) -> tuple[dict, list[dict]]:
    """The main branch's graph and archive (call after `git fetch origin <main>`)."""
    ref = main_ref()
    r = git("show", f"{ref}:{graph_rel}")
    if r.returncode != 0:
        raise HarnessConfigError(f"no {graph_rel} on {ref}", hint=f"commit the harness files to {MAIN} first")
    return json.loads(r.stdout), archived_at(ref, graph_rel)


def errors_for(g: dict, arch: list[dict] | None = None) -> list[str]:
    errs: list[str] = []
    ids = [t.get("id") for t in g.get("tasks", [])]
    if len(ids) != len(set(ids)):
        errs.append("ERROR graph: duplicate task ids")
    by = tasks_by_id(g)
    arch_ids = {t["id"] for t in arch or []}
    for tid in sorted(arch_ids & set(by)):
        errs.append(f"ERROR {tid}: id is in work/graph.json and in the archive (archived ids are never reused)")
    for t in g["tasks"]:
        tid = t.get("id", "?")
        for k in REQUIRED:
            if k not in t:
                errs.append(f"ERROR {tid}: missing field '{k}'")
        if t.get("status") not in STATES:
            errs.append(f"ERROR {tid}: bad status '{t.get('status')}'")
        if t.get("tier") not in TIERS:
            errs.append(f"ERROR {tid}: bad tier '{t.get('tier')}'")
        for d in t.get("deps", []):
            if d not in by and d not in arch_ids:
                errs.append(f"ERROR {tid}: unknown dep '{d}'")
        if not t.get("acceptance"):
            errs.append(f"ERROR {tid}: empty acceptance (every task needs checkable criteria)")
        if not t.get("verify"):
            errs.append(f"ERROR {tid}: empty verify commands")
        if t.get("needs_local_data", False) not in (True, False, "read"):  # agent hosts
            errs.append(f'ERROR {tid}: needs_local_data must be true, false or "read"')
    # cycle detection
    state: dict[str, int] = {}

    def visit(n: str, stack: list[str]) -> None:
        if state.get(n) == 1:
            errs.append(f"ERROR graph: cycle {' -> '.join(stack + [n])}")
            return
        if state.get(n) == 2 or n not in by:
            return
        state[n] = 1
        for d in by[n].get("deps", []):
            visit(d, stack + [n])
        state[n] = 2

    for n in by:
        visit(n, [])
    return errs


def protected_changes(base_ref: str, path: Path | None = None) -> list[str]:
    p = (path or GRAPH).resolve()
    # Diff in the checkout the graph file is in. In CI that is the PR checkout while ROOT is the base branch's.
    top = git("rev-parse", "--show-toplevel", cwd=p.parent)
    root = Path(top.stdout.strip()).resolve() if top.returncode == 0 else ROOT
    rel = p.relative_to(root).as_posix() if p.is_relative_to(root) else GRAPH_REL_PATH

    def show(ref: str) -> str | None:
        r = git("show", f"{ref}:{rel}", cwd=root)
        return r.stdout if r.returncode == 0 else None

    old_raw = show(base_ref)
    if old_raw is None:
        return []  # graph is new on this branch
    # A task moved to the archive is not deleted: compare graph ∪ archive on both sides.
    old = tasks_by_id(combine(json.loads(old_raw), archived_at(base_ref, rel, root)))
    new = tasks_by_id(load_all(p))
    # Judge only what THIS branch changed. A branch cut before newer tasks landed on main
    # doesn't "delete" them; comparing against main's tip would blame every stale PR.
    # Diff against the merge-base graph instead (falls back to base_ref if unavailable).
    mb = git("merge-base", base_ref, "HEAD", cwd=root)
    if mb.returncode == 0 and (fork := show(mb.stdout.strip())) is not None:
        old = tasks_by_id(combine(json.loads(fork), archived_at(mb.stdout.strip(), rel, root)))
    errs = []
    for tid, ot in old.items():
        nt = new.get(tid)
        if nt is None:
            errs.append(f"ERROR {tid}: task deleted from graph and archive (needs a Director-approved 'plan' PR)")
            continue
        for k in PROTECTED:
            if ot.get(k) != nt.get(k):
                errs.append(f"ERROR {tid}: protected field '{k}' changed (needs a 'plan' PR)")
    return errs


def frozen_changes(base_ref: str, path: Path, head: str = "HEAD") -> list[str]:
    """Any change to the graph or its archive between the merge base and `head`. Status lives on main and is never
    set by a PR, so an ordinary branch has no reason to touch these files. Git sees a symlink swap too."""
    d = Path(os.path.abspath(path)).parent
    root = Path(git("rev-parse", "--show-toplevel", cwd=d).stdout.strip())
    rel = d.resolve().relative_to(root.resolve()) / path.name
    r = git(
        "diff",
        "--name-only",
        "--no-renames",
        f"{base_ref}...{head}",
        "--",
        str(rel),
        str(rel.parent / "archive"),
        cwd=root,
    )
    if r.returncode:
        return [f"ERROR graph: cannot compare with {base_ref}: {r.stderr.strip()}"]
    return [f"ERROR {f}: changed on this branch (tasks change only in a PR labelled 'plan')" for f in r.stdout.split()]


def ready(g: dict, tiers: set[str] | None = None) -> list[dict]:
    """Ready todo tasks of `g`; pass combine(g, archived) so deps on archived ids resolve (as done)."""
    by = tasks_by_id(g)
    out = []
    for t in g["tasks"]:
        if t["status"] != "todo":
            continue
        if tiers and t["tier"] not in tiers:
            continue
        if all(by[d]["status"] == "done" for d in t["deps"]):
            out.append(t)
    # priority: milestone order, then number of tasks this unblocks (desc), then id
    dependents = {tid: 0 for tid in by}
    for t in g["tasks"]:
        for d in t["deps"]:
            dependents[d] += 1
    order = {m: i for i, m in enumerate(g.get("milestones", []))}
    out.sort(key=lambda t: (order.get(t["milestone"], 99), -dependents[t["id"]], t["id"]))
    return out


def overlaps(a: dict, b: dict) -> list[str]:
    """The paths both tasks touch (of a directory and a file in it: the file), except `loop.shared_files`."""
    both = {
        max(x, y, key=len)
        for x in a.get("touches", [])
        for y in b.get("touches", [])
        if x.startswith(y) or y.startswith(x)
    }
    return sorted(p for p in both if not any(fnmatch.fnmatchcase(p, s) for s in LOOP.shared_files))


Held = dict[str, dict[str, list[str]]]  # {task: {the task that holds it: the paths both touch}}


def pick(g: dict, cands: list[dict], slots: int, pr_files: dict[int, list[str]]) -> tuple[list[dict], Held]:
    """(up to `slots` of the ready tasks `cands` to start, the ones held back by overlap).

    A task being built holds what it plans to touch. One in review holds only what its open PR changes:
    `pr_files` = {number: paths} of the open PRs. Not in there: the plan counts."""
    active = []
    for t in g.get("tasks", []):
        if t.get("status") == "in_review" and len(files := pr_files.get(t.get("pr"), [])) in range(1, 100):
            active.append(t | {"touches": files})  # gh lists at most 100 files of a PR: then the plan counts
        elif t.get("status") in ("claimed", "in_review"):
            active.append(t)
    picked: list[dict] = []
    held: Held = {}
    for t in cands:
        if by := {o["id"]: paths for o in active + picked if (paths := overlaps(t, o))}:
            held[t["id"]] = by
        elif len(picked) < slots:
            picked.append(t)
    return picked, held


def held_line(held: Held) -> str:
    """`9 tasks held by overlap: 8 by M1-02, 2 by M1-04` (two tasks can hold the same one), or ""."""
    if not held:
        return ""
    n = Counter(o for by in held.values() for o in by)
    who = ", ".join(f"{k} by {o}" for o, k in n.most_common())
    return f"{len(held)} task{'s' if len(held) > 1 else ''} held by overlap: {who}"


def loop_plan(picked: list[dict], held: Held, slots: int, since: dict[str, float], now: float) -> dict:
    """What dispatch.sh does in this pass. `late`: held for `loop.overlap_wait_minutes` with a slot free, least
    overlap first; it starts one of them. `since` = when each held task was first seen held, kept between passes."""
    since = {i: since.get(i, now) for i in held}
    wait = LOOP.overlap_wait_minutes * 60
    late = [i for i in held if wait and len(picked) < slots and now - since[i] >= wait]
    # ponytail: a directory counts as one path; weigh by size if that picks badly
    late.sort(key=lambda i: sum(len(paths) for paths in held[i].values()))

    def why(i: str) -> str:
        what = "; ".join(f"{o} ({', '.join(paths)})" for o, paths in held[i].items())
        return f"held {int(now - since[i]) // 60} min, overlaps {what}"

    return {
        "start": [t["id"] for t in picked],
        "late": [{"id": i, "why": why(i)} for i in late],
        "held": held_line(held),
        "since": since,
    }


def cmd_check(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    g, arch = load(gp), archived(gp)
    errs = errors_for(g, arch)
    if args.base:
        errs += frozen_changes(args.base, gp) if args.frozen else protected_changes(args.base, path=gp)
    for e in errs:
        print(e)
    print(
        f"graph check: {len(g['tasks'])} tasks"
        + (f" (+{len(arch)} archived)" if arch else "")
        + f", {len(errs)} errors"
    )
    return 1 if errs else 0


def cmd_next(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    g = load_all(gp)
    tiers = set(args.tiers.split(",")) if args.tiers else None
    cands = ready(g, tiers)
    prs = json.loads(sys.stdin.read().strip() or "[]") if args.loop else []
    picked, held = pick(g, cands, args.parallel, {p["number"]: [f["path"] for f in p["files"]] for p in prs})
    if args.loop:
        try:
            since = json.loads(Path(args.loop).read_text())
        except (OSError, ValueError):  # first pass, or cut off while writing: the wait starts now
            since = {}
        print(json.dumps(loop_plan(picked, held, args.parallel, since, time.time())))
        return 0
    if args.json:
        print(json.dumps([t["id"] for t in picked]))
    else:
        for t in picked:
            print(f"{t['id']}  [{t['tier']}]  {t['title']}")
        if not picked:
            print(held_line(held) or "no ready task")
    return 0 if picked else 3


def git(*a: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *a], cwd=cwd or ROOT, capture_output=True, text=True)


def commit_graph_on_main(content: str, message: str, graph_rel: str = GRAPH_REL_PATH) -> str:
    """Return a commit = the main branch with the graph file replaced by `content`."""
    gitdir = git("rev-parse", "--absolute-git-dir").stdout.strip()  # works in worktrees (.git is a file)
    index = Path(gitdir) / f"graph-claim-index-{os.getpid()}"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    ref = main_ref()

    def run(*a: str, stdin: str | None = None) -> str:
        return subprocess.run(
            list(a), cwd=ROOT, env=env, input=stdin, capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        blob = run("git", "hash-object", "-w", "--stdin", stdin=content)
        run("git", "read-tree", ref)
        run("git", "update-index", "--cacheinfo", f"100644,{blob},{graph_rel}")
        tree = run("git", "write-tree")
        if tree == run("git", "rev-parse", f"{ref}^{{tree}}"):
            return run("git", "rev-parse", ref)
        return run("git", "commit-tree", tree, "-p", ref, "-m", message)
    finally:
        index.unlink(missing_ok=True)


def main_worktree() -> Path | None:
    """The checkout that has the main branch checked out, if any."""
    path = None
    for line in git("worktree", "list", "--porcelain").stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[9:])
        elif line == f"branch refs/heads/{MAIN}":
            return path
    return None


def _advance_local_main(commit: str, old: str, graph_rel: str) -> bool:
    """No remote: compare-and-swap refs/heads/<main>, then refresh the graph file where main is checked out."""
    wt, dirty = main_worktree(), ""
    # another writer updates the ref a moment before the file, so look twice before calling it the user's edit
    for wait in (0, 0.2, 0.5, 1):
        time.sleep(wait)
        if not wt or not (dirty := git("status", "--porcelain", "--", graph_rel, cwd=wt).stdout.strip()):
            break
    if wt and dirty:
        raise HarnessConfigError(f"{wt / graph_rel} has uncommitted edits", hint="commit or restore that file first")
    if git("update-ref", f"refs/heads/{MAIN}", commit, old).returncode != 0:
        return False
    if wt:
        git("checkout", "-q", "HEAD", "--", graph_rel, cwd=wt)
    return True


def mutate_main(
    cmd: str, message: str, edit: Callable[[dict, list[dict]], int | None], graph_rel: str = GRAPH_REL_PATH
) -> tuple[int, str]:
    """Apply `edit(graph, archive)` as one commit on the main branch, from any branch or worktree.

    The commit is built in a throwaway index, so the caller's branch and files are untouched. A lost race
    (someone else moved main) retries on the new main, up to 3 times. `edit` returns an exit code to stop.
    Returns (exit code, new commit sha or "" when nothing changed).
    """
    for _attempt in range(3):
        remote = has_origin()
        if remote and git("fetch", "-q", "origin", MAIN).returncode != 0:
            print(f"ERROR {cmd}: cannot fetch origin/{MAIN}")
            return 4, ""
        old = git("rev-parse", "-q", "--verify", main_ref()).stdout.strip()
        g, arch = main_graph(graph_rel)
        if (rc := edit(g, arch)) is not None:
            return rc, ""
        commit = commit_graph_on_main(json.dumps(g, indent=2) + "\n", message, graph_rel)
        if commit == old:
            return 0, ""
        if remote:
            ok = git("push", "-q", "origin", f"{commit}:refs/heads/{MAIN}").returncode == 0
        else:
            ok = _advance_local_main(commit, old, graph_rel)
        if ok:
            return 0, commit
    print(f"ERROR {cmd}: push to {MAIN} rejected 3 times (another agent moved first, or {MAIN} is protected); retry")
    return 4, ""


def _rel(gp: Path) -> str:
    return gp.relative_to(ROOT).as_posix() if gp.is_relative_to(ROOT) else GRAPH_REL_PATH


def _pushes_main(args: argparse.Namespace) -> bool:
    """Only the repo's own graph may be written to origin/main. An explicit --graph path
    (tests, scratch files) must never push, or a unit test could rewrite main's graph."""
    return getattr(args, "graph", None) is None


def cmd_claim(args: argparse.Namespace) -> int:
    """Claim a task on origin/main from any branch or worktree.

    Builds the claim commit on top of origin/main in a throwaway index, without touching
    the current branch or working tree, and pushes it to main. A rejected push means
    another agent moved main first, so retry on the new main (up to 3 times).
    """
    gp = _graph_path(args)
    if args.no_push or not _pushes_main(args):
        g = load(gp)
        if (rc := _refuse_archived("claim", args.id, archived(gp))) is not None:
            return rc
        t = tasks_by_id(g).get(args.id)
        if not t or t["status"] != "todo" or t not in ready(combine(g, archived(gp))):
            print(f"ERROR claim: {args.id} is not ready")
            return 3
        t["status"], t["claimed_by"] = "claimed", args.agent
        save(g, gp)
        print(f"claimed {args.id} (local only)")
        return 0

    def edit(g: dict, arch: list[dict]) -> int | None:
        if (rc := _refuse_archived("claim", args.id, arch)) is not None:
            return rc
        t = tasks_by_id(g).get(args.id)
        if not t:
            print(f"ERROR claim: unknown task {args.id}")
            return 2
        if t["status"] != "todo" or t not in ready(combine(g, arch)):
            print(f"ERROR claim: {args.id} is not ready on {main_ref()} (status={t['status']})")
            return 3
        t["status"], t["claimed_by"] = "claimed", args.agent
        return None

    # No local mirror: an uncommitted graph.json edit kept every builder worktree dirty.
    rc, sha = mutate_main("claim", f"chore(graph): claim {args.id} by {args.agent}", edit, _rel(gp))
    if rc == 0:
        print(f"claimed {args.id} on {MAIN} ({sha[:7]})")
    return rc


def _refuse_archived(cmd: str, tid: str, arch: list[dict]) -> int | None:
    """claim/status on an archived id: exit 3 + hint; done: already done (0). None: not archived."""
    t = next((a for a in arch if a["id"] == tid), None)
    if t is None:
        return None
    if cmd == "done":
        print(f"{tid} already done (archived)")
        return 0
    print(f"ERROR {cmd}: {tid} is archived (done in milestone {t.get('milestone')})")
    hint = (
        "archived tasks are done; pick another with graph.py next"
        if cmd == "claim"
        else "reopening an archived task needs a plan PR that moves it back to work/graph.json"
    )
    print(f"  hint: {hint}")
    return 3


def cmd_done(args: argparse.Namespace) -> int:
    """Mark a task done on origin/main (after its PR merged). Same worktree-safe path as claim."""
    gp = _graph_path(args)
    if not _pushes_main(args):
        g = load(gp)
        if (rc := _refuse_archived("done", args.id, archived(gp))) is not None:
            return rc
        t = tasks_by_id(g).get(args.id)
        if not t:
            print(f"ERROR done: unknown task {args.id}")
            return 2
        t["status"] = "done"
        if args.pr:
            t["pr"] = args.pr
        save(g, gp)
        print(f"{args.id} -> done (local only: explicit --graph)")
        return 0

    def edit(g: dict, arch: list[dict]) -> int | None:
        if (rc := _refuse_archived("done", args.id, arch)) is not None:
            return rc
        t = tasks_by_id(g).get(args.id)
        if not t:
            print(f"ERROR done: unknown task {args.id}")
            return 2
        if t["status"] == "done":
            return None  # no change
        t["status"] = "done"
        if args.pr:
            t["pr"] = args.pr
        return None

    msg = f"chore(graph): {args.id} done" + (f" (#{args.pr})" if args.pr else "")
    before = _rel(gp)
    rc, sha = mutate_main("done", msg, edit, before)
    if rc == 0 and not any(a["id"] == args.id for a in archived_at(main_ref(), before)):
        print(f"{args.id} -> done on {MAIN} ({sha[:7]})" if sha else f"{args.id} already done")
    return rc


def _apply_status(t: dict, args: argparse.Namespace) -> None:
    t["status"] = args.state
    if args.pr:
        t["pr"] = args.pr
    if args.reason:
        t["notes"] = (t.get("notes", "") + f" | {args.state}: {args.reason}").strip(" |")
    if args.state == "todo":
        t["claimed_by"] = None


def cmd_status(args: argparse.Namespace) -> int:
    """Set a task's status on the main branch (like claim/done), never on the current branch.

    Graph state lives on main only; editing the graph on a PR branch made every parallel PR
    conflict on the same file. --local keeps the old working-tree behaviour (tests/offline).
    """
    if args.state not in STATES:
        print(f"ERROR status: state must be one of {sorted(STATES)}")
        return 2
    gp = _graph_path(args)
    # An explicit --graph path (tests, scratch files) is never the repo's main graph: always
    # edit it locally. Pushing would rewrite origin/main with a fixture.
    if getattr(args, "local", False) or not _pushes_main(args):
        g = load(gp)
        if (rc := _refuse_archived("status", args.id, archived(gp))) is not None:
            return rc
        t = tasks_by_id(g).get(args.id)
        if not t:
            print(f"ERROR status: unknown task {args.id}")
            return 2
        _apply_status(t, args)
        save(g, gp)
        print(f"{args.id} -> {args.state} (local only)")
        return 0

    def edit(g: dict, arch: list[dict]) -> int | None:
        if (rc := _refuse_archived("status", args.id, arch)) is not None:
            return rc
        t = tasks_by_id(g).get(args.id)
        if not t:
            print(f"ERROR status: unknown task {args.id}")
            return 2
        _apply_status(t, args)
        return None

    msg = f"chore(graph): {args.id} {args.state}" + (f" (#{args.pr})" if args.pr else "")
    rc, sha = mutate_main("status", msg, edit, _rel(gp))
    if rc == 0:
        print(
            f"{args.id} -> {args.state} on {MAIN} ({sha[:7]})"
            if sha
            else f"{args.id} is already {args.state} on {MAIN}"
        )
    return rc


def cmd_show(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    t = None
    if _pushes_main(args) and git("cat-file", "-e", f"{main_ref()}:{_rel(gp)}").returncode == 0:
        t = tasks_by_id(combine(*main_graph(_rel(gp)))).get(args.id)  # a branch's copy has a stale status
    t = t or tasks_by_id(load_all(gp)).get(args.id)
    if not t:
        print(f"ERROR show: unknown task {args.id}")
        return 2
    print(json.dumps(t, indent=2))
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    g = load_all(gp)
    ready_ids = {t["id"] for t in ready(g)}
    done = {t["id"] for t in g["tasks"] if t["status"] == "done"}
    for m in g.get("milestones", []):
        ts = [t for t in g["tasks"] if t["milestone"] == m]
        if not ts:
            print(f"{m}: not planned")
            continue
        c = {s: sum(t["status"] == s for t in ts) for s in STATES}
        # a needs-human task with open deps is a reminder for later, not an ask today
        flags = [
            t["id"] for t in ts if t["status"] == "blocked" or (t["status"] == "needs-human" and set(t["deps"]) <= done)
        ]
        print(
            f"{m}: {c['done']}/{len(ts)} done, {c['in_review']} review, {c['claimed']} active, "
            f"{sum(t['id'] in ready_ids for t in ts)} ready" + (f", ATTENTION {','.join(flags)}" if flags else "")
        )
    return 0


def cmd_dot(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    g = load_all(gp)
    color = {
        "done": "green",
        "in_review": "orange",
        "claimed": "yellow",
        "blocked": "red",
        "needs-human": "red",
        "todo": "white",
    }
    print("digraph tasks {\n  rankdir=LR; node [shape=box, style=filled];")
    for t in g["tasks"]:
        print(f'  "{t["id"]}" [label="{t["id"]}\\n{t["title"][:28]}", fillcolor={color[t["status"]]}];')
        for d in t["deps"]:
            print(f'  "{d}" -> "{t["id"]}";')
    print("}")
    return 0


ARCHIVE_KINDS = ("contracts", "reviews", "progress")


def archive_plan(g: dict, milestone: str, work: Path) -> tuple[list[str], list[tuple[Path, Path]]]:
    """Return (not-done task ids, [(src, dst)]) for archiving `milestone` under `work`."""
    ts = [t for t in g["tasks"] if t["milestone"] == milestone]
    pending = [t["id"] for t in ts if t["status"] != "done"]
    # task id must be a whole `-`-delimited token: M0-1 must not match M0-10
    pat = re.compile(r"(?:^|-)(?:" + "|".join(re.escape(t["id"]) for t in ts) + r")(?:-|\.md$)") if ts else None
    moves = [
        (f, work / "archive" / milestone / kind / f.name)
        for kind in ARCHIVE_KINDS
        if (work / kind).is_dir()
        for f in sorted((work / kind).iterdir())
        if pat and f.is_file() and pat.search(f.name)
    ]
    return pending, moves


def cmd_archive(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    g = load(gp)
    afile = gp.parent / "archive" / f"graph-{args.milestone}.json"
    arel = (Path(GRAPH_REL_PATH).parent / "archive" / afile.name).as_posix()
    # also on main: a second archive PR for the same milestone must not clobber the first
    on_main = _pushes_main(args) and git("cat-file", "-e", f"{main_ref()}:{arel}").returncode == 0
    if afile.exists() or on_main:
        print(
            f"ERROR archive: {args.milestone} already archived ({arel} exists"
            + (f" on {main_ref()})" if on_main else ")")
        )
        return 4
    if args.milestone not in {t["milestone"] for t in g["tasks"]}:
        print(f"ERROR archive: no tasks in milestone {args.milestone}")
        return 2
    pending, moves = archive_plan(g, args.milestone, gp.parent)
    if pending:
        print(f"ERROR archive: {args.milestone} not done: {','.join(pending)}")
        return 3
    clashes = [d for _, d in moves if d.exists()]
    if clashes:  # rename would silently overwrite an archived file
        for d in clashes:
            print(f"ERROR archive: {d.relative_to(gp.parent)} already exists")
        return 4
    for src, dst in moves:
        if args.apply:
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        verb = "moved" if args.apply else "would move"
        print(f"{verb} {src.relative_to(gp.parent)} -> {dst.relative_to(gp.parent)}")
    ts = [t for t in g["tasks"] if t["milestone"] == args.milestone]
    body = json.dumps({"milestone": args.milestone, "tasks": ts}, indent=2) + "\n"
    rest = {**g, "tasks": [t for t in g["tasks"] if t["milestone"] != args.milestone]}
    nbytes = len(json.dumps(g, indent=2)) - len(json.dumps(rest, indent=2))
    verb = "moved" if args.apply else "would move"
    print(f"{verb} {len(ts)} tasks ({nbytes} bytes) to {afile.relative_to(gp.parent)}")
    if args.apply:
        afile.parent.mkdir(parents=True, exist_ok=True)
        afile.write_text(body)
        save(rest, gp)
    print(
        f"archive {args.milestone}: {len(ts)} tasks, {len(moves)} files"
        + ("" if args.apply else " (dry-run; --apply to move)")
    )
    return 0


def cmd_ids(args: argparse.Namespace) -> int:
    gp = _graph_path(args)
    sts = set(args.status.split(",")) if args.status else None
    tiers = set(args.tiers.split(",")) if args.tiers else None
    for t in load_all(gp)["tasks"]:
        if (sts is None or t["status"] in sts) and (tiers is None or t["tier"] in tiers):
            print(f"{t['id']} {t['tier']}" if args.with_tier else t["id"])
    return 0


def cmd_deps_open(args: argparse.Namespace) -> int:
    by = tasks_by_id(load_all(_graph_path(args)))
    if args.id not in by:
        print(f"ERROR deps-open: unknown task {args.id}")
        return 2
    print(" ".join(d for d in by[args.id]["deps"] if by.get(d, {}).get("status") != "done"))
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    """Append task(s) to the local graph if `check` still passes; the file is untouched otherwise."""
    gp = _graph_path(args)
    try:
        new = json.loads(Path(args.from_).read_text())
    except (OSError, ValueError) as err:
        print(f"ERROR add: cannot read {args.from_}: {err}")
        return 2
    new = new if isinstance(new, list) else [new]
    g = load(gp)
    g["tasks"] += [{"status": "todo", "claimed_by": None, "pr": None} | t for t in new]
    for m in (t.get("milestone") for t in new):
        if m and m not in g.setdefault("milestones", []):
            g["milestones"].append(m)
    errs = [e for t in new if (e := bad_id(t.get("id", "")))] + errors_for(g, archived(gp))
    for e in errs:
        print(e)
    if errs:
        print(f"add: 0 tasks added, {len(errs)} errors")
        return 1
    save(g, gp)
    print(f"add: {len(new)} task(s) added: {', '.join(t['id'] for t in new)}")
    return 0


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog or "harness graph",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--graph", help="Path to graph.json (default: from .harness.toml or work/graph.json)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("check")
    s.add_argument("--base")
    s.add_argument("--frozen", action="store_true", help="with --base: fail on any graph change (PRs without `plan`)")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_check)
    s = sub.add_parser("next")
    s.add_argument("--tiers")
    s.add_argument("--parallel", type=int, default=1)
    s.add_argument("--json", action="store_true")
    s.add_argument(
        "--loop",
        metavar="FILE",
        help="for dispatch.sh: print the whole plan as JSON; open PRs (gh: number,files) on stdin, FILE = its last `since`",
    )
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_next)
    s = sub.add_parser("claim")
    s.add_argument("id")
    s.add_argument("--agent", required=True)
    s.add_argument("--no-push", action="store_true")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_claim)
    s = sub.add_parser("status")
    s.add_argument("id")
    s.add_argument("state")
    s.add_argument("--pr", type=int)
    s.add_argument("--reason")
    s.add_argument("--local", action="store_true", help="edit the working-tree graph only (no push)")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_status)
    s = sub.add_parser("done")
    s.add_argument("id")
    s.add_argument("--pr", type=int)
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_done)
    s = sub.add_parser("show")
    s.add_argument("id")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_show)
    s = sub.add_parser("summary")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_summary)
    s = sub.add_parser("dot")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_dot)
    s = sub.add_parser("archive")
    s.add_argument("milestone")
    s.add_argument("--apply", action="store_true", help="move files (default: dry-run)")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_archive)
    s = sub.add_parser("ids")
    s.add_argument("--status", help="comma-separated states (default: all)")
    s.add_argument("--tiers", help="comma-separated tiers (default: all)")
    s.add_argument("--with-tier", action="store_true", help="print `<id> <tier>`")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_ids)
    s = sub.add_parser("deps-open")
    s.add_argument("id")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_deps_open)
    s = sub.add_parser("add")
    s.add_argument("--from", dest="from_", required=True, help="JSON file: one task object or a list")
    s.add_argument("--graph", default=argparse.SUPPRESS)
    s.set_defaults(f=cmd_add)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    if CONFIG_ERROR is not None:
        print(f"ERROR harness-config: {CONFIG_ERROR}")
        return 2
    try:
        return a.f(a)
    except HarnessConfigError as err:
        print(f"ERROR graph: {err}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
