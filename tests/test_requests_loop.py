"""requests.sh: untriaged `demo-request` issues → one triage agent per batch, never twice."""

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
  "gh issue list") if [[ "$*" == *needs-director* ]]; then cat "$FAKE_DIR" 2>/dev/null || echo '[]';
                   else cat "$FAKE_ISSUES"; fi ;;
  "gh api user") echo boss ;;
  "paseo ls"*) echo "${FAKE_AGENTS:-[]}" ;;
  "paseo run"*) echo "Created workspace wks_abc - x"; echo "agent-9 running" ;;
esac
"""


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    b = tmp_path / "bin"
    b.mkdir()
    for n in ("gh", "paseo"):
        (b / n).write_text(FAKE)
        (b / n).chmod(0o755)
    pol = tmp_path / "policy.toml"  # no [[agents.host]]: one local fake paseo
    pol.write_text(policy_without_hosts())
    proj = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    (tmp_path / "home").mkdir()
    e = {k: v for k, v in os.environ.items() if not k.startswith(("PASEO_", "HARNESS_"))}
    e.update(
        PATH=f"{b}:{os.environ['PATH']}",
        FAKE_LOG=str(tmp_path / "calls.log"),
        FAKE_ISSUES=str(tmp_path / "i.json"),
        FAKE_DIR=str(tmp_path / "dir.json"),
        HOME=str(tmp_path / "home"),
        HARNESS_POLICY_FILE=str(pol),
        HARNESS_PASEO_PROJECT_ROOT=str(proj),
    )
    return e


def issues(env: dict[str, str], *rows: tuple[int, float, list[str]]) -> None:
    now = datetime.now(UTC)
    Path(env["FAKE_ISSUES"]).write_text(
        json.dumps(
            [
                {
                    "number": n,
                    "createdAt": (now - timedelta(minutes=age)).isoformat().replace("+00:00", "Z"),
                    "labels": [{"name": x} for x in ["demo-request", *labels]],
                }
                for n, age, labels in rows
            ]
        )
    )


def run(env: dict[str, str]) -> tuple[str, list[str]]:
    out, calls = run_all(env)
    return out, [c for c in calls if c.startswith("paseo run")]


def run_all(env: dict[str, str]) -> tuple[str, list[str]]:
    log = Path(env["FAKE_LOG"])
    log.write_text("")
    r = subprocess.run(["bash", "harness/agents/requests.sh"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout, log.read_text().splitlines()


def state(env: dict[str, str]) -> dict:
    return json.loads((Path(env["HOME"]) / ".demo/state/requests.json").read_text())


def test_none_waiting_starts_nothing(env: dict[str, str]) -> None:
    issues(env, (1, 999, ["triaged"]))
    out, calls = run_all(env)
    assert "0 waiting" in out and not any(c.startswith("paseo run") for c in calls)
    assert all("--label demo-request" in c for c in calls if c.startswith("gh issue list"))


def test_no_triage_prompt_means_no_request_loop(env: dict[str, str], tmp_path: Path) -> None:
    issues(env, (1, 999, ["severity:blocker"]))
    cfg = tmp_path / "harness.toml"
    cfg.write_text('[project]\nname = "demo"\n[prompts]\ndir = "no/prompts"\n')
    out, calls = run_all(env | {"HARNESS_CONFIG": str(cfg)})
    assert out == "" and calls == []


@pytest.mark.invariant
def test_batch_starts_one_agent_once(env: dict[str, str]) -> None:
    issues(env, (1, 5, []), (2, 5, []), (3, 5, ["kind:data"]), (4, 999, ["triaged"]))
    out, runs = run(env)
    assert len(runs) == 1 and "#1 #2 #3" in runs[0] and "role=planner" in runs[0] and "task=requests" in runs[0]
    assert "agents/prompts/triage.md" in runs[0]
    assert set(state(env)["handed"]) == {"1", "2", "3"}
    out, runs = run(env)  # same issues, agent idle or gone: never a second start
    assert runs == [] and "0 not handed off" in out


def test_waits_for_batch_or_age_but_blocker_goes_now(env: dict[str, str]) -> None:
    issues(env, (1, 5, []))
    assert run(env)[1] == []
    issues(env, (1, 5, []), (2, 5, ["severity:blocker"]))
    assert len(run(env)[1]) == 1
    issues(env, (5, 61, []))  # alone but older than an hour
    assert "#5" in run(env)[1][0]


@pytest.mark.invariant
def test_running_triage_agent_holds_the_next_batch(env: dict[str, str]) -> None:
    issues(env, *((n, 5, []) for n in (1, 2, 3)))
    env["FAKE_AGENTS"] = '[{"id": "a1", "status": "running", "name": "demo: requests triage"}]'
    out, runs = run(env)
    assert runs == [] and "still running" in out and "handed" in state(env) and state(env)["handed"] == {}


def test_stale_after_retry_and_director_label_listed(env: dict[str, str]) -> None:
    issues(env, *((n, 5, []) for n in (1, 2, 3)), (9, 5, ["triaged", "needs-director"]))
    run(env)
    st = Path(env["HOME"]) / ".demo/state/requests.json"
    s = state(env)
    st.write_text(json.dumps(s | {"handed": {"1": s["handed"]["1"] - 7 * 3600, "2": s["handed"]["2"]}}))
    out, runs = run(env)  # #1 untriaged 7 h after hand-off, #3 lost its marker: handed again (2 < batch, but #1 is old)
    assert len(runs) == 1 and "#1 #3" in runs[0]
    assert state(env)["stale"] == [1] and state(env)["director"] == [9]


def director_issue(env: dict[str, str], *comments: tuple[str, str, str]) -> None:
    """Issue #9 labelled needs-director with (id, author, body) comments, oldest first."""
    issues(env, (9, 5, ["triaged", "needs-director"]))
    cs = [{"id": i, "author": {"login": a}, "body": b} for i, a, b in comments]
    Path(env["FAKE_DIR"]).write_text(json.dumps([{"number": 9, "comments": cs}]))


def requeued(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith(("gh issue edit", "gh issue comment"))]


@pytest.mark.invariant
def test_owner_decide_requeues_once(env: dict[str, str]) -> None:
    director_issue(env, ("c1", "boss", "Which source?\n1. paid\n2. free"), ("c2", "boss", "/decide 2: free only"))
    out, calls = run_all(env)
    assert requeued(calls) == [
        "gh issue edit 9 --remove-label needs-director --remove-label triaged",
        "gh issue comment 9 --body re-queued for triage with the Director's decision",
    ]
    assert state(env)["decided"] == ["c2"]
    assert requeued(run_all(env)[1]) == []  # same comment next pass (labels not yet gone): never twice


@pytest.mark.invariant
def test_non_owner_or_older_decide_does_not_requeue(env: dict[str, str]) -> None:
    director_issue(env, ("c1", "boss", "Which source?\n1. paid"), ("c2", "stranger", "/decide 1"))
    assert requeued(run_all(env)[1]) == []
    assert state(env)["options"] == {"9": "Which source?"}
    assert state(env)["questions"] == {"9": "Which source? 1. paid"}  # whole comment, for ask_director.sh
    # an owner /decide followed by a newer triage question (same login) is an old answer
    director_issue(env, ("c1", "boss", "/decide 1"), ("c3", "boss", "New question: which format?"))
    assert requeued(run_all(env)[1]) == []
    assert state(env)["options"] == {"9": "New question: which format?"}
