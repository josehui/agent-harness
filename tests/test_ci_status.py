"""CI gating for auto-merge. A wrong 'green' merges broken code, so every case is pinned."""

import pytest

from harness import ci_status as ci

pytestmark = pytest.mark.invariant


def run(name: str, concl: str | None, started: str, wf: str = "ci") -> dict:
    return {
        "__typename": "CheckRun",
        "name": name,
        "workflowName": wf,
        "conclusion": concl,
        "startedAt": started,
    }


def ctx(context: str, state: str, created: str = "2026-01-02T10:00:00Z") -> dict:
    return {"__typename": "StatusContext", "context": context, "state": state, "createdAt": created}


def test_superseded_cancelled_run_is_ignored() -> None:
    rollup = [run("ci", "CANCELLED", "2026-01-02T10:00:00Z"), run("ci", "SUCCESS", "2026-01-02T10:00:10Z")]
    assert ci.verdict(rollup) == "green"


def test_newer_failure_wins_over_older_success() -> None:
    rollup = [run("ci", "SUCCESS", "2026-01-02T10:00:00Z"), run("ci", "FAILURE", "2026-01-02T10:05:00Z")]
    assert ci.verdict(rollup) == "red"


def test_newer_in_progress_is_pending() -> None:
    rollup = [run("ci", "SUCCESS", "2026-01-02T10:00:00Z"), run("ci", None, "2026-01-02T10:05:00Z")]
    assert ci.verdict(rollup) == "pending"


def test_failing_status_context_not_masked_by_other_context_or_check() -> None:
    # Reviewer repro: group_by(.name) put all contexts in one null group → "green".
    rollup = [ctx("a", "FAILURE"), ctx("b", "SUCCESS"), run("ci", "SUCCESS", "2026-01-02T10:00:00Z")]
    assert ci.verdict(rollup) == "red"


def test_pending_status_context_is_pending() -> None:
    assert ci.verdict([ctx("deploy", "PENDING"), run("ci", "SUCCESS", "2026")]) == "pending"


def test_same_name_in_different_workflows_are_separate_checks() -> None:
    rollup = [
        run("test", "SUCCESS", "2026-01-02T10:00:10Z", wf="a"),
        run("test", "FAILURE", "2026-01-02T10:00:00Z", wf="b"),
    ]
    assert ci.verdict(rollup) == "red"


@pytest.mark.parametrize("concl", ["SUCCESS", "SKIPPED", "NEUTRAL"])
def test_all_passing_kinds_are_green(concl: str) -> None:
    assert ci.verdict([run("ci", "SUCCESS", "1"), run("guard", concl, "1")]) == "green"


@pytest.mark.parametrize("concl", ["FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"])
def test_red_kinds(concl: str) -> None:
    assert ci.verdict([run("ci", concl, "1")]) == "red"


def test_no_checks_is_pending_never_merge_blind() -> None:
    assert ci.verdict([]) == "pending"


def test_superseded_runs_are_green() -> None:
    rollup = [
        run("ci", "CANCELLED", "2026-01-02T10:00:00Z"),
        run("ci", "SUCCESS", "2026-01-02T10:02:00Z"),
        run("pr-guards", "CANCELLED", "2026-01-02T10:00:00Z"),
        run("pr-guards", "SUCCESS", "2026-01-02T10:02:00Z"),
        run("main-guard", "SKIPPED", "2026-01-02T10:01:00Z"),
        {
            "__typename": "CheckRun",
            "name": "Third-party check",
            "conclusion": "SUCCESS",
            "startedAt": "2026",
        },
    ]
    assert ci.verdict(rollup) == "green"


def test_queued_rerun_without_timestamp_is_newest_so_pending() -> None:
    # a re-run that hasn't started has no startedAt; it must not lose to
    # the older SUCCESS (that would merge before the re-run finishes).
    queued = {"__typename": "CheckRun", "name": "ci", "workflowName": "ci", "conclusion": None}
    assert ci.verdict([run("ci", "SUCCESS", "2026-01-02T10:00:00Z"), queued]) == "pending"


def test_skipped_rerun_never_hides_the_real_result() -> None:
    """Label events skip the full `ci` job (ci.yml `if`); the earlier real run must still decide."""
    fail_then_skip = [
        run("ci", "FAILURE", "2026-01-06T10:00:00Z"),
        run("ci", "SKIPPED", "2026-01-06T10:05:00Z"),
    ]
    assert ci.verdict(fail_then_skip) == "red"
    ok_then_skip = [
        run("ci", "SUCCESS", "2026-01-06T10:00:00Z"),
        run("ci", "SKIPPED", "2026-01-06T10:05:00Z"),
    ]
    assert ci.verdict(ok_then_skip) == "green"
    running_then_skip = [
        run("ci", None, "2026-01-06T10:00:00Z"),
        run("ci", "SKIPPED", "2026-01-06T10:05:00Z"),
    ]
    assert ci.verdict(running_then_skip) == "pending"
    skip_then_fail = [
        run("ci", "SKIPPED", "2026-01-06T10:00:00Z"),
        run("ci", "FAILURE", "2026-01-06T10:05:00Z"),
    ]
    assert ci.verdict(skip_then_fail) == "red"
    assert ci.verdict([run("ci", "SKIPPED", "2026-01-06T10:00:00Z")]) == "green"  # e.g. graph-only main push


def test_skipped_rerun_replaces_superseded_cancelled() -> None:
    """run 1 cancelled by run 2 (concurrency); run 2 skipped `graph-only` by design."""
    rollup = [
        run("ci", "CANCELLED", "2026-01-18T10:00:00Z"),
        run("pr-guards", "CANCELLED", "2026-01-18T10:00:00Z"),
        run("graph-only", "CANCELLED", "2026-01-18T10:00:00Z"),
        run("ci", "SUCCESS", "2026-01-18T10:01:00Z"),
        run("pr-guards", "SUCCESS", "2026-01-18T10:01:00Z"),
        run("graph-only", "SKIPPED", "2026-01-18T10:01:00Z"),
    ]
    assert ci.verdict(rollup) == "green"
    assert ci.verdict(rollup[::-1]) == "green"
    # A newer CANCELLED after a SKIPPED is still the newest result.
    skip_then_cancel = [
        run("ci", "SKIPPED", "2026-01-18T15:00:00Z"),
        run("ci", "CANCELLED", "2026-01-18T16:00:00Z"),
    ]
    assert ci.verdict(skip_then_cancel) == "red"
