"""`graph.py status` writes to origin/main, never the working tree.

Editing work/graph.json on a PR branch made every parallel PR conflict on that file,
so a regression here is costly. Each test runs a copy of scripts/graph.py inside a
scratch clone of a scratch bare origin.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = "T-01"
GRAPH = {
    "milestones": ["M0"],
    "tasks": [
        {
            "id": TASK,
            "milestone": "M0",
            "title": "scratch task",
            "tier": "T2",
            "deps": [],
            "status": "claimed",
            "claimed_by": "agent-x",
            "acceptance": ["works"],
            "verify": ["true"],
            "touches": ["src/"],
        }
    ],
}
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *a: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    """A clone on branch feat/x whose origin is a bare repo with the graph on main."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "checkout", "-q", "-b", "main")
    (work / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "graph.py", work / "scripts" / "graph.py")
    # scripts/graph.py is a shim over the harness package
    shutil.copytree(ROOT / "harness", work / "harness", ignore=shutil.ignore_patterns("__pycache__"))
    (work / ".gitignore").write_text("__pycache__/\n")
    (work / "work").mkdir()
    (work / "work" / "graph.json").write_text(json.dumps(GRAPH, indent=2) + "\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "-b", "feat/x")
    return work


def status(work: Path, *a: str) -> subprocess.CompletedProcess:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        [sys.executable, "scripts/graph.py", "status", *a],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )


def task_on(work: Path, ref: str) -> dict:
    g = json.loads(git(work, "show", f"{ref}:work/graph.json"))
    return next(t for t in g["tasks"] if t["id"] == TASK)


def local_task(work: Path) -> dict:
    g = json.loads((work / "work" / "graph.json").read_text())
    return next(t for t in g["tasks"] if t["id"] == TASK)


def test_status_pushes_to_main_and_leaves_branch_clean(clone: Path) -> None:
    head = git(clone, "rev-parse", "HEAD")
    r = status(clone, TASK, "in_review", "--pr", "99")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{TASK} -> in_review on main" in r.stdout
    assert git(clone, "status", "--porcelain") == ""
    assert git(clone, "rev-parse", "HEAD") == head  # feature branch untouched
    assert git(clone, "branch", "--show-current").strip() == "feat/x"
    git(clone, "fetch", "-q", "origin", "main")
    t = task_on(clone, "origin/main")
    assert (t["status"], t["pr"]) == ("in_review", 99)
    assert git(clone, "log", "-1", "--format=%s", "origin/main").strip() == f"chore(graph): {TASK} in_review (#99)"
    changed = git(clone, "diff", "--name-only", "origin/main~1", "origin/main").split()
    assert changed == ["work/graph.json"]  # main only takes graph-only chore commits


def test_status_local_edits_only_working_tree(clone: Path) -> None:
    main_before = git(clone, "rev-parse", "origin/main")
    r = status(clone, TASK, "blocked", "--reason", "needs secret", "--local")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "(local only)" in r.stdout
    assert git(clone, "status", "--porcelain").split() == ["M", "work/graph.json"]
    t = local_task(clone)
    assert t["status"] == "blocked"
    assert "needs secret" in t["notes"]
    git(clone, "fetch", "-q", "origin", "main")
    assert git(clone, "rev-parse", "origin/main") == main_before
    assert task_on(clone, "origin/main")["status"] == "claimed"


@pytest.mark.parametrize("local", [False, True])
def test_unknown_task_is_rc2(clone: Path, local: bool) -> None:
    r = status(clone, "NOPE", "todo", *(["--local"] if local else []))
    assert r.returncode == 2
    assert "ERROR status: unknown task NOPE" in r.stdout
    assert git(clone, "status", "--porcelain") == ""


@pytest.mark.parametrize("local", [False, True])
def test_invalid_state_is_rc2(clone: Path, local: bool) -> None:
    main_before = git(clone, "rev-parse", "origin/main")
    r = status(clone, TASK, "bogus", *(["--local"] if local else []))
    assert r.returncode == 2
    assert "ERROR status: state must be one of" in r.stdout
    assert git(clone, "status", "--porcelain") == ""
    git(clone, "fetch", "-q", "origin", "main")
    assert git(clone, "rev-parse", "origin/main") == main_before


@pytest.mark.parametrize(
    "cmd",
    [
        ["status", TASK, "in_review", "--pr", "7"],
        ["done", TASK, "--pr", "7"],
        ["claim", TASK, "--agent", "a"],
    ],
)
def test_explicit_graph_path_never_pushes_to_main(clone: Path, tmp_path: Path, cmd: list[str]) -> None:
    # Regression: a unit test called `status --graph <fixture>` without --local,
    # and the push path wrote the repo's real graph to origin/main.
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(GRAPH, indent=2) + "\n")
    before = git(clone, "ls-remote", "origin", "main")
    env = {**os.environ, **GIT_ENV}
    r = subprocess.run(
        [sys.executable, "scripts/graph.py", "--graph", str(fixture), *cmd],
        cwd=clone,
        env=env,
        capture_output=True,
        text=True,
    )
    assert git(clone, "ls-remote", "origin", "main") == before, r.stdout + r.stderr


def test_check_base_ignores_tasks_added_to_main_after_branch_point(clone: Path) -> None:
    # A stale PR branch must not be blamed for tasks main gained after it forked.
    git(clone, "checkout", "-q", "main")
    g = json.loads((clone / "work" / "graph.json").read_text())
    g["tasks"].append({**g["tasks"][0], "id": "T-02", "title": "added on main later"})
    (clone / "work" / "graph.json").write_text(json.dumps(g, indent=2) + "\n")
    git(clone, "commit", "-qam", "main gains T-02")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "checkout", "-q", "feat/x")  # forked before T-02
    (clone / "README").write_text("unrelated change\n")
    git(clone, "add", "README")
    git(clone, "commit", "-qm", "unrelated")
    git(clone, "fetch", "-q", "origin")
    env = {**os.environ, **GIT_ENV}
    r = subprocess.run(
        [sys.executable, "scripts/graph.py", "check", "--base", "origin/main"],
        cwd=clone,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_check_base_still_catches_real_edit_on_branch(clone: Path) -> None:
    g = json.loads((clone / "work" / "graph.json").read_text())
    g["tasks"][0]["acceptance"] = ["weakened"]
    (clone / "work" / "graph.json").write_text(json.dumps(g, indent=2) + "\n")
    git(clone, "commit", "-qam", "weaken acceptance")
    git(clone, "fetch", "-q", "origin")
    env = {**os.environ, **GIT_ENV}
    r = subprocess.run(
        [sys.executable, "scripts/graph.py", "check", "--base", "origin/main"],
        cwd=clone,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1 and "protected field 'acceptance' changed" in r.stdout


def test_status_idempotent_does_not_push_empty_commit(clone: Path) -> None:
    r1 = status(clone, TASK, "in_review", "--pr", "99")
    assert r1.returncode == 0
    git(clone, "fetch", "-q", "origin", "main")
    main1 = git(clone, "rev-parse", "origin/main")

    r2 = status(clone, TASK, "in_review", "--pr", "99")
    assert r2.returncode == 0
    assert "already in_review on main" in r2.stdout
    git(clone, "fetch", "-q", "origin", "main")
    main2 = git(clone, "rev-parse", "origin/main")
    assert main2 == main1
