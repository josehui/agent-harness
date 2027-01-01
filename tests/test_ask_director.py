"""ask_director.sh: "Needs you" waits, one batch at a time, to the Director inbox agent, never the Director's own chat."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from demo_repo import ROOT, policy_without_hosts

FAKE = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$FAKE_LOG"
case "$(basename "$0") $1 $2" in
  "gh pr list") if [[ "$*" == *merged* ]]; then cat "$FAKE_RELAXED"; else cat "$FAKE_PRS"; fi ;;
  "gh pr view") echo "title of $3" ;;
  "gh api graphql") jq '{data: {repository: {pullRequests: {nodes: [.[] | {number, commits: {nodes: [{commit: .commits[-1]}]}}]}}}}' "$FAKE_PRS" ;;
  "gh run list") if [[ "$*" == *--commit* ]]; then echo "${FAKE_RUNS:-[]}"; else echo '[]'; fi ;;
  "gh repo view") echo https://github.com/o/r ;;
  "paseo ls"*) cat "$FAKE_AGENTS" ;;
  "paseo provider"*) echo '[]' ;;
  "paseo run"*) echo "Created workspace wks_abc - x"; echo "ib-new running" ;;
  "paseo send"*) [[ -z "${FAKE_SEND_FAIL:-}" ]] || exit 1 ;;
esac
"""
GRAPH = {
    "version": 1,
    "milestones": ["H"],
    "tasks": [
        {"id": "H-01", "milestone": "H", "title": "dep", "tier": "T2", "deps": [], "status": "done"},
        {"id": "H-02", "milestone": "H", "title": "stuck", "tier": "T2", "deps": ["H-01"],
         "status": "needs-human", "notes": "old " * 300 + "| todo: orphaned | needs-human: 3 review rounds"},
        {"id": "H-03", "milestone": "H", "title": "parked", "tier": "T2", "deps": [], "status": "needs-human",
         "notes": "needs-human: needs a paid key | Director 2026-01-01: parked until M4"},
    ],
}  # fmt: skip
MAIN_CHAT = {"id": "cap-1", "name": "Main chat", "status": "idle", "labels": {}}


def pr(head: str, ci: str = "SUCCESS", review: str = "APPROVE ok", n: int = 7) -> dict:
    return {
        "number": n,
        "title": "policy tweak",
        "url": f"https://github.com/o/r/pull/{n}",
        "headRefName": "t/X-01-a",
        "headRefOid": head,
        "labels": [{"name": "needs-director"}],
        "mergeable": "MERGEABLE",
        "files": [{"path": "config/merge_policy.toml", "additions": 1, "deletions": 0}],
        "commits": [{"committedDate": "2026-01-01T00:00:00Z"}],
        "author": {"login": "owner"},
        "comments": [{"body": review, "author": {"login": "owner"}, "createdAt": "2026-01-01T01:00:00Z"}],
        "statusCheckRollup": [{"name": "ci", "conclusion": ci, "startedAt": "2026-01-01T00:30:00Z"}],
    }


def inbox(replied: datetime | None = None, status: str = "idle") -> dict:
    return {
        "id": "ib-1",
        "name": "demo: Director inbox",
        "status": status,
        "labels": {"role": "inbox"},
        "createdAt": "2026-01-01T00:00:00Z",
        "lastUserMessageAt": replied.isoformat() if replied else None,
    }


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    b = tmp_path / "bin"
    b.mkdir()
    for n in ("gh", "paseo"):
        (b / n).write_text(FAKE)
        (b / n).chmod(0o755)
    pol = tmp_path / "policy.toml"  # no [[agents.host]]: one local fake paseo
    pol.write_text(policy_without_hosts())
    (tmp_path / "graph.json").write_text(json.dumps(GRAPH))
    (tmp_path / "prs.json").write_text(json.dumps([pr("aaa")]))
    (tmp_path / "relaxed.json").write_text("[]")
    (tmp_path / "agents.json").write_text(json.dumps([MAIN_CHAT, inbox()]))
    cfg = tmp_path / "harness.toml"
    cfg.write_text(f'[project]\nname = "demo"\ngraph_file = "{tmp_path / "graph.json"}"\n[policy]\nfile = "{pol}"\n')
    proj = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    state = tmp_path / "home/.demo/state"
    state.mkdir(parents=True)
    # requests.sh's state: #9 labelled needs-director by triage, with its question
    (state / "requests.json").write_text(
        json.dumps({"director": [9], "options": {"9": "Paid?"}, "questions": {"9": "Paid source? 1. yes 2. no"}})
    )
    e = {k: v for k, v in os.environ.items() if not k.startswith(("PASEO_", "HARNESS_", "HARNESS_"))}
    e.update(
        PATH=f"{b}:{os.environ['PATH']}",
        FAKE_LOG=str(tmp_path / "calls.log"),
        FAKE_PRS=str(tmp_path / "prs.json"),
        FAKE_RELAXED=str(tmp_path / "relaxed.json"),
        FAKE_AGENTS=str(tmp_path / "agents.json"),
        HOME=str(tmp_path / "home"),
        HARNESS_CONFIG=str(cfg),
        HARNESS_POLICY_FILE=str(pol),
        HARNESS_PASEO_PROJECT_ROOT=str(proj),
    )
    return e


def put(env: dict[str, str], key: str, data: object) -> None:
    Path(env[key]).write_text(json.dumps(data))


def run(env: dict[str, str]) -> tuple[str, list[str], list[str]]:
    """(stdout, `paseo send` calls, `paseo run` calls) of one pass."""
    log = Path(env["FAKE_LOG"])
    log.write_text("")
    r = subprocess.run(["bash", "harness/agents/ask_director.sh"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    return r.stdout, calls.split("paseo send ")[1:], calls.split("paseo run ")[1:]


def answered(env: dict[str, str]) -> None:
    subprocess.run(["python3", "-m", "harness.dash.asks", "answered"], cwd=ROOT, env=env, check=True)


def test_batch_to_inbox_only_short_lines_decided_tasks_skipped(env: dict[str, str]) -> None:
    out, (msg,), started = run(env)
    assert started == [] and msg.startswith("ib-1 --no-wait --behavior queue demo loop: waiting on you (3):")
    assert '1. Merge PR #7 "policy tweak": reviewer APPROVE, CI green. Options: 1) merge it' in msg
    assert "request #9: Paid source? 1. yes 2. no" in msg and "https://github.com/o/r/issues/9" in msg
    # only the last note segment, never the history; H-03 was decided by the Director and has not moved since
    assert 'task H-02 "stuck" (needs-human): 3 review rounds.' in msg and "old" not in msg and "H-03" not in msg
    assert all(len(ln) < 400 for ln in msg.splitlines())
    assert "asked the Director about 3 item(s) (inbox ib-1)" in out


def test_inbox_created_once_and_reused_never_the_main_chat(env: dict[str, str]) -> None:
    put(env, "FAKE_AGENTS", [MAIN_CHAT])  # no inbox yet (or archived: not listed)
    models = {"builder": {"provider": "omp/router/picked", "thinking": "medium"}}  # the dashboard's picker
    Path(env["HOME"], ".demo/state/agent-models.json").write_text(json.dumps(models))
    _, sent, (started,) = run(env)
    assert sent == [] and "--title demo: Director inbox" in started and "--label role=inbox" in started
    assert "/.harness/prompts/inbox.md" in started and "waiting on you (3)" in started
    assert "--provider omp/router/picked" in started and "--mode" not in started
    assert run(env)[1:] == ([], [])  # started, not listed yet: no second inbox, no send to anyone
    put(env, "FAKE_AGENTS", [MAIN_CHAT, inbox(datetime.now(UTC))])  # listed now; its last user message = the batch
    put(env, "FAKE_PRS", [pr("bbb")])
    assert run(env)[1:] == ([], [])  # batch open: the new PR head waits
    put(env, "FAKE_AGENTS", [MAIN_CHAT, inbox(datetime.now(UTC)), inbox() | {"id": "ib-2", "status": "closed"}])
    answered(env)
    _, (msg,), started = run(env)
    assert started == [] and msg.startswith("ib-1 ") and "(1)" in msg and "PR #7" in msg
    assert "cap-1" not in Path(env["FAKE_LOG"]).read_text().replace("paseo ls", "")


def test_another_projects_inbox_is_not_used(env: dict[str, str]) -> None:
    """It works in the other repo: "approve PR #7" would be applied to that repo's PR #7."""
    put(env, "FAKE_AGENTS", [inbox() | {"id": "ib-other", "name": "other: Director inbox"}])
    _, sent, (started,) = run(env)
    assert sent == [] and "--title demo: Director inbox" in started


def test_second_batch_withheld_until_the_director_replies(env: dict[str, str]) -> None:
    run(env)
    put(env, "FAKE_PRS", [pr("bbb"), pr("ccc", n=8)])
    put(env, "FAKE_AGENTS", [inbox(datetime.now(UTC))])  # the batch itself: not a reply
    assert run(env)[1] == []
    put(env, "FAKE_AGENTS", [inbox(datetime.now(UTC), status="running")])
    assert run(env)[1] == []  # in conversation: wait
    put(env, "FAKE_AGENTS", [inbox(datetime.now(UTC) + timedelta(minutes=5))])  # the reply
    (msg,) = run(env)[1]
    assert "(2)" in msg and "PR #7" in msg and "PR #8" in msg and "request #9" not in msg
    assert run(env)[1] == []  # that batch is open now


def test_inbox_replaced_gets_the_open_batch_again(env: dict[str, str]) -> None:
    run(env)
    put(env, "FAKE_AGENTS", [inbox() | {"id": "ib-2"}])  # ib-1 archived, a new one exists
    (msg,) = run(env)[1]
    assert msg.startswith("ib-2 ") and "(3)" in msg


def test_inbox_unloaded_after_an_idle_hour_is_reused(env: dict[str, str]) -> None:
    """Paseo shows an idle agent as `closed` after ~1 h; each time a new inbox got the batch."""
    run(env)
    put(env, "FAKE_AGENTS", [inbox(status="closed")])
    assert run(env)[1:] == ([], [])  # unanswered: no new inbox, no repeat
    answered(env)
    put(env, "FAKE_PRS", [pr("bbb")])
    _, (msg,), started = run(env)
    assert started == [] and msg.startswith("ib-1 ") and "PR #7" in msg


def test_answered_closes_the_batch_when_the_clock_stepped_back(env: dict[str, str]) -> None:
    """`answered` stamped before the batch's own ts left it open, so nothing was asked again."""
    run(env)
    p = Path(env["HOME"], ".demo/state/director-asks.json")
    st = json.loads(p.read_text())
    st["open"]["ts"] += 60  # sent just before the clock stepped back a minute
    p.write_text(json.dumps(st))
    put(env, "FAKE_PRS", [pr("bbb")])
    assert run(env)[1] == []  # still unanswered
    answered(env)
    (msg,) = run(env)[1]
    assert "(1)" in msg and "PR #7" in msg


def test_relaxed_merges_are_not_asked(env: dict[str, str]) -> None:
    put(env, "FAKE_RELAXED", [{"number": n, "title": "", "url": "", "mergedAt": "x"} for n in (11, 12, 13)])
    (msg,) = run(env)[1]
    assert "relaxed" not in msg and "(3)" in msg


def test_parked_task_is_not_asked_until_it_has_a_new_note(env: dict[str, str]) -> None:
    gp = Path(env["HOME"]).parent / "graph.json"
    g = json.loads(gp.read_text())
    t = g["tasks"][1]
    t["notes"] += " | needs-human: parked: until H-09 is done"
    gp.write_text(json.dumps(g))
    (msg,) = run(env)[1]
    assert "H-02" not in msg and "(2)" in msg
    answered(env)
    t["notes"] += " | needs-human: H-09 is done. Director: run the demo"
    gp.write_text(json.dumps(g))
    (msg,) = run(env)[1]
    assert '1. Do task H-02 "stuck" (needs-human): run the demo (H-09 is done.).' in msg


def test_do_not_merge_pr_is_not_offered_as_ready(env: dict[str, str]) -> None:
    p = pr("a")
    p["labels"].append({"name": "do-not-merge"})
    put(env, "FAKE_PRS", [p])
    (msg,) = run(env)[1]
    assert 'Release or close PR #7 "policy tweak": do-not-merge is set' in msg and "1) leave it" in msg


@pytest.mark.parametrize(
    "p", [pr("a", ci="IN_PROGRESS"), pr("a", review="none"), pr("a") | {"mergeable": "CONFLICTING"}]
)
def test_unmergeable_director_pr_not_asked(env: dict[str, str], p: dict) -> None:
    put(env, "FAKE_PRS", [p])
    (msg,) = run(env)[1]
    assert "PR #7" not in msg and "(2)" in msg


def test_pr_guards_only_red_asks_for_the_label(env: dict[str, str]) -> None:
    p = pr("a")
    p["statusCheckRollup"].append({"name": "pr-guards", "conclusion": "FAILURE", "startedAt": "2026-01-01T00:31:00Z"})
    put(env, "FAKE_PRS", [p])
    (msg,) = run(env)[1]
    assert "Add director-approved to PR #7" in msg and "CI green except pr-guards: needs your label" in msg
    assert "1) add director-approved" in msg


def test_stall_is_asked_once_per_cause(env: dict[str, str]) -> None:
    put(env, "FAKE_PRS", [])
    old = datetime.now(UTC).timestamp() - 3 * 3600
    st = Path(env["HOME"], ".demo/state")
    (st / "main-red").write_text(f"{int(old)} red\n")
    (msg,) = run(env)[1]
    assert "stall: main CI is red for 180 min" in msg and 'reply "main-red <option>' in msg
    answered(env)
    assert run(env)[1] == []  # still red, minutes later: same cause
    (st / "waiting-prs.json").write_text(json.dumps({"7": {"since": old, "cause": "", "note": "merge conflict"}}))
    (msg,) = run(env)[1]
    assert "(1)" in msg and "#7 green and approved" in msg and "Loop log: merge conflict" in msg
    answered(env)
    (st / "waiting-prs.json").write_text(json.dumps({"7": {"since": old, "cause": "", "note": "draft"}}))
    (msg,) = run(env)[1]
    assert "(1)" in msg and "Loop log: draft" in msg  # another cause: a new ask


def test_main_untested_only_when_old_and_no_run_going(env: dict[str, str]) -> None:
    mark = Path(env["HOME"], ".demo/state/main-untested")
    put(env, "FAKE_PRS", [])
    mark.write_text("abc1234def0 90\n")
    (msg,) = run(env | {"FAKE_RUNS": '[{"status": "in_progress"}]'})[1]
    assert "main-untested" not in msg  # its run is going: the loop's concern
    answered(env)
    mark.write_text("abc1234def0 45\n")
    assert run(env)[1] == []  # younger than 60 min
    mark.write_text("abc1234def0 90\n")
    (msg,) = run(env)[1]
    assert "(1)" in msg and "main-untested: main abc1234 has no completed ci run after 90 min" in msg


def test_failed_send_logged_once_and_retried(env: dict[str, str]) -> None:
    out, sent, _ = run(env | {"FAKE_SEND_FAIL": "1"})
    assert len(sent) == 1 and "ask_director: send FAILED" in out
    out, sent, _ = run(env | {"FAKE_SEND_FAIL": "1"})
    assert len(sent) == 1 and "FAILED" not in out  # retried, logged once per streak
    _, (msg,), _ = run(env)
    assert "(3)" in msg


def test_inbox_off_sends_nothing(env: dict[str, str]) -> None:
    cfg = Path(env["HARNESS_CONFIG"])
    cfg.write_text(cfg.read_text() + "[agents]\ninbox = false\n")
    assert run(env) == ("", [], [])
    assert not (Path(env["HOME"]) / ".demo/state/director-asks.json").exists()
