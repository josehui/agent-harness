"""The merge policy must never let risky changes auto-merge. These tests pin that."""

import json
from pathlib import Path

import pytest
from demo_repo import POLICY as POLICY_FILE

from harness import policy as mp

pytestmark = pytest.mark.usefixtures("demo")
POLICY = mp.load_policy(
    POLICY_FILE, switch=Path("/nonexistent"), relax=Path("/nonexistent")
)  # git floor, not this host's switches


# The real policy may carry a temporary Director exception (relaxed_lane/relaxed_until). These tests pin the
# standing rules, so they classify as of a time after any such window.
_POLICY_STANDING = {
    **POLICY,
    "rule": [{k: v for k, v in r.items() if k not in ("relaxed_lane", "relaxed_until")} for r in POLICY["rule"]],
}


def lane(files: list[tuple[str, int, int]], labels: tuple[str, ...] = (), branch: str = "") -> str:
    res = mp.classify([mp.FileStat(p, a, d) for p, a, d in files], list(labels), branch, _POLICY_STANDING)
    return mp.effective_lane(res)


# --- low risk lands automatically ---------------------------------------------------
def test_docs_only_is_auto() -> None:
    assert lane([("docs/DESIGN.md", 20, 5), ("README.md", 3, 1)]) == "auto"


def test_new_tests_only_is_auto() -> None:
    assert lane([("tests/unit/test_x.py", 80, 0)]) == "auto"


def test_review_and_progress_files_are_auto_and_ignored_for_size() -> None:
    assert lane([("work/reviews/M0-03.md", 400, 0), ("work/PROGRESS.md", 6, 0)]) == "auto"


# --- normal code needs the reviewer -------------------------------------------------
def test_product_code_needs_reviewer() -> None:
    assert lane([("src/demo/cli/main.py", 50, 2)]) == "agent"


def test_large_docs_pr_is_not_auto() -> None:
    assert lane([("docs/DESIGN.md", 200, 0)]) == "agent"


def test_mixed_takes_strictest() -> None:
    assert lane([("docs/x.md", 5, 0), ("src/demo/cli/main.py", 5, 0)]) == "agent"


# --- never automatic ----------------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        "src/demo/billing/limits.py",
        "src/demo/payouts/transfer.py",
        "config/limits.toml",
        "config/merge_policy.toml",
        "scripts/merge_policy.py",
        ".github/workflows/ci.yml",
        "AGENTS.md",
        "deploy/compose.yml",
        "src/demo/engine/totals.py",
    ],
)
def test_guarded_paths_are_director(path: str) -> None:
    assert lane([(path, 1, 0)]) == "director"


def test_large_code_pr_stays_agent_when_agent_max_lines_omitted() -> None:
    # Size alone does not bump to director lane unless configured
    assert lane([("src/demo/cli/big.py", 700, 0)]) == "agent"


def test_custom_policy_agent_max_lines_bumps_to_director() -> None:
    import copy

    pol = copy.deepcopy(POLICY)
    pol["size"]["agent_max_lines"] = 500
    res = mp.classify([mp.FileStat("src/demo/cli/big.py", 700, 0)], [], "", pol)
    assert mp.effective_lane(res) == "director"


def test_deleting_tests_is_director() -> None:
    assert lane([("tests/unit/test_x.py", 0, 40), ("src/demo/cli/main.py", 1, 1)]) == "director"


@pytest.mark.parametrize("label", ["tier:T0", "do-not-merge", "needs-human", "plan"])
def test_force_labels_are_director(label: str) -> None:
    assert lane([("docs/x.md", 1, 0)], labels=(label,)) == "director"


def test_t0_task_branch_is_director_even_for_docs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    g = {"tasks": [{"id": "M4-07", "tier": "T0"}]}
    p = tmp_path / "graph.json"
    p.write_text(json.dumps(g))
    monkeypatch.setattr(mp, "GRAPH", p)
    assert lane([("docs/x.md", 1, 0)], branch="t/M4-07-refunds") == "director"


# --- Director's fast-lane override ---------------------------------------------------
@pytest.mark.parametrize("tier", ["T1", "T2", "T3"])
def test_only_t0_tasks_force_director(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str) -> None:
    """T0 = most critical. T1-T3 tasks follow their diff's lane (no Director gate)."""
    p = tmp_path / "graph.json"
    p.write_text(json.dumps({"tasks": [{"id": "M1-99", "tier": tier}]}))
    monkeypatch.setattr(mp, "GRAPH", p)
    assert lane([("src/demo/cli/main.py", 5, 0)], branch="t/M1-99-x") == "agent"
    assert lane([("src/demo/cli/main.py", 5, 0)], labels=(f"tier:{tier}",)) == "agent"


def test_fast_lane_skips_review_for_normal_code() -> None:
    assert lane([("src/demo/cli/main.py", 50, 2)], labels=("fast-lane",)) == "auto"


def test_fast_lane_cannot_unlock_guarded_paths() -> None:
    assert lane([("src/demo/billing/limits.py", 1, 0)], labels=("fast-lane",)) == "director"
    assert lane([(".github/workflows/ci.yml", 1, 0)], labels=("fast-lane",)) == "director"


def test_fast_lane_cannot_unlock_oversized_when_configured() -> None:
    import copy

    pol = copy.deepcopy(POLICY)
    pol["size"]["agent_max_lines"] = 500
    res = mp.classify([mp.FileStat("src/demo/cli/big.py", 700, 0)], ["fast-lane"], "", pol)
    assert mp.effective_lane(res) == "director"


def test_fast_lane_cannot_unlock_t0_label_or_test_deletion() -> None:
    assert lane([("src/demo/cli/main.py", 5, 0)], labels=("fast-lane", "tier:T0")) == "director"
    assert lane([("tests/unit/test_x.py", 0, 40)], labels=("fast-lane",)) == "director"


def test_fast_lane_without_label_does_nothing() -> None:
    assert lane([("src/demo/cli/main.py", 5, 0)], labels=("tier:T2",)) == "agent"


def test_policy_file_protects_itself() -> None:
    names = {r["name"] for r in POLICY["rule"] if "config/merge_policy.toml" in r["paths"]}
    assert names and all(r["lane"] == "director" for r in POLICY["rule"] if r["name"] in names)


def test_task_tier_matches_non_milestone_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Harness tasks and other projects' prefixes must resolve, not only M<n>-NN.
    p = tmp_path / "graph.json"
    p.write_text(json.dumps({"tasks": [{"id": "H-01", "tier": "T0"}, {"id": "WEB2-07", "tier": "T1"}]}))
    monkeypatch.setattr(mp, "GRAPH", p)
    assert mp.task_tier("t/H-01-dashboard") == ("H-01", "T0")
    assert mp.task_tier("t/WEB2-07-login") == ("WEB2-07", "T1")
    assert mp.task_tier("fix/something") == (None, None)
    # Paseo worktree folder name pushed as the branch: same task, so the T0 gate still applies
    assert mp.task_tier("t-h-01-dashboard") == ("H-01", "T0")
    assert mp.task_tier("t-web2-07-login") == ("WEB2-07", "T1")


def test_limits_example_template_does_not_trigger_irreversible() -> None:
    assert lane([("config/limits.example.toml", 20, 0)]) == "agent"


def test_director_tiers_switch_only_adds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Runtime switch (~/.demo/state/director-tiers) adds tiers to the git floor; it can never remove T0."""
    sw = tmp_path / "director-tiers"
    sw.write_text("T1, bogus\n")
    pol = mp.load_policy(switch=sw)
    assert set(pol["guards"]["task_tier_director"]) == set(POLICY["guards"]["task_tier_director"]) | {"T1"}
    assert "tier:T1" in pol["guards"]["force_director_labels"]
    p = tmp_path / "graph.json"
    p.write_text(json.dumps({"tasks": [{"id": "M2-01", "tier": "T1"}, {"id": "M2-02", "tier": "T0"}]}))
    monkeypatch.setattr(mp, "GRAPH", p)
    res = mp.classify([mp.FileStat("src/demo/cli/main.py", 5, 0)], [], "t/M2-01-x", pol)
    assert res.lane == "director"
    sw.write_text("")  # an empty (or deleted) switch can't lower the floor
    res = mp.classify([mp.FileStat("src/demo/cli/main.py", 5, 0)], [], "t/M2-02-x", mp.load_policy(switch=sw))
    assert res.lane == "director"
    assert (
        mp.load_policy(switch=tmp_path / "missing")["guards"]["task_tier_director"]
        == POLICY["guards"]["task_tier_director"]
    )


def test_temporary_relaxation_expires_by_itself() -> None:
    """A Director exception (relaxed_lane until a time) applies only before its deadline."""
    from datetime import UTC, datetime

    pol = {
        "default": {"lane": "agent"},
        "rule": [
            {
                "name": "eng",
                "lane": "director",
                "paths": ["src/demo/engine/**"],
                "relaxed_lane": "agent",
                "relaxed_until": "2026-01-02T12:00:00Z",
            }
        ],
    }
    before, after = datetime(2026, 1, 2, 11, 45, tzinfo=UTC), datetime(2026, 1, 2, 12, 1, tzinfo=UTC)
    assert mp.rule_for("src/demo/engine/rules.py", pol, before) == ("agent", "eng")
    assert mp.rule_for("src/demo/engine/rules.py", pol, after) == ("director", "eng")
    pol["rule"][0].pop("relaxed_until")
    assert mp.rule_for("src/demo/engine/rules.py", pol, before) == (
        "director",
        "eng",
    )  # no deadline → no relaxation


def test_relaxation_cannot_unlock_other_guards() -> None:
    """The window only relaxes the engine path rule; T0, guard labels and harness paths stay director."""
    assert lane([("src/demo/cli/main.py", 5, 0)], labels=("tier:T0",)) == "director"
    assert lane([("config/merge_policy.toml", 1, 0)]) == "director"


@pytest.mark.parametrize(
    ("path", "labels", "branch", "why"),
    [
        ("config/merge_policy.toml", [], "", []),
        ("src/demo/billing/limits.py", [], "", ["irreversible"]),
        ("docs/x.md", ["tier:T0"], "", ["tier:T0"]),
        ("docs/x.md", ["needs-human"], "", ["needs-human"]),
        ("docs/x.md", [], "t/M4-07-refunds", ["T0"]),
    ],
)
def test_what_the_label_never_merges(tmp_path: Path, path: str, labels: list[str], branch: str, why: list[str]) -> None:
    g = tmp_path / "graph.json"
    g.write_text(json.dumps({"tasks": [{"id": "M4-07", "tier": "T0"}]}))
    res = mp.classify([mp.FileStat(path, 1, 0)], labels, branch, POLICY, graph_path=g)
    assert res.lane == "director" and res.by_hand == why


def test_a_person_merges_it_whichever_rule_decided_the_lane() -> None:
    """`harness-guards` comes first and covers the deploy workflow too: the tie must not hide `irreversible`."""
    rule = {"name": "irreversible", "lane": "director", "paths": [".github/workflows/deploy.yml"]}
    pol = {**POLICY, "rule": [*POLICY["rule"], rule]}
    res = mp.classify([mp.FileStat(".github/workflows/deploy.yml", 1, 0)], [], "", pol)
    assert res.rules_hit == {"harness-guards"} and res.by_hand == ["irreversible"]


# --- runtime "relax Director lane" switch (~/.demo/state/director-relax.json, dashboard) ---------------
def _relax(tmp_path: Path, hours: float, scope: list[str]) -> dict:
    from datetime import UTC, datetime, timedelta

    sw = tmp_path / "director-relax.json"
    until = (datetime.now(UTC) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sw.write_text(json.dumps({"until": until, "scope": scope, "set_at": "x", "set_by": "dashboard"}))
    pol = mp.load_policy(switch=Path("/nonexistent"), relax=sw)
    return {**pol, "rule": _POLICY_STANDING["rule"]}  # standing rules: no git-side relaxed_until


ALL = ["engine", "data-rules", "plan", "irreversible", "harness-guards"]


def _rlane(pol: dict, path: str, labels: tuple[str, ...] = (), branch: str = "") -> tuple[str, list[str]]:
    res = mp.classify([mp.FileStat(path, 5, 0)], list(labels), branch, pol)
    return mp.effective_lane(res), res.relaxed


def test_relax_absent_or_expired_is_floor(tmp_path: Path) -> None:
    assert "director_relax" not in mp.load_policy(relax=tmp_path / "missing.json")
    for hours in (-1, 73):  # expired, or longer than the 72 h cap (hand-written): ignored, not clipped
        pol = _relax(tmp_path, hours, ALL)
        assert "director_relax" not in pol
        assert _rlane(pol, "src/demo/engine/totals.py") == ("director", [])
    (tmp_path / "director-relax.json").write_text("{not json")
    assert "director_relax" not in mp.load_policy(relax=tmp_path / "director-relax.json")


def test_relax_active_scoped_rules_become_agent(tmp_path: Path) -> None:
    pol = _relax(tmp_path, 2, ["engine", "plan"])
    assert _rlane(pol, "src/demo/engine/totals.py") == ("agent", ["engine"])
    assert _rlane(pol, "src/demo/cli/main.py", labels=("plan",)) == ("agent", ["label plan"])
    assert _rlane(pol, "src/demo/data/x/schema.py") == ("director", [])  # not in scope
    assert _rlane(pol, "src/demo/engine/totals.py", labels=("fast-lane",)) == (
        "agent",
        ["engine"],
    )  # needs APPROVE
    assert _rlane(pol, "docs/x.md") == ("auto", [])


@pytest.mark.parametrize(
    "path,labels,branch",
    [
        ("src/demo/billing/limits.py", (), ""),  # irreversible
        ("config/merge_policy.toml", (), ""),  # harness-guards
        ("harness/agents/automerge.sh", (), ""),
        ("src/demo/engine/totals.py", ("tier:T0",), ""),
        ("src/demo/engine/totals.py", ("needs-human",), ""),
        ("src/demo/engine/totals.py", (), "t/M2-02-x"),  # T0 task
    ],
)
def test_relax_never_lifts_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, labels: tuple, branch: str
) -> None:
    g = tmp_path / "graph.json"
    g.write_text(json.dumps({"tasks": [{"id": "M2-02", "tier": "T0"}]}))
    monkeypatch.setattr(mp, "GRAPH", g)
    pol = _relax(tmp_path, 2, [*ALL, "tier:T0", "needs-human"])  # listed in the file: still refused
    assert pol["director_relax"]["scope"] == [
        "data-rules",
        "engine",
        "needs-human",
        "plan",
        "tier:T0",
    ]
    assert _rlane(pol, path, labels, branch) == ("director", [])


def test_relax_tick_logs_once_and_removes_expired(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    sw = tmp_path / "director-relax.json"
    now = datetime.now(UTC)
    assert mp.relax_tick(sw, now) == ""
    _relax(tmp_path, 2, ["engine"])
    assert mp.relax_tick(sw, now).startswith("director relax: ON until")
    assert mp.relax_tick(sw, now) == ""  # once
    assert "expired" in mp.relax_tick(sw, now + timedelta(hours=3)) and not sw.exists()
    _relax(tmp_path, 2, ["engine"])
    mp.relax_tick(sw, now)
    sw.unlink()  # dashboard "restore now"
    assert "restored" in mp.relax_tick(sw, now)


# --- plan PRs: agent lane when they only add T2/T3 tasks ----------------------------------------
def _task(tid: str, tier: str = "T2", touches: tuple[str, ...] = ("src/demo/cli/x.py",)) -> dict:
    return {
        "id": tid,
        "tier": tier,
        "deps": [],
        "acceptance": ["a"],
        "verify": ["v"],
        "touches": list(touches),
    }


OLD = {"A-1": _task("A-1", "T1")}
GRAPH_FILE = [("work/graph.json", 30, 0)]


def _plan_lane(new: dict, old: dict = OLD) -> tuple[str, list[str]]:
    files = [mp.FileStat(p, a, d) for p, a, d in GRAPH_FILE]
    res = mp.classify(files, ["plan"], "plan/requests-1", _POLICY_STANDING, plan=(old, new))
    return mp.effective_lane(res), res.reasons


def test_plan_adding_only_t2_t3_is_agent() -> None:
    lane_, why = _plan_lane(OLD | {"B-1": _task("B-1"), "B-2": _task("B-2", "T3", ("docs/x.md", "tests/"))})
    assert lane_ == "agent", why


B1 = _task("B-1")


@pytest.mark.parametrize(
    "head",  # the whole graph at the PR head
    [
        OLD | {"B-1": _task("B-1", "T1")},  # T1 added
        OLD | {"B-1": _task("B-1", "T0")},  # T0 added
        OLD | {"B-1": _task("B-1", touches=("src/demo/engine/totals.py",))},  # director-lane path
        OLD | {"B-1": _task("B-1", touches=("harness/",))},  # a dir holding harness-guards files
        OLD | {"B-1": _task("B-1", touches=("src/demo/",))},  # a dir holding billing/ payouts/
        {"A-1": _task("A-1", "T2"), "B-1": B1},  # existing task's tier lowered
        {"A-1": OLD["A-1"] | {"deps": ["B-1"]}, "B-1": B1},  # existing task's deps
        {"A-1": OLD["A-1"] | {"acceptance": ["looser"]}, "B-1": B1},  # existing task's acceptance
        {"B-1": B1},  # A-1 deleted
        dict(OLD),  # adds nothing
    ],
)
def test_plan_with_t0_t1_or_protected_edit_is_director(head: dict) -> None:
    assert _plan_lane(head)[0] == "director"


def test_plan_unread_graph_or_other_guard_stays_director() -> None:
    files = [mp.FileStat("work/graph.json", 30, 0)]
    assert mp.classify(files, ["plan"], "", _POLICY_STANDING).lane == "director"  # diff not read
    res = mp.classify(files, ["plan", "needs-human"], "", _POLICY_STANDING, plan=(OLD, OLD | {"B-1": B1}))
    assert res.lane == "director"  # the plan exemption lifts only `plan`
    off = {**_POLICY_STANDING, "guards": {**_POLICY_STANDING["guards"], "plan_agent_tiers": []}}
    assert mp.classify(files, ["plan"], "", off, plan=(OLD, OLD | {"B-1": B1})).lane == "director"


def test_plan_graphs_reads_merge_base_vs_head(tmp_path: Path) -> None:
    import os
    import subprocess

    ident = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }

    def git(*a: str) -> None:
        subprocess.run(["git", *a], cwd=tmp_path, env=os.environ | ident, capture_output=True, check=True)

    gp = tmp_path / "work/graph.json"
    gp.parent.mkdir()

    def commit(tasks: list[dict]) -> None:
        gp.write_text(json.dumps({"tasks": tasks}))
        git("add", "-A")
        git("commit", "-qm", "x")

    git("init", "-q", "-b", "main")
    commit([OLD["A-1"]])
    git("checkout", "-qb", "plan/x")
    commit([OLD["A-1"], _task("B-1")])
    git("checkout", "-q", "main")
    commit([OLD["A-1"], _task("M-9", "T0")])  # main moved on: not this PR's addition
    old, new = mp.plan_graphs(["plan"], _POLICY_STANDING, "main", "plan/x", cwd=tmp_path)  # type: ignore[misc]
    assert set(old) == {"A-1"} and set(new) == {"A-1", "B-1"} and mp.plan_blockers(old, new, _POLICY_STANDING) == []
    assert mp.plan_graphs(["plan"], _POLICY_STANDING, "main", "nope", cwd=tmp_path) is None
    assert mp.plan_graphs([], _POLICY_STANDING, "main", "plan/x", cwd=tmp_path) is None
