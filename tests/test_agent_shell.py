"""Shell helpers in harness/agents/_common.sh, exercised against a fake `paseo` on PATH."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from demo_repo import ROOT, policy_without_hosts

COMMON = ROOT / "harness" / "agents" / "_common.sh"

FAKE_PASEO = """#!/usr/bin/env bash
# Records every call; `run` prints a Created-workspace line like the real CLI.
echo "ARGS $*" >> "$FAKE_LOG"
echo "ENV PASEO_AGENT_ID=${PASEO_AGENT_ID:-unset}" >> "$FAKE_LOG"
case "$1" in
  run)
    if [[ -n "${FAKE_FAIL:-}" ]]; then
      [[ "$FAKE_FAIL" == 1 ]] && echo "boom: provider unavailable" || printf '%b\n' "$FAKE_FAIL"; exit 1
    fi
    [[ -z "${FAKE_NO_WKS:-}" ]] && echo "Created workspace wks_abc123 - t/x (t/x)"
    echo "Tip: pass --workspace"
    echo "agent-1  running  opencode  /tmp  t" ;;
  workspace) exit 0 ;;
  ls) echo "[]" ;;
esac
"""


@pytest.fixture()
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "paseo"
    fake.write_text(FAKE_PASEO)
    fake.chmod(0o755)
    # The repo policy minus its [[agents.host]] tables: these tests fake one local `paseo` (live
    # host tables would reach real daemons). Host placement is covered in test_hosts.py.
    pol = tmp_path / "policy-no-hosts.toml"
    pol.write_text(policy_without_hosts())
    e = {k: v for k, v in os.environ.items() if not k.startswith("PASEO_")}
    (tmp_path / "home").mkdir()
    e.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        FAKE_LOG=str(tmp_path / "calls.log"),
        PASEO_AGENT_ID="parent-session-should-not-leak",
        HARNESS_PASEO_PROJECT_ROOT=str(ROOT),
        HARNESS_POLICY_FILE=str(pol),
        HOME=str(tmp_path / "home"),  # launch-failures.json lands in ~/.demo/state: never the real one
    )
    return e


def sh(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail; source '{COMMON}'; {script}"],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


@pytest.mark.invariant
def test_workspace_title_unknown_task_does_not_kill_caller(env: dict[str, str]) -> None:
    r = sh('workspace_title builder NOPE; echo " after"', env)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "🔨 NOPE build after\n"


@pytest.mark.invariant
def test_paseo_launch_renames_workspace_and_drops_parent_session(env: dict[str, str]) -> None:
    r = sh('paseo_launch "🔨 M0-05 build · x" --title t "do it"', env)
    assert r.returncode == 0, r.stderr
    calls = Path(env["FAKE_LOG"]).read_text()
    assert "ARGS run --no-wait --env PYTEST_XDIST_AUTO_NUM_WORKERS=2 --thinking medium --title t do it" in calls
    assert "ARGS workspace rename wks_abc123 🔨 M0-05 build · x" in calls
    assert "parent-session-should-not-leak" not in calls
    assert "ENV PASEO_AGENT_ID=unset" in calls


# Paseo's real failure shape: the reason is the last line, after workspace noise.
REASON = "Error: Failed to create agent: Transport"
TRANSPORT = r"Created workspace wks_45dc - t (t)\nTip: pass --workspace <id>\n" + REASON


@pytest.mark.invariant
def test_paseo_launch_failure_logs_one_timestamped_reason_line(env: dict[str, str]) -> None:
    env["FAKE_FAIL"] = TRANSPORT
    r = sh('paseo_launch "ws" --title "demo: M0-05 builder" --label role=builder "x" >/dev/null', env)
    assert r.returncode != 0
    want = rf"\[\d\d:\d\d:\d\d\] launch FAILED: demo: M0-05 builder on local: {REASON}"
    assert re.search(rf"(?m)^{want}$", r.stderr), r.stderr


def test_launch_failures_counted_per_title_and_cleared_on_success(env: dict[str, str]) -> None:
    state = Path(env["HOME"]) / ".demo" / "state" / "launch-failures.json"
    launch = 'paseo_launch "ws" --title "demo: M0-05 builder" "x" >/dev/null || true'
    env["FAKE_FAIL"] = TRANSPORT
    sh(launch, env)
    sh(launch, env)
    sh('paseo_launch "ws" --title "demo: M0-06 builder" "x" >/dev/null || true', env)
    got = json.loads(state.read_text())
    f = got["demo: M0-05 builder"]
    assert (f["count"], f["host"], f["reason"]) == (2, "local", "Error: Failed to create agent: Transport")
    assert got["demo: M0-06 builder"]["count"] == 1
    del env["FAKE_FAIL"]
    assert sh(launch, env).returncode == 0
    assert list(json.loads(state.read_text())) == ["demo: M0-06 builder"]  # only the title that started


@pytest.mark.invariant
def test_paseo_launch_without_new_workspace_succeeds_and_skips_rename(env: dict[str, str]) -> None:
    # no "Created workspace" line (e.g. contract review, no --new-workspace)
    # must not abort a set -e caller after the agent already started.
    env["FAKE_NO_WKS"] = "1"
    r = sh('paseo_launch "some title" --title t x >/dev/null; echo REACHED', env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "REACHED"
    assert "workspace rename" not in Path(env["FAKE_LOG"]).read_text()


def test_paseo_launch_empty_title_skips_rename(env: dict[str, str]) -> None:
    r = sh('paseo_launch "" --title t x >/dev/null; echo REACHED', env)
    assert r.returncode == 0 and r.stdout.strip() == "REACHED"
    assert "workspace rename" not in Path(env["FAKE_LOG"]).read_text()


def test_reviewer_running_for_pr_matches_exact_pr_number(env: dict[str, str], tmp_path: Path) -> None:
    # With several parallel reviewers, at most one may run per PR; "#1" must not match "#19".
    listing = '[{"status":"running","name":"demo: review PR #19"},{"status":"idle","name":"demo: review PR #20"}]'
    fake = Path(env["PATH"].split(":")[0]) / "paseo"
    fake.write_text(f"#!/usr/bin/env bash\necho '{listing}'\n")
    fake.chmod(0o755)

    def running(pr: int) -> bool:
        return sh(f"reviewer_running_for_pr {pr}", env).returncode == 0

    assert running(19)
    assert not running(1)
    assert not running(20)  # idle, not running


REVIEW = ROOT / "scripts" / "agents" / "review.sh"

FAKE_GH = """#!/usr/bin/env bash
# `gh pr list` -> $FAKE_PENDING as PRs that only a stranger has "approved"; `gh pr view` -> branch+author JSON / title.
case "$1 $2" in
  "pr list") printf '{"number":%s,"comments":[{"author":{"login":"stranger"},"body":"APPROVE"}]}\\n' $FAKE_PENDING ;;
  "pr view") [[ "$*" == *headRefName* ]] \\
    && printf '{"headRefName":"fix/some-branch","author":{"login":"%s"}}\\n' "${FAKE_AUTHOR:-owner}" \\
    || echo "Some PR title" ;;
esac
"""


def review_env(env: dict[str, str], running_prs: list[int]) -> dict[str, str]:
    """Fake `paseo ls` listing running reviewers for `running_prs`, plus a fake `gh`."""
    bin_dir = Path(env["PATH"].split(":")[0])
    listing = ",".join(f'{{"status":"running","name":"demo: pr{n} reviewer PR #{n}"}}' for n in running_prs)
    (bin_dir / "paseo").write_text(f"#!/usr/bin/env bash\necho '[{listing}]'\n")
    (bin_dir / "gh").write_text(FAKE_GH)
    for f in ("paseo", "gh"):
        (bin_dir / f).chmod(0o755)
    env["HARNESS_PR_AUTHOR"] = "owner"
    return env


def review(args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", "-c", f"bash '{REVIEW}' {args}"], capture_output=True, text=True, env=env, cwd=ROOT)


def launched(r: subprocess.CompletedProcess[str]) -> list[str]:
    return [ln for ln in r.stdout.splitlines() if "agent run" in ln]


@pytest.mark.invariant
def test_review_pr_skips_when_reviewer_already_running(env: dict[str, str]) -> None:
    review_env(env, running_prs=[19])
    r = review("19 --dry-run", env)
    assert r.returncode == 0, r.stderr
    assert launched(r) == []
    assert "PR #19: reviewer already running" in r.stdout
    r = review("1 --dry-run", env)  # "#1" must not match the running "#19"
    assert r.returncode == 0, r.stderr
    assert len(launched(r)) == 1 and "PR#1 review" in launched(r)[0]


def test_review_pending_skips_running_pr_and_respects_budget(env: dict[str, str]) -> None:
    # max 5, 4 running (#19..#22): only 1 slot; #19 is pending but already being reviewed.
    review_env(env, running_prs=[19, 20, 21, 22])
    env.update(HARNESS_MAX_REVIEWERS="5", FAKE_PENDING="19 23 24 25")
    r = review("--pending --dry-run", env)
    assert r.returncode == 0, r.stderr
    out = launched(r)
    assert len(out) == 1 and "PR#23 review" in out[0]
    assert "PR #19: reviewer already running" in r.stdout
    assert "PR #24 waits" in r.stdout


@pytest.mark.invariant
def test_review_skips_other_authors(env: dict[str, str]) -> None:
    """Public repo: a stranger's PR must never get a reviewer (it would run `make check` on their code)."""
    review_env(env, running_prs=[])
    env.update(FAKE_AUTHOR="stranger", FAKE_PENDING="7")
    for args in ("7 --dry-run", "--pending --dry-run"):
        r = review(args, env)
        assert r.returncode == 0, r.stderr
        assert launched(r) == [] and "PR #7: not by the repo owner" in r.stdout


def test_review_pending_full_budget_launches_nothing(env: dict[str, str]) -> None:
    review_env(env, running_prs=[1, 2])
    env.update(HARNESS_MAX_REVIEWERS="2", FAKE_PENDING="3 4")
    r = review("--pending --dry-run", env)
    assert r.returncode == 0, r.stderr
    assert launched(r) == []


def test_review_pending_failed_launch_does_not_stop_the_next_pr(env: dict[str, str]) -> None:
    """under set -e the first failed reviewer launch ended `--pending`; later PRs got none."""
    review_env(env, running_prs=[])
    bin_dir = Path(env["PATH"].split(":")[0])
    (bin_dir / "paseo").write_text(
        '#!/usr/bin/env bash\necho "ARGS $*" >> "$FAKE_LOG"\n'
        'case "$1" in ls) echo "[]" ;; workspace) ;; run)\n'
        '  [[ "$*" == *"PR #3 "* ]] && { echo "Error: Failed to create agent: Transport"; exit 1; }\n'
        '  echo "agent-1 running" ;; esac\n'
    )
    env.update(HARNESS_MAX_REVIEWERS="5", FAKE_PENDING="3 4")
    r = review("--pending", env)
    assert r.returncode == 0, r.stderr
    assert "launch FAILED: demo: pr3 reviewer PR #3 on local: Error: Failed to create agent: Transport" in r.stderr
    assert "reviewer started: PR #3 " not in r.stdout
    assert "reviewer started: PR #4 " in r.stdout


def test_titles_and_paths_come_from_harness_toml(env: dict[str, str], tmp_path: Path) -> None:
    paseo_root = tmp_path / "acme-checkout"
    (paseo_root / ".git").mkdir(parents=True)
    cfg = tmp_path / ".harness.toml"
    cfg.write_text(f'[project]\nname = "acme"\npaseo_root = "{paseo_root}"\n[prompts]\ndir = "p/roles"\n')
    env["HARNESS_CONFIG"] = str(cfg)
    del env["HARNESS_PASEO_PROJECT_ROOT"]
    r = sh('echo "$PROJECT|$PASEO_PROJECT_ROOT|$PROMPTS_REL|$PROMPTS"', env)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == f"acme|{paseo_root}|p/roles|{ROOT}/p/roles"

    review_env(env, running_prs=[])
    r = review("7 --dry-run", env)
    assert r.returncode == 0, r.stderr
    (line,) = launched(r)
    assert "--title acme: pr7 reviewer PR #7" in line and f"--cwd {paseo_root}" in line
    assert "demo" not in line


@pytest.mark.invariant
@pytest.mark.parametrize("body", [None, '[project]\nname = ""\n'])
def test_bad_harness_config_fails_closed(env: dict[str, str], tmp_path: Path, body: str | None) -> None:
    cfg = tmp_path / "h.toml"
    if body is not None:
        cfg.write_text(body)
    env["HARNESS_CONFIG"] = str(cfg)
    r = sh('echo "$PROJECT"', env)
    assert r.returncode == 2 and r.stdout == ""
    assert r.stderr.startswith("ERROR agents: ") and "hint:" in r.stderr


def test_shims_exec_harness_scripts() -> None:
    for shim in (ROOT / "scripts" / "agents").glob("*.sh"):
        target = ROOT / "harness" / "agents" / shim.name
        assert target.is_file() and f"harness/agents/{shim.name}" in shim.read_text(), shim


@pytest.mark.parametrize("role", ["builder", "reviewer", "fixer"])
def test_paseo_launch_sets_thinking_from_role(env: dict[str, str], role: str) -> None:
    r = sh(f'paseo_launch "t" --title t --label role={role} "x" >/dev/null', env)
    assert r.returncode == 0, r.stderr
    run_line = next(ln for ln in Path(env["FAKE_LOG"]).read_text().splitlines() if ln.startswith("ARGS run"))
    assert "--thinking medium" in run_line


def test_paseo_launch_explicit_thinking_wins(env: dict[str, str]) -> None:
    sh('paseo_launch "t" --thinking high --title t --label role=reviewer "x" >/dev/null', env)
    run_line = next(ln for ln in Path(env["FAKE_LOG"]).read_text().splitlines() if ln.startswith("ARGS run"))
    assert run_line.count("--thinking") == 1 and "--thinking high" in run_line


def test_paseo_launch_empty_thinking_passes_no_flag(env: dict[str, str]) -> None:
    env["HARNESS_BUILDER_THINKING"] = ""
    sh('paseo_launch "t" --title t --label role=builder "x" >/dev/null', env)
    run_line = next(ln for ln in Path(env["FAKE_LOG"]).read_text().splitlines() if ln.startswith("ARGS run"))
    assert "--thinking" not in run_line


@pytest.mark.parametrize("provider,has_mode", [("omp/router/model-b", False), ("opencode/router/model-b", True)])
def test_paseo_launch_mode_only_for_opencode(env: dict[str, str], provider: str, has_mode: bool) -> None:
    # omp rejects OpenCode's `--mode build`; it must use its own default.
    r = sh(
        f'paseo_launch "t" --title t --provider {provider} --mode build --label role=builder "x" >/dev/null',
        env,
    )
    assert r.returncode == 0, r.stderr
    run_line = next(ln for ln in Path(env["FAKE_LOG"]).read_text().splitlines() if ln.startswith("ARGS run"))
    assert ("--mode build" in run_line) is has_mode and ("build" in run_line.split()) is has_mode
    assert f"--provider {provider}" in run_line


AGENT_KEYS = 'echo "$MAX_BUILDERS|$MAX_REVIEWERS|$BUILDER_PROVIDER|$REVIEWER_PROVIDER|$AUTO_TIERS|$MAX_OPEN_PRS"'


@pytest.mark.invariant
def test_agents_reader_same_with_host_block(env: dict[str, str], tmp_path: Path) -> None:
    """a [[agents.host]] table used to make the reader raise, and `|| true` reset every cap."""
    base = (ROOT / "config" / "merge_policy.toml").read_text()
    plain, with_host = tmp_path / "plain.toml", tmp_path / "host.toml"
    plain.write_text(base)
    with_host.write_text(base + '\n[[agents.host]]\nname = "lap"\npaseo = "h:1"\nmax_builders = 1\nmax_reviewers = 1\n')
    out = []
    for p in (plain, with_host):
        env["HARNESS_POLICY_FILE"] = str(p)
        r = sh(AGENT_KEYS, env)
        assert r.returncode == 0, r.stderr
        out.append(r.stdout)
    assert out[0] == out[1] and out[0].split("|")[0] != "2"  # real value, not the default


def test_agents_reader_parse_error_is_loud(env: dict[str, str], tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[agents]\nmax_builders = = 3\n")
    env["HARNESS_POLICY_FILE"] = str(bad)
    r = sh(AGENT_KEYS, env)
    assert r.returncode == 2 and r.stdout == ""
    assert "ERROR agents:" in r.stderr


# --- loop scripts read the graph through graph.py; archived tasks count as done -------------
# Reuses the loop-waste fixture repo (bare origin, fake paseo + gh) and adds milestone A, archived on main.
from test_loop_waste import TASK, commit, gh, git, open_pr, push_contract, repo, run  # noqa: E402

__all__ = ["repo"]  # pytest fixture, imported


def _archive_on_main(work: Path, extra: list[dict] | None = None) -> None:
    import json

    a01 = {
        **TASK,
        "id": "A-01",
        "milestone": "A",
        "tier": "T2",
        "status": "done",
        "claimed_by": "b",
        "pr": 1,
        "touches": ["src/a/"],
    }
    commit(
        work,
        "work/archive/graph-A.json",
        json.dumps({"milestone": "A", "tasks": [a01, *(extra or [])]}, indent=2) + "\n",
        "archive A",
    )
    g = json.loads((work / "work/graph.json").read_text())
    g["milestones"] = ["A", *g["milestones"]]
    next(t for t in g["tasks"] if t["id"] == "X-02")["deps"] = ["A-01"]
    commit(work, "work/graph.json", json.dumps(g, indent=2) + "\n", "X-02 depends on archived A-01")
    git(work, "push", "-q", "origin", "main")
    r = subprocess.run(["python3", "scripts/graph.py", "check"], cwd=work, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


@pytest.mark.invariant
def test_dispatch_archived_dep(repo) -> None:
    work, env = repo
    _archive_on_main(work)
    gh(env, "pr_open", "")
    code, out, calls = run(work, env, "dispatch.sh", "--task", "X-02")
    assert code == 0 and "KeyError" not in out and "deps not done" not in out, out
    assert "PASEO run" in calls


@pytest.mark.invariant
def test_reap_archived_done(repo) -> None:
    import json

    work, env = repo
    _archive_on_main(work)
    env["FAKE_ALL"] = json.dumps(
        [
            {"id": "a1", "status": "idle", "name": "demo: A-01 builder"},
            {"id": "x2", "status": "idle", "name": "demo: X-02 builder"},
        ]
    )
    code, out, _ = run(work, env, "reap.sh", "--dry-run")
    assert code == 0 and "would archive demo: A-01 builder" in out, out
    assert "X-02 builder" not in out


@pytest.mark.invariant
def test_orphans_claimed_ids(repo) -> None:
    work, env = repo
    _archive_on_main(work)
    code, out, calls = run(work, env, "orphans.sh", "--dry-run")
    assert code == 0 and "X-01 would reset to todo" in out, out
    assert "A-01" not in out and "X-03" not in out and "PASEO run" not in calls


@pytest.mark.invariant
def test_contracts_claimed_t01(repo) -> None:
    work, env = repo
    _archive_on_main(work)
    push_contract(work, "")
    code, out, _ = run(work, env, "contracts.sh", "--dry-run")
    assert code == 0 and "X-01 would start contract reviewer" in out, out
    assert "X-03" not in out and "A-01" not in out  # in_review T0 and archived: not claimed


def _followup_pr(work: Path, env: dict[str, str]) -> None:
    import json

    git(work, "checkout", "-q", "-b", "t/A-01-x", "origin/main")
    head = commit(work, "fa.txt", "x\n", "feat")
    git(work, "push", "-q", "origin", "t/A-01-x")
    git(work, "checkout", "-q", "main")
    open_pr(work, env, head, [{"body": "APPROVE-WITH-FOLLOWUP: doc line", "createdAt": "2026-01-14T11:00:00Z"}])
    view = json.loads(Path(env["GH_DIR"], "pr_view.json").read_text())
    gh(env, "pr_view.json", {**view, "headRefName": "t/A-01-x"})


@pytest.mark.invariant
def test_automerge_followup_archived_parent(repo) -> None:
    import json

    work, env = repo
    _archive_on_main(work)
    _followup_pr(work, env)
    _, out, _ = run(work, env, "automerge.sh")
    assert "follow-up task A-01-F9 added" in out, out
    git(work, "fetch", "-q", "origin")
    t = {t["id"]: t for t in json.loads(git(work, "show", "origin/main:work/graph.json"))["tasks"]}["A-01-F9"]
    assert (t["milestone"], t["touches"]) == ("A", ["src/a/"])  # from the archived parent


@pytest.mark.invariant
def test_automerge_followup_archived_id_refused(repo) -> None:
    work, env = repo
    _archive_on_main(work, [{**TASK, "id": "A-01-F9", "milestone": "A", "tier": "T3", "status": "done"}])
    _followup_pr(work, env)
    git(work, "fetch", "-q", "origin")
    before = git(work, "rev-parse", "origin/main")
    _, out, _ = run(work, env, "automerge.sh")
    assert "A-01-F9 already exists" in out, out
    git(work, "fetch", "-q", "origin")
    assert git(work, "rev-parse", "origin/main") == before


@pytest.mark.invariant
@pytest.mark.parametrize("other_dirty", [False, True])
def test_reap_workspace_graph_only_dirty(repo, other_dirty: bool) -> None:
    """Builders' `graph.py claim|status` leaves the worktree's work/graph.json modified (main has the real
    state). That alone must not keep a finished workspace; any other uncommitted file still must."""
    work, env = repo
    wt = work.parent / "wt"
    git(work, "worktree", "add", "-q", "--detach", str(wt), "origin/main")  # pushed: on a remote branch
    (wt / "work/graph.json").write_text("{}\n")
    if other_dirty:
        (wt / "a.txt").write_text("unsaved\n")
    ws = [{"workspaceId": "w1", "project": "demo", "isolation": "worktree", "cwd": str(wt), "name": "w1"}]
    paseo = Path(env["PATH"].split(":")[0]) / "paseo"
    paseo.write_text(
        paseo.read_text().replace(
            "  *) exit 0 ;;",
            f"  workspace) if [[ $2 == ls ]]; then echo '{json.dumps(ws)}'; fi ;;\n  *) exit 0 ;;",
        )
    )
    env["REAP_LOCAL_ONLY"] = "1"
    env["HARNESS_REAP_MIN_AGE_S"] = "0"  # the worktrees are seconds old
    code, out, calls = run(work, env, "reap.sh")
    assert code == 0, out
    dirty = git(wt, "status", "--porcelain")
    if other_dirty:
        assert "keep workspace w1 (uncommitted changes)" in out, out
        assert "workspace archive" not in calls
        assert " M work/graph.json" in dirty and " M a.txt" in dirty  # nothing discarded
    else:
        assert "archived workspace w1" in out and "PASEO workspace archive w1" in calls, out
        assert dirty == ""  # graph.json restored to HEAD before the archive


def test_rotate_log_daily_keeps_n_and_dash_reads_across(env: dict[str, str], tmp_path: Path) -> None:
    from harness.dash import looplog

    log = tmp_path / "merge_loop.log"
    log.write_text("[10:00:00] builder started: A — t\n")
    os.utime(log, (0, 86400 * 365))  # yesterday or older
    for i in range(1, 3):
        log.with_name(f"merge_loop.log.{i}").write_text(f"gen{i}\n")
    assert sh(f"rotate_log '{log}' 2", env).returncode == 0
    assert log.read_text() == "" and log.with_name("merge_loop.log.1").read_text().startswith("[10:00:00]")
    assert log.with_name("merge_loop.log.2").read_text() == "gen1\n"  # gen2 dropped (keep 2)
    assert not log.with_name("merge_loop.log.3").exists()
    assert looplog.tail(log, 1 << 20) == (["gen1", "[10:00:00] builder started: A — t"], True)
    log.write_text("x\n")
    assert sh(f"rotate_log '{log}' 2", env).returncode == 0
    assert log.read_text() == "x\n"  # written today: once per day only
