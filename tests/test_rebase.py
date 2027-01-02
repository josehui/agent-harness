"""rebase.sh: conflicting PRs get a mechanical rebase, or one conflict-fixer agent per head."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from demo_repo import ROOT, policy_without_hosts, vendor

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


def commit(work: Path, path: str, text: str, msg: str) -> None:
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-qm", msg)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "checkout", "-q", "-b", "main")
    vendor(work)
    # These tests fake one local `paseo`; the live [[agents.host]] tables would send every launch through
    # host polling ("no host": red main). Host placement is covered in test_hosts.py.
    (work / "config" / "merge_policy.toml").write_text(policy_without_hosts())
    (work / "Makefile").write_text("check:\n\t@true\n")  # quick gate stub; real CI runs on the pushed head
    (work / ".gitignore").write_text("__pycache__/\n.harness/\n")
    commit(work, "work/graph.json", '{"milestones": [], "tasks": []}\n', "init")
    commit(work, "a.txt", "line1\nline2\nline3\n", "a")
    git(work, "push", "-q", "origin", "main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "paseo").write_text(
        '#!/usr/bin/env bash\necho "PASEO $*" >> "$FAKE_LOG"\n'
        '[[ "$1" == ls && -n "$FAKE_LS" ]] && { echo "$FAKE_LS"; exit 0; }\necho "agent-1 running"\n'
    )
    (bin_dir / "gh").write_text(
        "#!/usr/bin/env bash\n"
        'echo "GH $*" >> "$FAKE_LOG"\n'
        '[[ "$1 $2" == "run list" ]] && { echo "${FAKE_CI:-success}"; exit 0; }\n'
        '[[ "$*" == "pr list"*number,files* ]] && { echo "${FAKE_PR_FILES:-}"; exit 0; }\n'
        'if [[ "$1 $2" == "pr view" ]]; then\n'
        '  head=$(git -C "$WORK" rev-parse "origin/$BRANCH")\n'
        '  printf \'{"headRefName":"%s","headRefOid":"%s","mergeable":"CONFLICTING",'
        '"isCrossRepository":false,"comments":%s}\' "$BRANCH" "$head" "${COMMENTS:-[]}"\n'
        "fi\n"
    )
    for b in ("paseo", "gh"):
        (bin_dir / b).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PASEO_")}
    env.update(GIT_ENV)
    env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        FAKE_LOG=str(tmp_path / "calls.log"),
        HOME=str(tmp_path / "home"),
        WORK=str(work),
        HARNESS_PASEO_PROJECT_ROOT=str(work),
    )
    return work, env


def branch_off(work: Path, name: str, path: str, text: str) -> None:
    git(work, "checkout", "-q", "-b", name, "origin/main")
    commit(work, path, text, f"pr {name}")
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def run(work: Path, env: dict[str, str], branch: str) -> tuple[str, str]:
    r = subprocess.run(
        ["bash", "harness/agents/rebase.sh", "7"],
        cwd=work,
        env={**env, "BRANCH": branch},
        capture_output=True,
        text=True,
    )
    log = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    Path(env["FAKE_LOG"]).write_text("")
    return r.stdout + r.stderr, log


@pytest.mark.invariant
def test_graph_only_conflict_is_rebased_and_pushed(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    git(work, "checkout", "-q", "-b", "t/X-01-a", "origin/main")
    commit(work, "b.txt", "feature\n", "feature")
    commit(work, "work/graph.json", '{"milestones": [], "tasks": ["branch"]}\n', "branch graph")
    git(work, "push", "-q", "origin", "t/X-01-a")
    git(work, "checkout", "-q", "main")
    commit(work, "work/graph.json", '{"milestones": [], "tasks": ["main"]}\n', "main graph")
    git(work, "push", "-q", "origin", "main")
    out, log = run(work, env, "t/X-01-a")
    assert "rebased onto main and pushed" in out, out
    git(work, "fetch", "-q", "origin")
    assert git(work, "merge-base", "--is-ancestor", "origin/main", "origin/t/X-01-a") == ""
    assert '"main"' in git(work, "show", "origin/t/X-01-a:work/graph.json")  # main's graph wins
    assert git(work, "show", "origin/t/X-01-a:b.txt") == "feature\n"
    assert "PASEO run" not in log and "PASEO send" not in log


@pytest.mark.parametrize("graph_conflict", [False, True])
def test_clean_rebase_is_pushed_untested_once_per_main_head(
    repo: tuple[Path, dict[str, str]], graph_conflict: bool
) -> None:
    """The gate can take an hour and would hold up the whole loop: ci tests the rebase. No second push onto the same main."""
    work, env = repo
    (work / "scripts/init.sh").write_text('#!/usr/bin/env bash\necho RAN-INIT >> "$FAKE_LOG"\n')
    (work / "scripts/init.sh").chmod(0o755)
    commit(work, "Makefile", 'check:\n\t@echo RAN-GATE >> "$$FAKE_LOG"; exit 1\n', "a gate that fails")
    git(work, "push", "-q", "origin", "main")
    if graph_conflict:
        _clean_graph_conflict(work)
    else:
        branch_off(work, "t/X-01-a", "b.txt", "feature\n")
        commit(work, "c.txt", "main\n", "main moves")
        git(work, "push", "-q", "origin", "main")
    old = git(work, "rev-parse", "origin/t/X-01-a").strip()

    out, log = run(work, env, "t/X-01-a")
    assert "rebased onto main and pushed" in out, out
    assert "PASEO run" not in log and "pr comment" not in log and "RAN-" not in log, log
    git(work, "fetch", "-q", "origin")
    git(work, "merge-base", "--is-ancestor", "origin/main", "origin/t/X-01-a")

    # the old head is back (an agent pushed over the rebase) and main is the same: wait
    git(work, "push", "-q", "-f", "origin", f"{old}:refs/heads/t/X-01-a")
    out, log = run(work, env, "t/X-01-a")
    assert "already pushed onto main" in out and "PASEO run" not in log, out
    git(work, "fetch", "-q", "origin")
    assert git(work, "rev-parse", "origin/t/X-01-a").strip() == old

    commit(work, "d.txt", "main\n", "main moves again")
    git(work, "push", "-q", "origin", "main")
    out, _ = run(work, env, "t/X-01-a")
    assert "rebased onto main and pushed" in out, out


@pytest.mark.invariant
def test_graph_conflict_keeps_tasks_the_branch_adds(repo: tuple[Path, dict[str, str]]) -> None:
    """A plan PR's new tasks survive the rebase; main's statuses and its own new tasks win."""
    work, env = repo

    def graph(milestones: list[str], tasks: list[dict[str, str]]) -> str:
        return json.dumps({"milestones": milestones, "tasks": tasks}, indent=2) + "\n"

    a = {"id": "A-01", "status": "todo"}
    commit(work, "work/graph.json", graph(["A"], [a]), "base graph")
    git(work, "push", "-q", "origin", "main")
    plan = [a, {"id": "P-01", "status": "todo"}, {"id": "P-02", "status": "todo"}]
    branch_off(work, "plan/P", "work/graph.json", graph(["A", "P"], plan))
    main = [{"id": "A-01", "status": "done"}, {"id": "A-02", "status": "claimed"}]
    commit(work, "work/graph.json", graph(["A", "Z"], main), "main graph")
    git(work, "push", "-q", "origin", "main")
    out, log = run(work, env, "plan/P")
    assert "rebased onto main and pushed" in out, out
    git(work, "fetch", "-q", "origin")
    g = json.loads(git(work, "show", "origin/plan/P:work/graph.json"))
    assert g["tasks"] == [*main, *plan[1:]]
    assert g["milestones"] == ["A", "P", "Z"]
    assert "PASEO run" not in log and "PASEO send" not in log


@pytest.mark.invariant
def test_archive_branch_keeps_removals(repo: tuple[Path, dict[str, str]]) -> None:
    """an archive PR rebased over a main status flip keeps its removals and main's flip."""
    work, env = repo
    full = {"title": "t", "tier": "T2", "deps": [], "acceptance": ["a"], "verify": ["true"], "touches": []}
    a = {"status": "done", "id": "A-01", "milestone": "A", **full}
    b = {"status": "todo", "id": "B-01", "milestone": "B", **full, "deps": ["A-01"]}

    def graph(tasks: list[dict]) -> str:
        return json.dumps({"milestones": ["A", "B"], "tasks": tasks}, indent=2) + "\n"

    commit(work, "work/graph.json", graph([a, b]), "base graph")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "-b", "t/X-14-a", "origin/main")
    commit(
        work,
        "work/archive/graph-A.json",
        json.dumps({"milestone": "A", "tasks": [a]}, indent=2) + "\n",
        "arch",
    )
    commit(work, "work/graph.json", graph([b]), "archive A")
    git(work, "push", "-q", "origin", "t/X-14-a")
    git(work, "checkout", "-q", "main")
    commit(work, "work/graph.json", graph([a, {**b, "status": "claimed"}]), "main flips B-01")
    git(work, "push", "-q", "origin", "main")
    out, _ = run(work, env, "t/X-14-a")
    assert "rebased onto main and pushed" in out, out
    git(work, "fetch", "-q", "origin")
    git(work, "checkout", "-q", "-B", "res", "origin/t/X-14-a")
    g = json.loads((work / "work/graph.json").read_text())
    assert [(t["id"], t["status"]) for t in g["tasks"]] == [("B-01", "claimed")]  # removal kept, flip kept
    r = subprocess.run(["python3", "scripts/graph.py", "check"], cwd=work, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.invariant
def test_automerge_auto_lane_does_not_merge_past_changes() -> None:
    src = (ROOT / "harness/agents/automerge.sh").read_text()
    auto = src[src.index("      auto)") : src.index("      agent)")]
    assert (
        auto.index('"$verdict" == CHANGES*') < auto.index('"$open_changes" == "true"') < auto.index('decision="merge"')
    )


@pytest.mark.invariant
def test_real_conflict_starts_one_fixer_per_head(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    branch_off(work, "t/X-02-b", "a.txt", "line1\nBRANCH\nline3\n")
    commit(work, "a.txt", "line1\nMAIN\nline3\n", "main edits same line")
    git(work, "push", "-q", "origin", "main")
    before = git(work, "rev-parse", "origin/t/X-02-b")
    out, log = run(work, env, "t/X-02-b")
    assert "conflict fixer started" in out, out
    assert "--worktree-mode checkout-pr --pr-number 7" in log and "conflict-fixer" in log
    git(work, "fetch", "-q", "origin")
    assert git(work, "rev-parse", "origin/t/X-02-b") == before  # nothing pushed
    head = before.strip()
    env["HARNESS_PR_AUTHOR"] = "owner"
    env["COMMENTS"] = json.dumps(
        [{"author": {"login": "owner"}, "body": f"started <!-- demo:conflict-fixer {head} -->"}]
    )
    out, log = run(work, env, "t/X-02-b")
    assert "already started" in out and "PASEO" not in log


@pytest.mark.parametrize("name", ["demo: X-02 builder", "demo: pr7 fixer PR #7 conflict"])
def test_conflict_running_agent_is_told_once_and_left_alone(repo: tuple[Path, dict[str, str]], name: str) -> None:
    """Also when git could rebase it: a push under a working agent makes its own push fail."""
    work, env = repo
    branch_off(work, "t/X-02-b", "b.txt", "b\n")
    commit(work, "a.txt", "main moves\n", "main")
    git(work, "push", "-q", "origin", "main")
    head = git(work, "rev-parse", "origin/t/X-02-b").strip()
    idle = {"id": "a0", "status": "idle", "name": "demo: X-02 fixer PR #7"}
    env["FAKE_LS"] = json.dumps([idle, {"id": "a1", "status": "running", "name": name}])
    out, log = run(work, env, "t/X-02-b")
    assert "PASEO send a1 --no-wait --behavior queue" in log and "git merge origin/main" in log, out
    assert "PASEO run" not in log and f"demo:conflict-told {head}" in log
    git(work, "fetch", "-q", "origin")
    assert git(work, "rev-parse", "origin/t/X-02-b").strip() == head
    env["HARNESS_PR_AUTHOR"] = "owner"
    env["COMMENTS"] = json.dumps([{"author": {"login": "owner"}, "body": f"told <!-- demo:conflict-told {head} -->"}])
    out, log = run(work, env, "t/X-02-b")
    assert "leaving it" in out and "PASEO send" not in log and "PASEO run" not in log, out


def test_conflict_goes_to_the_idle_agent_else_a_fixer(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    branch_off(work, "t/X-02-b", "a.txt", "line1\nBRANCH\nline3\n")
    commit(work, "a.txt", "line1\nMAIN\nline3\n", "main edits same line")
    git(work, "push", "-q", "origin", "main")
    head = git(work, "rev-parse", "origin/t/X-02-b").strip()
    env["FAKE_LS"] = json.dumps([{"id": "a1", "status": "idle", "name": "demo: X-02 builder"}])
    out, log = run(work, env, "t/X-02-b")
    assert "PASEO send a1" in log and "Resolve every conflict by intent" in log and "PASEO run" not in log, out
    assert f"demo:conflict-fixer {head}" in log  # once per head, like a new fixer
    gone = [
        {"id": "a1", "status": "closed", "name": "demo: X-02 builder"},
        {"id": "a2", "status": "running", "name": "demo: X-02 reviewer PR #7"},
        {"id": "a3", "status": "running", "name": "demo: pr71 fixer PR #71"},
    ]
    env["FAKE_LS"] = json.dumps(gone)
    out, log = run(work, env, "t/X-02-b")
    assert "PASEO run" in log and "You are conflict-pr7 (role: fixer). PR #7" in log and "PASEO send" not in log, out


def _graph(work: Path, tasks: list[dict]) -> None:
    base = {
        "milestone": "X",
        "title": "t",
        "tier": "T2",
        "acceptance": ["a"],
        "verify": ["true"],
        "touches": ["x/"],
    }
    g = {"milestones": ["X"], "tasks": [{**base, "claimed_by": None, "pr": None, **t} for t in tasks]}
    commit(work, "work/graph.json", json.dumps(g, indent=2) + "\n", "graph")
    git(work, "push", "-q", "origin", "main")


def _dispatch(work: Path, env: dict[str, str], *args: str) -> tuple[int, str, str]:
    r = subprocess.run(["bash", "harness/agents/dispatch.sh", *args], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    Path(env["FAKE_LOG"]).write_text("")
    return r.returncode, r.stdout + r.stderr, log


def test_dispatch_task_force_starts_despite_overlap_and_pause(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(
        work,
        [
            {"id": "X-01", "deps": [], "status": "done"},
            {"id": "X-02", "deps": ["X-01"], "status": "in_review"},  # same touches → overlap guard
            {"id": "X-03", "deps": ["X-01"], "status": "todo"},
        ],
    )
    Path(env["HOME"], ".demo", "state").mkdir(parents=True, exist_ok=True)
    Path(env["HOME"], ".demo", "state", "pause-dispatch").touch()
    code, out, log = _dispatch(work, env)
    assert "paused" in out and "PASEO run" not in log  # normal dispatch respects the pause
    code, out, log = _dispatch(work, env, "--task", "X-03")
    assert code == 0 and "builder started: X-03" in out, out
    assert "--new-branch t/X-03-" in log and "task=X-03" in log


# One task in review planned to touch small files that every feature adds a line to. Nine others are ready.
REGISTRIES = ["src/api/app.py", "src/core/registry.py", "src/services/backup.py", "docs/GUIDE.md", "tests/test_api.py"]
HELD_BY_ONE = [
    {"id": "X-01", "tier": "T0", "deps": [], "status": "in_review", "pr": 41, "touches": ["src/store.py", *REGISTRIES]},
    {"id": "X-02", "deps": [], "status": "claimed", "touches": ["src/feed/"]},
    *(
        {"id": f"X-1{i}", "deps": [], "status": "todo", "touches": [f"src/f{i}.py", REGISTRIES[i % 5]]}
        for i in range(8)
    ),
    {"id": "X-18", "deps": [], "status": "todo", "touches": ["src/feed/a.py"]},
]


def _pr_files(*paths: str) -> str:
    return json.dumps([{"number": 41, "files": [{"path": p} for p in paths]}])


def _loop_config(work: Path, text: str) -> None:
    p = work / ".harness.toml"
    commit(work, ".harness.toml", p.read_text().replace("[loop]\n", f"[loop]\n{text}\n"), "config")
    git(work, "push", "-q", "origin", "main")


def _started(log: str) -> list[str]:
    return re.findall(r"PASEO run .*--label task=(\S+)", log)


def test_dispatch_says_what_overlap_holds(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, HELD_BY_ONE)
    _, out, log = _dispatch(work, env)  # no PR listing (gh down): all that X-01 planned counts
    assert "9 tasks held by overlap: 8 by X-01, 1 by X-02" in out and "no ready tasks" not in out, out
    assert _started(log) == []
    _graph(work, HELD_BY_ONE[:2])
    assert "no ready tasks for T1,T2,T3" in _dispatch(work, env)[1]


def test_dispatch_task_in_review_holds_only_what_its_pr_changes(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, HELD_BY_ONE)
    env["FAKE_PR_FILES"] = _pr_files("src/store.py", "src/api/app.py")
    _, out, log = _dispatch(work, env)
    # app.py: X-10, X-15. The others share a registry with each other, so one per registry starts.
    assert _started(log) == ["X-11", "X-12", "X-13", "X-14"], out
    assert "2 by X-01" in out, out


def test_dispatch_shared_files_hold_nothing(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, HELD_BY_ONE)
    _loop_config(work, f"shared_files = {json.dumps([*REGISTRIES[:3], 'docs/**', REGISTRIES[4]])}")
    _, out, log = _dispatch(work, env)
    assert _started(log) == ["X-10", "X-11", "X-12", "X-13", "X-14"], out  # every slot there is
    assert "1 task held by overlap: 1 by X-02" in out, out


def test_dispatch_starts_the_least_overlapping_task_after_the_wait(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    two = {"id": "X-09", "deps": [], "status": "todo", "touches": REGISTRIES[:2]}  # first in line, overlaps more
    _graph(work, [*HELD_BY_ONE[:2], two, *HELD_BY_ONE[2:5]])
    state = Path(env["HOME"], ".demo", "state", "overlap-held.json")

    def age(minutes: int) -> None:
        state.write_text(json.dumps({k: v - minutes * 60 for k, v in json.loads(state.read_text()).items()}))

    assert _started(_dispatch(work, env)[2]) == []  # the wait starts
    age(29)
    assert _started(_dispatch(work, env)[2]) == []
    age(2)
    before = state.read_text()
    _, out, log = _dispatch(work, env, "--dry-run")
    assert out.count("agent run") == 1 and _started(log) == [] and state.read_text() == before, out
    _, out, log = _dispatch(work, env)
    assert _started(log) == ["X-10"], out  # one a pass
    assert re.search(r"builder started: X-10 .* held 31 min, overlaps X-01 \(src/api/app.py\)", out), out
    # X-10 has not claimed yet: it is not started twice, and does not keep the next one from starting
    _, out, log = _dispatch(work, env)
    assert _started(log) == ["X-11"] and "duplicate start prevented: X-10" in out, out
    _loop_config(work, "overlap_wait_minutes = 0")
    assert _started(_dispatch(work, env)[2]) == []  # 0 = never


def test_dispatch_late_start_needs_a_slot_no_other_task_takes(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    free = {"id": "X-20", "deps": [], "status": "todo", "touches": ["src/free.py"]}
    _graph(work, [*HELD_BY_ONE[:3], free])
    state = Path(env["HOME"], ".demo", "state", "overlap-held.json")
    state.parent.mkdir(parents=True)
    state.write_text('{"X-10": 0}')
    assert _started(_dispatch(work, env, "--max", "1")[2]) == ["X-20"]
    state.write_text('{"X-10": ')  # cut off while writing
    _, out, log = _dispatch(work, env, "--max", "2")
    assert "1 task held by overlap" in out and "X-10" not in _started(log), out


@pytest.mark.parametrize(
    "tasks, tid, why",
    [
        (
            [
                {"id": "X-01", "deps": [], "status": "todo"},
                {"id": "X-03", "deps": ["X-01"], "status": "todo"},
            ],
            "X-03",
            "deps not done: X-01",
        ),
        ([{"id": "X-03", "deps": [], "status": "claimed"}], "X-03", "is claimed, not todo"),
        ([{"id": "X-03", "deps": [], "status": "todo"}], "X-99", "unknown task X-99"),
    ],
)
def test_dispatch_task_refuses(repo: tuple[Path, dict[str, str]], tasks: list[dict], tid: str, why: str) -> None:
    work, env = repo
    _graph(work, tasks)
    code, out, log = _dispatch(work, env, "--task", tid)
    assert code == 2 and why in out, out
    assert "PASEO run" not in log


def test_dispatch_task_refusal_on_stderr_and_red_main(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-03", "deps": [], "status": "claimed"}])
    r = subprocess.run(
        ["bash", "harness/agents/dispatch.sh", "--task", "X-03"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    assert "is claimed, not todo" in r.stderr  # dashboard surfaces CalledProcessError.stderr
    _graph(work, [{"id": "X-03", "deps": [], "status": "todo"}])
    _rerun_done(env)
    code, out, log = _dispatch(work, {**env, "FAKE_CI": "7 failure 2"}, "--task", "X-03")
    assert code == 2 and "main is red, not starting X-03" in out, out
    assert "task=X-03" not in log  # only the fixer may start, never the builder


@pytest.mark.invariant
def test_dispatch_task_refuses_duplicate_live_builder(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-03", "deps": [], "status": "todo"}])
    code, out, log = _dispatch(
        work, {**env, "FAKE_LS": '[{"name": "demo: X-03 builder", "status": "running"}]'}, "--task", "X-03"
    )
    assert code == 2 and "already has a live builder" in out, out
    assert "PASEO run" not in log
    code, out, _ = _dispatch(
        work, {**env, "FAKE_LS": '[{"name": "demo: X-03 builder", "status": "closed"}]'}, "--task", "X-03"
    )
    assert code == 0 and "builder started: X-03" in out, out


def _orphans(work: Path, env: dict[str, str], agents: list[dict] | None = None, *args: str) -> tuple[str, str]:
    e = {**env, "HARNESS_ORPHAN_GRACE_MIN": "0"}
    (Path(env["PATH"].split(":")[0]) / "paseo").write_text(
        "#!/usr/bin/env bash\n"
        'echo "PASEO $*" >> "$FAKE_LOG"\n'
        f"if [[ \"$1\" == ls ]]; then echo '{json.dumps(agents or [])}'; else echo 'agent-1 running'; fi\n"
    )
    (Path(env["PATH"].split(":")[0]) / "gh").write_text(
        '#!/usr/bin/env bash\necho "GH $*" >> "$FAKE_LOG"\n[[ "$*" == *"pr list"* ]] && echo "${OPEN_HEADS:-}"; true\n'
    )
    r = subprocess.run(["bash", "harness/agents/orphans.sh", *args], cwd=work, env=e, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    Path(env["FAKE_LOG"]).write_text("")
    return r.stdout + r.stderr, log


def _cifix(work: Path, env: dict[str, str], comments: list[str], agents: list[dict]) -> tuple[str, str]:
    b = Path(env["PATH"].split(":")[0])
    (b / "paseo").write_text(
        "#!/usr/bin/env bash\n"
        'echo "PASEO $*" >> "$FAKE_LOG"\n'
        f"[[ \"$1\" == ls ]] && echo '{json.dumps(agents)}' || echo 'a running'\n"
    )
    view = {
        "headRefName": "t/X-08-x",
        "headRefOid": "abc1234def",
        "author": {"login": env.get("HARNESS_PR_AUTHOR", "owner")},
        "comments": [{"body": c, "author": {"login": env.get("HARNESS_PR_AUTHOR", "owner")}} for c in comments],
        "statusCheckRollup": [{"name": "ci", "conclusion": "FAILURE", "detailsUrl": "https://ci/run/1"}],
    }
    (b / "gh").write_text(
        "#!/usr/bin/env bash\n"
        'echo "GH $*" >> "$FAKE_LOG"\n'
        f'[[ "$1 $2" == "pr view" ]] && echo \'{json.dumps(view)}\'; true\n'
    )
    r = subprocess.run(["bash", "harness/agents/ci_fix.sh", "9"], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    Path(env["FAKE_LOG"]).write_text("")
    return r.stdout + r.stderr, log


def test_orphan_with_unpushed_commits_is_pushed_and_resumed(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    work, env = repo
    _graph(work, [{"id": "X-04", "deps": [], "status": "claimed"}])
    wt = tmp_path / "wt-x04"
    git(work, "worktree", "add", "-q", "-b", "t/X-04-thing", str(wt), "origin/main")
    commit(wt, "feature.txt", "done\n", "feat: X-04 work")  # committed, never pushed
    out, log = _orphans(work, env, [{"id": "a1", "status": "closed", "name": "demo: X-04 builder"}])
    assert "pushed 1 local commit" in out and "resume builder started" in out, out
    assert git(work, "ls-remote", "--heads", "origin", "t/X-04-thing").strip()
    assert "--worktree-mode checkout-branch --branch t/X-04-thing" in log
    live = [{"id": "a2", "status": "running", "name": "demo: X-04 builder"}]
    out, log = _orphans(work, env, live)
    assert "X-04" not in out and "PASEO run" not in log  # resume builder alive: left alone
    dead = [{"id": "a2", "status": "closed", "name": "demo: X-04 builder"}]
    out, log = _orphans(work, env, dead)
    assert "try 2" in out and "PASEO run" in log, out  # died without committing: one retry
    out, log = _orphans(work, env, dead)
    assert "needs-human" in out and "PASEO run" not in log, out
    git(work, "fetch", "-q", "origin")
    assert json.loads(git(work, "show", "origin/main:work/graph.json"))["tasks"][0]["status"] == "needs-human"


@pytest.mark.invariant
def test_orphan_resume_survives_clock_stepped_back(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    """The runner clock stepped back, so `now` < the tip's commit time (age < 0)."""
    work, env = repo
    _graph(work, [{"id": "X-04", "deps": [], "status": "claimed"}])
    wt = tmp_path / "wt-x04"
    git(work, "worktree", "add", "-q", "-b", "t/X-04-thing", str(wt), "origin/main")
    commit(wt, "feature.txt", "done\n", "feat: X-04 work")
    shim = Path(env["PATH"].split(":")[0]) / "date"
    real = shutil.which("date")
    shim.write_text(  # `date +%s` runs 5 s behind every commit/mtime the test makes
        f'#!/usr/bin/env bash\n[[ "$*" == "+%s" ]] && {{ echo $(( $({real} +%s) - 5 )); exit; }}\nexec {real} "$@"\n'
    )
    shim.chmod(0o755)
    dead = [{"id": "a1", "status": "closed", "name": "demo: X-04 builder"}]
    out, _ = _orphans(work, env, dead)
    assert "pushed 1 local commit" in out and "try 1" in out, out
    out, log = _orphans(work, env, dead)  # marker mtime is in the future too
    assert "try 2" in out and "PASEO run" in log, out


def _x04_worktree(work: Path, tmp_path: Path) -> Path:
    _graph(work, [{"id": "X-04", "deps": [], "status": "claimed"}])
    wt = tmp_path / "wt-x04"
    git(work, "worktree", "add", "-q", "-b", "t/X-04-thing", str(wt), "origin/main")
    return wt


@pytest.mark.invariant
def test_orphan_push_rejected_keeps_claim(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    work, env = repo
    wt = _x04_worktree(work, tmp_path)
    commit(wt, "feature.txt", "done\n", "feat: X-04 work")
    hook = tmp_path / "origin.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
    hook.chmod(0o755)
    out, log = _orphans(work, env)
    assert "push failed" in out and "reset to todo" not in out, out
    assert not git(work, "ls-remote", "--heads", "origin", "t/X-04-thing").strip()
    git(work, "fetch", "-q", "origin")
    assert json.loads(git(work, "show", "origin/main:work/graph.json"))["tasks"][0]["status"] == "claimed"
    assert "PASEO run" not in log


def test_orphan_local_worktree_without_commits_is_not_reset(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    work, env = repo
    wt = _x04_worktree(work, tmp_path)
    (wt / "wip.txt").write_text("uncommitted\n")
    out, _ = _orphans(work, env)
    assert "needs-human" in out and "reset to todo" not in out, out
    assert (wt / "wip.txt").exists()


def test_orphan_dry_run_with_unpushed_commits(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    work, env = repo
    wt = _x04_worktree(work, tmp_path)
    commit(wt, "feature.txt", "done\n", "feat: X-04 work")
    out, log = _orphans(work, env, None, "--dry-run")
    assert "would push 1" in out and "would start a resume builder" in out, out
    assert "reset" not in out and "PASEO run" not in log
    assert not git(work, "ls-remote", "--heads", "origin", "t/X-04-thing").strip()


def test_orphan_without_branch_goes_back_to_todo(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-05", "deps": [], "status": "claimed"}])
    out, _ = _orphans(work, env)
    assert "reset to todo" in out, out
    git(work, "fetch", "-q", "origin")
    g = json.loads(git(work, "show", "origin/main:work/graph.json"))
    assert g["tasks"][0]["status"] == "todo"


def test_claim_with_live_agent_or_open_pr_is_left_alone(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(
        work,
        [{"id": "X-06", "deps": [], "status": "claimed"}, {"id": "X-07", "deps": [], "status": "claimed"}],
    )
    branch_off(work, "t/X-07-pr", "x7.txt", "pr\n")
    env["OPEN_HEADS"] = "t/X-07-pr"
    out, log = _orphans(work, env, [{"id": "a1", "status": "idle", "name": "demo: X-06 builder"}])
    assert "X-06" not in out and "X-07" not in out, out
    assert "PASEO run" not in log


def test_ci_fixer_starts_once_per_head_and_skips_live_agents(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    env["HARNESS_PR_AUTHOR"] = "owner"
    out, log = _cifix(work, env, [], [{"status": "closed", "name": "demo: X-08 builder"}])
    assert "CI fixer started (1/5)" in out, out
    assert "--worktree-mode checkout-pr --pr-number 9" in log and "demo:ci-fixer abc1234def" in log
    out, log = _cifix(work, env, ["started <!-- demo:ci-fixer abc1234def -->"], [])
    assert "already started" in out and "PASEO run" not in log  # same head: no second fixer
    out, log = _cifix(work, env, [], [{"status": "idle", "name": "demo: X-08 builder"}])
    assert "live builder/fixer" in out and "PASEO run" not in log  # its builder can still fix it
    out, log = _cifix(work, env, [], [{"status": "running", "name": "demo: X-08 reviewer PR #9"}])
    assert "CI fixer started" in out  # a reviewer doesn't count as someone fixing it


@pytest.mark.invariant
def test_ci_fixer_gives_up_to_needs_human(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    env["HARNESS_PR_AUTHOR"] = "owner"
    _graph(work, [{"id": "X-08", "deps": [], "status": "in_review"}])
    old = [f"x <!-- demo:ci-fixer h{i} -->" for i in range(5)]
    out, log = _cifix(work, env, old, [])
    assert "needs-human" in out and "PASEO run" not in log, out
    assert "--add-label needs-human" in log


def test_automerge_routes_only_ci_job_failures_to_ci_fix() -> None:
    src = (ROOT / "harness/agents/automerge.sh").read_text()
    gate = src[src.index('elif [[ "$ci" == "red" ]]') : src.index('<<<"$info"', src.index('elif [[ "$ci" == "red" ]]'))]
    assert 'select((.name // .context) == "ci")' in gate  # only the test job; a pr-guards (label) failure doesn't count


@pytest.mark.parametrize(
    "branch, tid",
    [
        ("t/M1-08-csv-rows", "M1-08"),
        ("t-m1-08-csv-export", "M1-08"),
        ("t/X-05", "X-05"),
        ("fix/orphan-claims", ""),
        ("t-not-a-task", ""),
    ],
)
def test_task_of_branch(branch: str, tid: str) -> None:
    """A task was never marked done because its branch name didn't map back to it."""
    script = f'source "{ROOT}/harness/agents/_common.sh" >/dev/null 2>&1; task_of_branch "{branch}"'
    env = {**os.environ, "HARNESS_PASEO_PROJECT_ROOT": str(ROOT)}
    out = subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True).stdout.strip()
    assert out == tid


def _rerun_done(env: dict[str, str], run_id: str = "7") -> None:
    """main's red run was already re-run once (attempt 1) and is still red."""
    state = Path(env["HOME"], ".demo", "state")
    state.mkdir(parents=True, exist_ok=True)
    (state / f"main-rerun-{run_id}").write_text("1")


def _fake_gh_runs(env: dict[str, str], conclusion: str, steps: int) -> None:
    jobs = {"jobs": [{"name": "ci", "conclusion": conclusion, "steps": [{"name": "s"}] * steps}]}
    _rerun_done(env)
    (Path(env["PATH"].split(":")[0]) / "gh").write_text(
        "#!/usr/bin/env bash\n"
        'echo "GH $*" >> "$FAKE_LOG"\n'
        f'if [[ "$1 $2" == "run list" ]]; then echo "7 {conclusion} 2"; exit 0; fi\n'
        'if [[ "$1" == api && "$2" == *actions/runs/7/jobs ]]; then\n'
        f"  echo '{json.dumps(jobs)}' | "
        "jq -c '[.jobs[] | select(.conclusion == \"failure\")] | length > 0 and all(.steps | length == 0)'\n"
        "  exit 0\nfi\n"
        'if [[ "$1 $2" == "pr list" ]]; then [[ "$*" == *files* ]] || echo 0; exit 0; fi\n'
        "true\n"
    )


@pytest.mark.invariant
@pytest.mark.parametrize(
    "conclusion, steps, state",
    [("success", 3, "green"), ("failure", 3, "red"), ("failure", 0, "infra"), ("cancelled", 0, "unknown")],
)
def test_main_ci_state(repo: tuple[Path, dict[str, str]], conclusion: str, steps: int, state: str) -> None:
    work, env = repo
    _fake_gh_runs(env, conclusion, steps)
    r = subprocess.run(
        ["bash", "-c", "source harness/agents/_common.sh; main_ci_state"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.stdout.strip() == state, r.stderr


def _fake_gh_run_seq(
    env: dict[str, str], runs: list[tuple[str, str, str]], rerun_done: str | None = None, infra: bool = False
) -> None:
    """Completed main runs newest first: (id, conclusion, ci job conclusion). `rerun_done`: run whose one
    re-run is spent (default the oldest). `infra`: the failed jobs failed before any step ran."""
    _rerun_done(env, rerun_done or runs[-1][0])
    listing = "\n".join(f"{i} {c} 2" for i, c, _ in runs)
    jobs = "".join(f"  *runs/{i}/jobs) echo {j} ;;\n" for i, _, j in runs)
    (Path(env["PATH"].split(":")[0]) / "gh").write_text(
        "#!/usr/bin/env bash\n"
        'echo "GH $*" >> "$FAKE_LOG"\n'
        'if [[ "$1 $2" == "run list" ]]; then\n'
        f'  [[ "$*" == *--status* ]] && printf "%s\\n" "{listing}"; exit 0\nfi\n'
        'if [[ "$1" == api ]]; then\n'
        f'  if [[ "$*" == *all*steps* ]]; then echo {str(infra).lower()}; exit 0; fi  # infra probe\n'
        f'  case "$2" in\n{jobs}  esac\n  exit 0\nfi\n'
        'if [[ "$1 $2" == "pr list" ]]; then [[ "$*" == *files* ]] || echo 0; exit 0; fi\n'
        "true\n"
    )


@pytest.mark.invariant
@pytest.mark.parametrize(
    "runs, state",
    [
        # aaaaaa1 failed, then aaaaaa2 (graph-only, ci job skipped) concluded success
        ([("aaaaaa2", "success", "skipped"), ("aaaaaa1", "failure", "failure")], "red"),
        ([("g2", "success", "skipped"), ("g1", "success", "skipped")], "unknown"),
        ([("g2", "success", "skipped"), ("ok", "success", "success")], "green"),
    ],
    ids=["graph-only-hides-red", "all-skipped", "graph-only-after-green"],
)
def test_main_ci_state_ignores_skipped_ci_job(
    repo: tuple[Path, dict[str, str]], runs: list[tuple[str, str, str]], state: str
) -> None:
    work, env = repo
    _fake_gh_run_seq(env, runs)
    r = subprocess.run(
        ["bash", "-c", "source harness/agents/_common.sh; main_ci_state"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.stdout.strip() == state, r.stderr


def _state(work: Path, env: dict[str, str]) -> tuple[str, str]:
    r = subprocess.run(
        ["bash", "-c", "source harness/agents/_common.sh; main_ci_state"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    log = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    Path(env["FAKE_LOG"]).write_text("")
    return r.stdout.strip(), log


@pytest.mark.invariant
def test_main_ci_state_cancelled_then_graph_only_is_never_green(
    repo: tuple[Path, dict[str, str]],
) -> None:
    """bbbbbb1's run cancelled by bbbbbb2 (graph-only: suite skipped, run success)."""
    work, env = repo
    runs = [
        ("bbbbbb2", "success", "skipped"),
        ("bbbbbb1", "cancelled", "cancelled"),
        ("old", "success", "success"),
    ]
    _fake_gh_run_seq(env, runs, rerun_done="old")
    state, log = _state(work, env)
    assert state == "rerun" and "GH run rerun bbbbbb1" in log and "--failed" not in log, log
    _rerun_done(env, "bbbbbb1")  # re-run spent (attempt 2 listed is newer than the mark) and cancelled again
    state, log = _state(work, env)
    assert state == "unknown" and "run rerun" not in log, log


@pytest.mark.invariant
def test_main_cancelled_while_newer_run_going_is_not_rerun(repo: tuple[Path, dict[str, str]]) -> None:
    """A queued run replaced by a newer push is cancelled by GitHub; the newer one still running covers it."""
    work, env = repo
    _fake_gh_run_seq(env, [("q1", "cancelled", "cancelled"), ("old", "success", "success")], rerun_done="old")
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    gh.write_text(
        gh.read_text().replace('[[ "$*" == *--status* ]] &&', '[[ "$*" != *--status* ]] && echo "q2 in_progress" ||')
    )
    state, log = _state(work, env)
    assert state == "unknown" and "run rerun" not in log, log


@pytest.mark.invariant
def test_main_ci_state_failed_scheduled_run_is_red(repo: tuple[Path, dict[str, str]]) -> None:
    """a nightly is a `schedule` run of check.workflow on main; once failed (re-run spent) main reads red.
    The fake drops the run for any `--event` filter: a push-only query would read unknown/green."""
    work, env = repo
    _fake_gh_run_seq(env, [("nightly", "failure", "failure"), ("push", "success", "success")], rerun_done="nightly")
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    gh.write_text(
        gh.read_text().replace('"run list" ]]; then\n', '"run list" ]]; then\n  [[ "$*" == *--event* ]] && exit 0\n', 1)
    )
    state, _ = _state(work, env)
    assert state == "red"


@pytest.mark.invariant
def test_main_checkout_failure_is_infra_after_one_rerun(repo: tuple[Path, dict[str, str]]) -> None:
    """`changes` failed at checkout: ci skipped, run failure → infra, not red."""
    work, env = repo
    runs = [("1001", "failure", "skipped"), ("old", "success", "success")]
    _fake_gh_run_seq(env, runs, rerun_done="old", infra=True)
    state, log = _state(work, env)
    assert state == "rerun" and "GH run rerun 1001 --failed" in log, log
    _rerun_done(env, "1001")
    assert _state(work, env)[0] == "infra"


def test_main_untested_check_logs_once_and_clears(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    commit(work, "src.py", "x\n", "feat: code")
    sha = git(work, "rev-parse", "HEAD").strip()
    commit(work, "work/graph.json", '{"milestones": [], "tasks": [1]}\n', "chore(graph): done")
    git(work, "push", "-q", "origin", "main")
    git(work, "fetch", "-q")
    mark = Path(env["HOME"], ".demo", "state", "main-untested")
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    gh.write_text('#!/usr/bin/env bash\necho "GH $*" >> "$FAKE_LOG"\necho "${FAKE_DONE:-0}"\n')
    script = ["bash", "-c", "source harness/agents/_common.sh; main_untested_check"]
    new = {**env, "HARNESS_MAIN_UNTESTED_MIN": "0"}
    out = [subprocess.run(script, cwd=work, env=new, capture_output=True, text=True).stdout for _ in range(2)]
    assert f"main untested: {sha[:7]}" in out[0] and out[1] == "", out  # logged once per commit
    assert mark.read_text().split()[0] == sha and f"--commit {sha}" in Path(env["FAKE_LOG"]).read_text()
    subprocess.run(script, cwd=work, env={**new, "FAKE_DONE": "1"}, check=True)  # a run completed
    assert not mark.exists()
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(f"{sha} 99\n")
    subprocess.run(script, cwd=work, env=env, check=True)  # younger than 30 min: not untested
    assert not mark.exists()


def test_red_dispatch_keeps_building(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-01", "deps": [], "status": "todo"}])
    _fake_gh_runs(env, "failure", 3)
    state = Path(env["HOME"], ".demo", "state")
    (state / "pause-dispatch").touch()
    code, out, log = _dispatch(work, env)
    assert "dispatch paused" in out and "PASEO run" not in log, out  # pause-dispatch: nothing at all
    (state / "pause-dispatch").unlink()
    code, out, log = _dispatch(work, env, "--dry-run")
    assert "PASEO run " not in log and "X-01 builder" in out, (
        out,
        log,
    )  # dry run: lists the builder, starts nothing
    code, out, log = _dispatch(work, env)
    assert log.count("PASEO run") == 2 and "main fixer" in log and "task=X-01" in log, out
    assert "Main is red at" in log and "builder started: X-01" in out and "(main red)" in out, out
    from harness import dash

    assert dash.collect(remote=False, graph_path=work / "work/graph.json")["policy"]["red_main_mode"] == (
        "keep building"
    )


def test_red_dispatch_pause_on_red_is_fixer_only(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-01", "deps": [], "status": "todo"}])
    _fake_gh_runs(env, "failure", 3)
    (Path(env["HOME"], ".demo", "state") / "pause-on-red").touch()
    code, out, log = _dispatch(work, env)
    assert log.count("PASEO run") == 1 and "main fixer" in log and "task=X-01" not in log, out
    assert "pause-on-red" in out


def test_red_dispatch_fixer_no_host_builders_go_on(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-01", "deps": [], "status": "todo"}])
    _fake_gh_runs(env, "failure", 3)
    b = Path(env["PATH"].split(":")[0])
    (b / "paseo").write_text(  # every launch fails: fixer can't start, builder still tried
        '#!/usr/bin/env bash\necho "PASEO $*" >> "$FAKE_LOG"\n[[ "$1" == ls ]] && { echo "[]"; exit 0; }\nexit 1\n'
    )
    code, out, log = _dispatch(work, env)
    assert "main fixer: not started (launch failed)" in out and "task=X-01" in log, out


@pytest.mark.invariant
def test_main_fixer_infra_pause_and_once_per_commit(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-01", "deps": [], "status": "todo"}])
    _fake_gh_runs(env, "failure", 0)  # Actions never ran: start nothing
    code, out, log = _dispatch(work, env)
    assert "did not run" in out and "PASEO run" not in log, out
    _fake_gh_runs(env, "failure", 3)  # genuinely red
    state = Path(env["HOME"], ".demo", "state")
    state.mkdir(parents=True, exist_ok=True)
    (state / "pause-dispatch").touch()
    code, out, log = _dispatch(work, env)
    assert "dispatch paused" in out and "PASEO run" not in log, out  # pause now covers the main fixer
    (state / "pause-dispatch").unlink()
    code, out, log = _dispatch(work, env)
    assert "PASEO run" in log and "main fixer" in log, out
    code, out, log = _dispatch(work, env)
    assert "PASEO run" not in log, out  # same red commit: no second fixer even though the first went idle


@pytest.mark.invariant
def test_ci_fixer_ignores_other_authors(repo: tuple[Path, dict[str, str]]) -> None:
    """If the repo is ever public, a stranger's PR must not get an agent."""
    work, env = repo
    env["HARNESS_PR_AUTHOR"] = "owner"
    b = Path(env["PATH"].split(":")[0])
    view = {
        "headRefName": "t/X-08-x",
        "headRefOid": "abc",
        "comments": [],
        "author": {"login": "stranger"},
        "statusCheckRollup": [{"name": "ci", "conclusion": "FAILURE", "detailsUrl": "https://ci/run/1"}],
    }
    (b / "gh").write_text(f'#!/usr/bin/env bash\n[[ "$1 $2" == "pr view" ]] && echo \'{json.dumps(view)}\'; true\n')
    r = subprocess.run(["bash", "harness/agents/ci_fix.sh", "9"], cwd=work, env=env, capture_output=True, text=True)
    assert "not by the repo owner" in r.stdout + r.stderr


@pytest.mark.invariant
def test_fix_feedback_ignores_other_authors(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    env["HARNESS_PR_AUTHOR"] = "owner"
    view = {
        "headRefName": "t/X-08-x",
        "author": {"login": "stranger"},
        "comments": [{"id": "c1", "body": "CHANGES: x"}],
    }
    (Path(env["PATH"].split(":")[0]) / "gh").write_text(
        "#!/usr/bin/env bash\n"
        'echo "GH $*" >> "$FAKE_LOG"\n'
        f'[[ "$1 $2" == "pr view" ]] && echo \'{json.dumps(view)}\'; true\n'
    )
    r = subprocess.run(
        ["bash", "harness/agents/fix_feedback.sh", "9"], cwd=work, env=env, capture_output=True, text=True
    )
    log = Path(env["FAKE_LOG"]).read_text()
    assert "not by the repo owner" in r.stdout + r.stderr
    assert "PASEO" not in log and "pr comment" not in log


@pytest.mark.invariant
def test_dispatch_wip_limit_ignores_other_authors(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _graph(work, [{"id": "X-01", "deps": [], "status": "todo"}])
    prs = [{"number": n, "author": {"login": "stranger"}} for n in range(1, 7)]
    (Path(env["PATH"].split(":")[0]) / "gh").write_text(
        "#!/usr/bin/env bash\n"
        'echo "GH $*" >> "$FAKE_LOG"\n'
        '[[ "$1 $2" == "run list" ]] && { echo "1 success"; exit 0; }\n'
        'if [[ "$1 $2" == "pr list" ]]; then\n'
        '  while [[ $# -gt 0 && "$1" != -q ]]; do shift; done\n'
        f"  echo '{json.dumps(prs)}' | jq -r \"$2\"\n"
        "fi\ntrue\n"
    )
    code, out, log = _dispatch(work, {**env, "HARNESS_PR_AUTHOR": "owner", "HARNESS_MAX_OPEN_PRS": "5"})
    assert "WIP limit" not in out and "PASEO run" in log, out  # 6 stranger PRs don't stall dispatch


# --- check.cmd / check.pre_push_cmd / check.workflow come from config --------------------------------------


def _custom_check(work: Path, env: dict[str, str], cmd: str, pre_push: str = "just pre-push") -> None:
    cfg = work.parent / "custom.toml"
    cfg.write_text(
        f'[project]\nname = "demo"\n[check]\ncmd = \'{cmd}\'\nci_cmd = "just ci"\n'
        f"pre_push_cmd = '{pre_push}'\nworkflow = \"build.yml\"\n"
    )
    env["HARNESS_CONFIG"] = str(cfg)


def _clean_graph_conflict(work: Path) -> None:
    branch_off(work, "t/X-01-a", "work/graph.json", '{"milestones": [], "tasks": ["branch"]}\n')
    commit(work, "work/graph.json", '{"milestones": [], "tasks": ["main"]}\n', "main graph")
    git(work, "push", "-q", "origin", "main")


def test_conflict_fixer_is_told_the_configured_check(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _custom_check(work, env, "false", "just quick")
    branch_off(work, "t/X-02-b", "a.txt", "line1\nBRANCH\nline3\n")
    commit(work, "a.txt", "line1\nMAIN\nline3\n", "main edits same line")
    git(work, "push", "-q", "origin", "main")
    _, log = run(work, env, "t/X-02-b")
    assert "Then run `just quick` until green" in log and "make check" not in log, log


def test_main_ci_state_reads_the_configured_workflow(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    _custom_check(work, env, "true")
    _fake_gh_run_seq(env, [("1", "success", "success")])
    state, log = _state(work, env)
    lists = [ln for ln in log.splitlines() if ln.startswith("GH run list")]
    assert state == "green" and lists and all("--workflow build.yml " in ln for ln in lists), log
