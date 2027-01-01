"""contracts.sh: the T0/T1 contract round-trip runs without a human relaying messages."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from demo_repo import ROOT, vendor

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
FAKE_PASEO = """#!/usr/bin/env bash
echo "ARGS $*" >> "$FAKE_LOG"
case "$1" in
  ls) if [[ "$*" == *"role=builder"* ]]; then
        if [[ -n "${NO_BUILDER:-}" ]]; then echo '[]'; else
          echo '[{"id":"builder-1","status":"idle","name":"demo: X-01 builder"}]'; fi
      elif [[ "$*" == *"role=reviewer"* ]]; then echo "${FAKE_REVIEWERS:-[]}"
      else echo "${FAKE_ALL:-[]}"; fi ;;
  archive) echo "archived $2" >> "$FAKE_LOG" ;;
  workspace) if [[ "$2" == ls ]]; then echo "${FAKE_WS:-[]}"; else echo "wsarchived $3" >> "$FAKE_LOG"; fi ;;
  run) echo "Created workspace wks_abc - x"; echo "agent-9 running" ;;
  *) exit 0 ;;
esac
"""


def git(cwd: Path, *a: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "checkout", "-q", "-b", "main")
    vendor(work)
    (work / "work" / "contracts").mkdir(parents=True)
    graph = {
        "milestones": ["X"],
        "tasks": [
            {
                "id": "X-01",
                "milestone": "X",
                "title": "t2 task",
                "tier": "T1",
                "deps": [],
                "status": "claimed",
                "claimed_by": "b",
                "pr": None,
                "acceptance": ["a"],
                "verify": ["true"],
                "touches": ["src/"],
            },
            {
                "id": "X-02",
                "milestone": "X",
                "title": "t3 task",
                "tier": "T0",
                "deps": [],
                "status": "claimed",
                "claimed_by": "b",
                "pr": None,
                "acceptance": ["a"],
                "verify": ["true"],
                "touches": ["src2/"],
            },
        ],
    }
    (work / "work" / "graph.json").write_text(json.dumps(graph, indent=2) + "\n")
    (work / ".gitignore").write_text("__pycache__/\n.harness/\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "init")
    git(work, "push", "-q", "origin", "main")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "paseo").write_text(FAKE_PASEO)
    (bin_dir / "paseo").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PASEO_")}
    env.update(GIT_ENV)
    env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        FAKE_LOG=str(tmp_path / "calls.log"),
        HOME=str(tmp_path / "home"),
        HARNESS_PASEO_PROJECT_ROOT=str(work),
    )
    return work, env


def push_contract(work: Path, task: str, review: str) -> None:
    git(work, "checkout", "-q", "-B", f"t/{task}-x", "origin/main")
    body = f"# Contract {task}\n\nscope\n\n## Review\n{review}\n"
    (work / "work" / "contracts").mkdir(parents=True, exist_ok=True)
    (work / "work" / "contracts" / f"{task}.md").write_text(body)
    git(work, "add", "-A")
    git(work, "commit", "-qm", f"contract {task}")
    git(work, "push", "-q", "-f", "origin", f"t/{task}-x")
    git(work, "checkout", "-q", "main")


def run_loop(work: Path, env: dict[str, str]) -> tuple[str, str]:
    r = subprocess.run(["bash", "harness/agents/contracts.sh"], cwd=work, env=env, capture_output=True, text=True)
    calls = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    Path(env["FAKE_LOG"]).write_text("")
    return r.stdout + r.stderr, calls


def test_contract_without_verdict_starts_reviewer_on_task_branch(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    push_contract(work, "X-01", "")
    out, calls = run_loop(work, env)
    assert "contract reviewer started" in out, out
    assert "--worktree-mode checkout-branch --branch t/X-01-x" in calls
    prompt = work / ".harness/prompts/reviewer.md"  # no project override: the rendered generic prompt
    assert f"Follow {prompt} (contract review mode)" in calls and prompt.is_file()


@pytest.mark.invariant
def test_changes_verdict_is_relayed_to_builder_once(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    push_contract(work, "X-01", "CONTRACT CHANGES:\n- fix a")
    out, calls = run_loop(work, env)
    assert "relayed to builder builder-1" in out, out
    assert "ARGS send builder-1" in calls and "CONTRACT CHANGES" in calls
    out2, calls2 = run_loop(work, env)
    assert "already relayed" in out2 and "send" not in calls2


def test_t2_approval_releases_builder(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    push_contract(work, "X-01", "CONTRACT APPROVED")
    _, calls = run_loop(work, env)
    assert "ARGS send builder-1" in calls and "APPROVED" in calls


@pytest.mark.invariant
@pytest.mark.parametrize(
    "sign_off",
    ["DIRECTOR APPROVED", '**DIRECTOR APPROVED** (2026-01-02: "a, b, c")', "- DIRECTOR APPROVED: B"],
)
def test_t3_reviewer_approval_waits_for_director(repo: tuple[Path, dict[str, str]], sign_off: str) -> None:
    work, env = repo
    push_contract(work, "X-02", "CONTRACT APPROVED")
    out, calls = run_loop(work, env)
    assert "waiting for Director" in out and "send" not in calls
    push_contract(work, "X-02", f"CONTRACT APPROVED\n{sign_off}")
    _, calls = run_loop(work, env)
    assert "ARGS send builder-1" in calls


# the reviewer's own closing instruction once released T0 builders.
NOT_A_SIGN_OFF = """CONTRACT APPROVED (round 2)

Director: add DIRECTOR APPROVED under ## Review to release coding. Until you add
DIRECTOR APPROVED under ## Review nothing is built.
`DIRECTOR APPROVED` is still missing."""


@pytest.mark.invariant
def test_t0_phrase_in_a_sentence_is_not_the_directors_sign_off(repo: tuple[Path, dict[str, str]]) -> None:
    from harness.dash import contract_needs

    work, env = repo
    push_contract(work, "X-02", NOT_A_SIGN_OFF)
    out, calls = run_loop(work, env)
    assert "waiting for Director" in out and "send" not in calls, out
    assert_orphans_does_not_resume(work, env)
    tasks = [{"id": "X-02", "tier": "T0", "status": "claimed"}]
    assert len(contract_needs(tasks, lambda _: f"x\n## Review\n{NOT_A_SIGN_OFF}\n")) == 1


def assert_orphans_does_not_resume(work: Path, env: dict[str, str]) -> None:
    """orphans.sh (no live builder, no grace) must not resume X-02 either."""
    gh = Path(env["PATH"].split(":")[0], "gh")  # no open PRs
    gh.write_text("#!/bin/sh\n")
    gh.chmod(0o755)
    env = {**env, "NO_BUILDER": "1", "HARNESS_ORPHAN_GRACE_MIN": "0"}
    r = subprocess.run(["bash", "harness/agents/orphans.sh"], cwd=work, env=env, capture_output=True, text=True)
    assert "X-02 contract not released yet" in r.stdout, r.stdout + r.stderr
    assert "ARGS run" not in Path(env["FAKE_LOG"]).read_text()


# the closing sentence was read as the verdict, so the builder never got the changes.
CHANGES_NAMING_APPROVAL = """CONTRACT CHANGES: (rc-X-01, round 1)

1. **Error handling contradicts acceptance 2.**

Director: add DIRECTOR APPROVED under ## Review to release coding \
(after the builder resubmits and CONTRACT APPROVED is appended)."""


@pytest.mark.invariant
@pytest.mark.parametrize("sign_off", ["", "\n\nDIRECTOR APPROVED (2026-01-03)"])
def test_t0_changes_that_mention_the_approval_stay_changes(repo: tuple[Path, dict[str, str]], sign_off: str) -> None:
    from harness.dash import contract_needs

    work, env = repo
    review = CHANGES_NAMING_APPROVAL + sign_off
    push_contract(work, "X-02", review)
    out, calls = run_loop(work, env)
    assert "X-02 CONTRACT CHANGES relayed to builder builder-1" in out, out
    assert "is back: CONTRACT CHANGES" in calls and "is APPROVED" not in calls
    assert_orphans_does_not_resume(work, env)
    tasks = [{"id": "X-02", "tier": "T0", "status": "claimed"}]
    assert contract_needs(tasks, lambda _: f"x\n## Review\n{review}\n") == []
    # an earlier approval doesn't count either: the last verdict wins
    assert contract_needs(tasks, lambda _: f"x\n## Review\n**CONTRACT APPROVED**\n\n{review}\n") == []


@pytest.mark.invariant
def test_running_contract_reviewer_not_duplicated(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    push_contract(work, "X-01", "")
    env["FAKE_REVIEWERS"] = '[{"id":"r1","status":"running","name":"demo: X-01 reviewer contract"}]'
    out, calls = run_loop(work, env)
    assert "under review" in out and "ARGS run" not in calls


@pytest.mark.invariant
def test_dashboard_lists_t3_contract_waiting_for_director() -> None:
    from harness.dash import contract_needs

    tasks = [
        {"id": "X-02", "tier": "T0", "status": "claimed"},
        {"id": "X-01", "tier": "T1", "status": "claimed"},
    ]
    texts = {"X-02": "x\n## Review\nCONTRACT APPROVED\n", "X-01": "x\n## Review\nCONTRACT APPROVED\n"}
    needs = contract_needs(tasks, lambda i: texts[i])
    assert [n["task"] for n in needs] == ["X-02"]
    texts["X-02"] += "DIRECTOR APPROVED\n"
    assert contract_needs(tasks, lambda i: texts[i]) == []


def test_pause_dispatch_switch_stops_builders(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    state = Path(env["HOME"]) / ".demo" / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "pause-dispatch").touch()
    r = subprocess.run(
        ["bash", "harness/agents/dispatch.sh", "--dry-run"], cwd=work, env=env, capture_output=True, text=True
    )
    assert "dispatch paused" in r.stdout, r.stdout + r.stderr


def test_resubmitted_contract_gets_rereviewed(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    push_contract(work, "X-01", "CONTRACT CHANGES:\n- fix a")
    run_loop(work, env)  # relays CHANGES
    push_contract(work, "X-01", "CONTRACT CHANGES:\n- fix a")  # same review, but builder edits scope below
    git(work, "checkout", "-q", "t/X-01-x")
    p = work / "work" / "contracts" / "X-01.md"
    p.write_text(p.read_text().replace("scope", "scope (fixed a)"))
    git(work, "commit", "-qam", "address review")
    git(work, "push", "-q", "origin", "t/X-01-x")
    git(work, "checkout", "-q", "main")
    out, calls = run_loop(work, env)
    assert "contract reviewer started" in out and "resubmitted" in out, out
    assert "--branch t/X-01-x" in calls


def test_verdict_with_dead_builder_starts_resume_builder(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    env["NO_BUILDER"] = "1"
    push_contract(work, "X-01", "CONTRACT APPROVED")
    out, calls = run_loop(work, env)
    assert "started resume builder" in out, out
    assert "--worktree-mode checkout-branch --branch t/X-01-x" in calls and "role=builder" in calls


@pytest.mark.invariant
def test_merge_loop_fast_forwards_clean_human_checkout_only(tmp_path: Path) -> None:
    """merge_loop's ff step: human checkout on clean main moves; on a branch or dirty, untouched."""
    origin = tmp_path / "o.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "f").write_text("1")
    git(seed, "add", "f")
    git(seed, "commit", "-qm", "1")
    git(seed, "push", "-q", "origin", "HEAD:main")
    human = tmp_path / "human"
    git(tmp_path, "clone", "-q", str(origin), str(human))
    (seed / "f").write_text("2")
    git(seed, "commit", "-qam", "2")
    git(seed, "push", "-q", "origin", "HEAD:main")
    src = (ROOT / "harness/agents/merge_loop.sh").read_text()
    step = src[
        src.index("# Also fast-forward the human checkout") : src.index("\nfi\n", src.index("# Also fast-forward")) + 4
    ]
    script = f'log() {{ echo "$*"; }}\nREPO_ROOT=/nonexistent\nPASEO_PROJECT_ROOT={human}\n{step}'
    env = {**os.environ, **GIT_ENV}
    subprocess.run(["bash", "-c", script], env=env, check=True)
    assert (human / "f").read_text() == "2"
    (seed / "f").write_text("3")
    git(seed, "commit", "-qam", "3")
    git(seed, "push", "-q", "origin", "HEAD:main")
    (human / "f").write_text("local edit")
    subprocess.run(["bash", "-c", script], env=env, check=True)
    assert (human / "f").read_text() == "local edit"
    assert git(human, "log", "-1", "--format=%s").strip() == "2"


STARTED = 1_800_000_000


@pytest.mark.parametrize(
    ("changed", "pulled", "state", "restart_rc", "calls", "logged"),
    [
        ("harness/dash/index.html", 60, "active", 0, ["is-active", "show", "try-restart"], "dash: restarted (harness/"),
        ("harness/config.py", 60, "active", 0, ["is-active", "show", "try-restart"], "dash: restarted"),
        ("harness/config.py", -60, "active", 0, ["is-active", "show"], ""),  # started after the pull: has it already
        ("src/demo/x.py", 60, "active", 0, ["is-active", "show"], ""),
        ("harness/dash/index.html", 60, "inactive", 0, ["is-active"], ""),
        ("harness/dash/index.html", 60, "absent", 0, [], ""),
        ("harness/dash/x.py", 60, "active", 1, ["is-active", "show", "try-restart"], "ERROR dash: try-restart"),
        ("harness/dash/x.py", 60, "ageless", 0, ["is-active", "show"], "ERROR dash: cannot tell which code"),
    ],
)
def test_merge_loop_restarts_dash_that_runs_older_code(
    tmp_path: Path, changed: str, pulled: int, state: str, restart_rc: int, calls: list[str], logged: str
) -> None:
    """Whoever pulled it, and in whichever pass: dispatch.sh also pulls, in the middle of one."""
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))

    def commit_at(when: int, path: str) -> None:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("x")
        git(repo, "add", ".")
        env = {**os.environ, **GIT_ENV, "GIT_COMMITTER_DATE": f"{when} +0000"}  # also the time in the reflog
        subprocess.run(["git", "commit", "-qm", path], cwd=repo, env=env, check=True)

    commit_at(STARTED - 3600, "seed")
    commit_at(STARTED + pulled, changed)
    # PATH = only these tools: a real systemctl on the host must never be reached.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("git", "python3", "grep", "bash", "id"):
        (bin_dir / tool).symlink_to(shutil.which(tool))  # type: ignore[arg-type]
    if state != "absent":
        stub = bin_dir / "systemctl"
        since = f"@{STARTED}" if state == "active" else ""
        case = f"is-active) [[ {state} != inactive ]] ;; show) echo '{since}' ;; try-restart) echo boom; exit {restart_rc} ;;"
        stub.write_text(
            f'#!/usr/bin/env bash\n[[ -n "${{XDG_RUNTIME_DIR:-}}" ]] || exit 1\necho "$2 $*" >> "$CALLS"\ncase "$2" in {case} esac\n'
        )
        stub.chmod(0o755)
    src = (ROOT / "harness/agents/merge_loop.sh").read_text()
    fn = src[src.index("DASH_PATHS=") : src.index("git fetch -q origin main")]
    script = f'set -euo pipefail\nlog() {{ echo "$*"; }}\nREPO_ROOT={ROOT}\n{fn}\ndash_restart\necho pass-continues'
    calls_file = tmp_path / "calls"
    env = {**os.environ, **GIT_ENV, "PATH": str(bin_dir), "CALLS": str(calls_file)}
    env.pop("HARNESS_CONFIG", None)
    env.pop("XDG_RUNTIME_DIR", None)  # cron sets none, and the real systemctl --user fails without it
    r = subprocess.run([str(bin_dir / "bash"), "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.endswith("pass-continues\n"), r.stdout + r.stderr
    seen = calls_file.read_text().splitlines() if calls_file.exists() else []
    assert [c.split()[0] for c in seen] == calls
    assert all("demo-dash.service" in c for c in seen)
    assert logged in r.stdout if logged else r.stdout == "pass-continues\n"


def test_relayed_verdict_resumes_when_builder_later_dies(repo: tuple[Path, dict[str, str]]) -> None:
    work, env = repo
    push_contract(work, "X-01", "CONTRACT APPROVED")
    out, calls = run_loop(work, env)
    assert "ARGS send builder-1" in calls
    env["NO_BUILDER"] = "1"  # builder archived after the verdict was relayed
    out, calls = run_loop(work, env)
    assert "resuming" in out and "started resume builder" in out, out
    assert "--worktree-mode checkout-branch --branch t/X-01-x" in calls


@pytest.mark.invariant
def test_reap_archives_closed_and_finished_keeps_live_work(repo: tuple[Path, dict[str, str]]) -> None:
    """Closed sessions go; idle agents stay while their PR is open or task isn't done."""
    work, env = repo
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    gh.write_text("#!/usr/bin/env bash\necho 62\n")  # gh pr list: only #62 open
    gh.chmod(0o755)
    env["FAKE_ALL"] = json.dumps(
        [
            {"id": "a1", "status": "closed", "name": "demo: X-01 builder"},  # task open, but ended
            {"id": "a2", "status": "closed", "name": "demo: X-01 reviewer PR #62"},  # PR open, but ended
            {"id": "a3", "status": "idle", "name": "demo: X-01 reviewer PR #62"},  # PR open → keep
            {"id": "a4", "status": "idle", "name": "demo: X-02 builder"},  # task claimed → keep
            {"id": "a5", "status": "idle", "name": "demo: pr40 reviewer PR #40"},  # PR merged → archive
            {"id": "a6", "status": "running", "name": "demo: X-01 fixer PR #62"},
            {"id": "a7", "status": "closed", "name": "my own chat"},  # not a loop agent
            # the Director inbox (ask_director.sh): never archived, idle or closed
            {"id": "a8", "status": "closed", "name": "demo: Director inbox", "labels": {"role": "inbox"}},
            {"id": "a9", "status": "idle", "name": "demo: Director inbox", "labels": {"role": "inbox"}},
        ]
    )
    r = subprocess.run(["bash", "harness/agents/reap.sh"], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text().splitlines()
    archived = {ln.split()[1] for ln in log if ln.startswith("archived")}
    assert archived == {"a1", "a2", "a5"}, r.stdout + r.stderr


def test_reap_archives_unused_clean_workspaces_only(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    work, env = repo
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    # no merged PR for any --head: "local" and "abandoned" stay unpushed work
    gh.write_text(
        '#!/usr/bin/env bash\n[[ "$*" == *--head* ]] && exit 0\n[[ "$*" == *merged* ]] && cat "$LANDED" || echo 62\n'
    )
    gh.chmod(0o755)
    used, done, dirty = (tmp_path / n for n in ("used", "done", "dirty"))
    for d in (done, dirty):
        git(work, "worktree", "add", "-q", "-b", f"b-{d.name}", str(d), "origin/main")
    (dirty / "wip.txt").write_text("x")
    merged, local, abandoned = (
        tmp_path / "merged",
        tmp_path / "local",
        tmp_path / "abandoned",
    )  # squash-merged PR branch (deleted) / never pushed / closed-unmerged PR (deleted)
    for d in (merged, local, abandoned):
        git(work, "worktree", "add", "-q", "-b", f"b-{d.name}", str(d), "origin/main")
        (d / "f.txt").write_text(d.name)
        git(d, "add", "f.txt")
        git(d, "commit", "-qm", d.name)
    (tmp_path / "landed").write_text(
        json.dumps(
            [
                {"headRefOid": git(merged, "rev-parse", "HEAD"), "mergedAt": "2026-01-01T00:00:00Z"},
                {"headRefOid": git(abandoned, "rev-parse", "HEAD"), "mergedAt": None},
            ]
        )
    )
    env["LANDED"] = str(tmp_path / "landed")
    env["FAKE_ALL"] = json.dumps([{"id": "a1", "status": "idle", "name": "demo: X-02 builder", "cwd": str(used)}])
    ws = [("w1", used), ("w2", done), ("w3", dirty), ("w5", merged), ("w6", local), ("w7", abandoned)]
    env["FAKE_WS"] = json.dumps(
        [{"workspaceId": i, "project": "demo", "isolation": "worktree", "cwd": str(c), "name": i} for i, c in ws]
        + [{"workspaceId": "w4", "project": "demo", "isolation": "local", "cwd": str(work), "name": "Main"}]
    )
    env["HARNESS_REAP_MIN_AGE_S"] = "0"  # the worktrees are seconds old
    r = subprocess.run(["bash", "harness/agents/reap.sh"], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text().splitlines()
    assert {ln.split()[1] for ln in log if ln.startswith("wsarchived")} == {"w2", "w5"}, r.stdout + r.stderr
    assert "uncommitted changes" in r.stdout and "unpushed commits" in r.stdout


def test_reap_keeps_a_worktree_whose_agent_has_not_started(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    """Clean, pushed, no agent: a finished worktree, or one made a moment ago for a launch still under way."""
    work, env = repo
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    gh.write_text("#!/usr/bin/env bash\n")  # no open or merged PR
    gh.chmod(0o755)
    new, old = tmp_path / "new", tmp_path / "old"
    for d in (new, old):
        git(work, "worktree", "add", "-q", "-b", f"b-{d.name}", str(d), "origin/main")
    reflog = Path(git(old, "rev-parse", "--absolute-git-dir").strip()) / "logs/HEAD"
    reflog.write_text(re.sub(r"> \d+ ", f"> {int(time.time()) - 1000} ", reflog.read_text()))
    git(old, "checkout", "-q", "-B", "b-old-2")  # later activity does not make it new again
    env["FAKE_ALL"] = "[]"
    env["FAKE_WS"] = json.dumps(
        [
            {"workspaceId": d.name, "project": "demo", "isolation": "worktree", "cwd": str(d), "name": d.name}
            for d in (new, old)
        ]
    )
    r = subprocess.run(["bash", "harness/agents/reap.sh"], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text().splitlines()
    assert [ln.split()[1] for ln in log if ln.startswith("wsarchived")] == ["old"], r.stdout + r.stderr
    assert "keep workspace new (just created)" in r.stdout


@pytest.mark.invariant
def test_template_placeholder_is_not_a_verdict(repo: tuple[Path, dict[str, str]]) -> None:
    """The template's `<!-- reviewer writes CONTRACT APPROVED or CONTRACT CHANGES -->` comment."""
    work, env = repo
    push_contract(work, "X-01", "<!-- reviewer writes CONTRACT APPROVED or CONTRACT CHANGES: ... (T0/T1 only) -->")
    out, calls = run_loop(work, env)
    assert "contract reviewer started" in out, out
    assert "ARGS send" not in calls


def test_dashboard_ignores_template_placeholder() -> None:
    from harness.dash import contract_needs

    body = "x\n## Review\n<!-- reviewer writes CONTRACT APPROVED or CONTRACT CHANGES -->\n"
    assert contract_needs([{"id": "X-02", "tier": "T0", "status": "claimed"}], lambda _: body) == []


def test_resubmission_with_notes_under_review_is_rereviewed_not_rerelayed(
    repo: tuple[Path, dict[str, str]],
) -> None:
    """the builder appended 'addressed: …' notes under ## Review when resubmitting."""
    work, env = repo
    push_contract(work, "X-01", "CONTRACT CHANGES:\n- fix a")
    _, calls = run_loop(work, env)
    assert "ARGS send builder-1" in calls
    push_contract(work, "X-01", "CONTRACT CHANGES:\n- fix a\n\nBuilder: addressed (a) in scope.")
    out, calls = run_loop(work, env)
    assert "contract reviewer started" in out and "resubmitted" in out, out
    assert "ARGS send" not in calls  # the old CHANGES is not relayed a second time
    push_contract(work, "X-01", "CONTRACT CHANGES:\n- fix a\n\nBuilder: addressed (a).\n\nCONTRACT APPROVED")
    _, calls = run_loop(work, env)
    assert "ARGS send builder-1" in calls and "APPROVED" in calls  # a genuinely new verdict is relayed


def test_reap_archives_reviewer_copy_of_squash_merged_pr(repo: tuple[Path, dict[str, str]], tmp_path: Path) -> None:
    """A reviewer worktree with a local (rebased) copy of a PR + a review-note commit, after the PR was
    squash-merged and its branch deleted: HEAD is parked on origin, then archived. Detached HEAD → keep."""
    work, env = repo
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    same, other, detached = tmp_path / "rev-same", tmp_path / "rev-other", tmp_path / "rev-det"
    for d, text in ((same, "v2\n"), (other, "something else\n"), (detached, "v2\n")):
        git(work, "worktree", "add", "-q", "-b", f"t/X-0{len(d.name)}-x-1", str(d), "origin/main")
        (d / "feature.py").write_text(text)
        git(d, "add", "feature.py")
        git(d, "commit", "-qm", "feat")
        (d / "work" / "reviews").mkdir(parents=True, exist_ok=True)
        (d / "work" / "reviews" / "X.md").write_text("APPROVE\n")
        git(d, "add", "-A")
        git(d, "commit", "-qm", "review note")
    # the squash commit that landed on main for both branches' PRs has feature.py = "v2"
    git(work, "checkout", "-q", "main")
    (work / "feature.py").write_text("v2\n")
    git(work, "add", "feature.py")
    git(work, "commit", "-qm", "feat")
    git(work, "push", "-q", "origin", "main")
    mc = git(work, "rev-parse", "HEAD").strip()
    git(detached, "checkout", "-q", "--detach")
    heads = tmp_path / "heads"
    # like real gh, any --head value (even "") returns a merged PR; record what reap asked for
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'for ((i=1; i<$#; i++)); do [[ "${!i}" == --head ]] && { j=$((i+1)); echo "${!j}" >>"$HEADS"; '
        f'echo "{mc}"; exit 0; }}; done\n'
        'if [[ "$*" == *"pr list"* ]]; then echo ""; fi\ntrue\n'
    )
    gh.chmod(0o755)
    env["HEADS"] = str(heads)
    env["FAKE_ALL"] = "[]"
    env["FAKE_WS"] = json.dumps(
        [
            {"workspaceId": n, "project": "demo", "isolation": "worktree", "cwd": str(d), "name": n}
            for n, d in (("same", same), ("other", other), ("det", detached))
        ]
    )
    env["HARNESS_REAP_MIN_AGE_S"] = "0"  # the worktrees are seconds old
    r = subprocess.run(["bash", "harness/agents/reap.sh"], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text().splitlines()
    assert {ln.split()[1] for ln in log if ln.startswith("wsarchived")} == {"same", "other"}, r.stdout + r.stderr
    assert "detached HEAD" in r.stdout
    backups = git(work, "ls-remote", "origin", "refs/archive/*")
    assert all(git(d, "rev-parse", "HEAD").strip() in backups for d in (same, other)), backups
    assert sorted(heads.read_text().split()) == ["t/X-08-x", "t/X-09-x"]  # "-1" suffix stripped, never ""
