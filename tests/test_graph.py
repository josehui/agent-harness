"""Tests for harness/graph.py and CLI subcommands."""

import io
import json
import sys
from pathlib import Path

import pytest

from harness import graph
from harness.__main__ import main as harness_main

pytestmark = pytest.mark.invariant

SAMPLE_GRAPH = {
    "milestones": ["M0", "M1"],
    "tasks": [
        {
            "id": "M0-01",
            "milestone": "M0",
            "title": "Task 1",
            "tier": "T2",
            "deps": [],
            "status": "done",
            "claimed_by": "agent-1",
            "pr": 1,
            "acceptance": ["Item 1"],
            "verify": ["make check"],
            "touches": ["src/a.py"],
            "notes": "",
        },
        {
            "id": "M0-02",
            "milestone": "M0",
            "title": "Task 2",
            "tier": "T2",
            "deps": ["M0-01"],
            "status": "todo",
            "claimed_by": None,
            "pr": None,
            "acceptance": ["Item 2"],
            "verify": ["make check"],
            "touches": ["src/b.py"],
            "notes": "",
        },
        {
            "id": "M0-03",
            "milestone": "M0",
            "title": "Task 3",
            "tier": "T1",
            "deps": ["M0-01"],
            "status": "todo",
            "claimed_by": None,
            "pr": None,
            "acceptance": ["Item 3"],
            "verify": ["make check"],
            "touches": ["src/b.py"],  # overlaps with M0-02
            "notes": "",
        },
    ],
}


@pytest.fixture
def temp_graph(tmp_path: Path) -> Path:
    p = tmp_path / "graph.json"
    p.write_text(json.dumps(SAMPLE_GRAPH, indent=2))
    return p


def test_errors_for_duplicate_ids() -> None:
    g = {
        "tasks": [
            {
                "id": "M0-01",
                "milestone": "M0",
                "title": "T2",
                "tier": "T2",
                "deps": [],
                "status": "todo",
                "acceptance": ["a"],
                "verify": ["v"],
                "touches": [],
            },
            {
                "id": "M0-01",
                "milestone": "M0",
                "title": "T2 dup",
                "tier": "T2",
                "deps": [],
                "status": "todo",
                "acceptance": ["a"],
                "verify": ["v"],
                "touches": [],
            },
        ]
    }
    errs = graph.errors_for(g)
    assert any("duplicate task ids" in e for e in errs)


def test_errors_for_cycle() -> None:
    g = {
        "tasks": [
            {
                "id": "A",
                "milestone": "M0",
                "title": "A",
                "tier": "T2",
                "deps": ["B"],
                "status": "todo",
                "acceptance": ["a"],
                "verify": ["v"],
                "touches": [],
            },
            {
                "id": "B",
                "milestone": "M0",
                "title": "B",
                "tier": "T2",
                "deps": ["A"],
                "status": "todo",
                "acceptance": ["a"],
                "verify": ["v"],
                "touches": [],
            },
        ]
    }
    errs = graph.errors_for(g)
    assert any("cycle" in e for e in errs)


def test_ready_tasks(temp_graph: Path) -> None:
    g = graph.load(temp_graph)
    ready = graph.ready(g)
    # M0-01 is done, so M0-02 and M0-03 are ready
    assert [t["id"] for t in ready] == ["M0-02", "M0-03"]

    # Filter by tier
    assert [t["id"] for t in graph.ready(g, tiers={"T2"})] == ["M0-02"]
    assert [t["id"] for t in graph.ready(g, tiers={"T1"})] == ["M0-03"]


def test_cmd_check(temp_graph: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ret = graph.main(["--graph", str(temp_graph), "check"])
    assert ret == 0
    captured = capsys.readouterr()
    assert "graph check: 3 tasks, 0 errors" in captured.out


def test_cmd_next(temp_graph: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ret = graph.main(["--graph", str(temp_graph), "next", "--json"])
    assert ret == 0
    captured = capsys.readouterr()
    # M0-02 and M0-03 overlap on src/b.py, so parallel=1 picks only M0-02
    assert json.loads(captured.out) == ["M0-02"]


def test_cmd_status_and_show(temp_graph: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ret = graph.main(["--graph", str(temp_graph), "status", "M0-02", "claimed", "--reason", "working", "--local"])
    assert ret == 0
    assert "M0-02 -> claimed" in capsys.readouterr().out

    ret = graph.main(["--graph", str(temp_graph), "show", "M0-02"])
    assert ret == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "claimed"
    assert "working" in out["notes"]

    # Resetting to todo clears claimed_by
    ret = graph.main(["--graph", str(temp_graph), "status", "M0-02", "todo", "--local"])
    assert ret == 0
    g = graph.load(temp_graph)
    assert g["tasks"][1]["claimed_by"] is None


def test_cmd_summary(temp_graph: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ret = graph.main(["--graph", str(temp_graph), "summary"])
    assert ret == 0
    out = capsys.readouterr().out
    assert "M0: 1/3 done" in out
    assert "M1: not planned" in out


def test_summary_flags_needs_human_only_when_its_deps_are_done(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    g = json.loads(json.dumps(SAMPLE_GRAPH))
    g["tasks"][1]["status"] = "needs-human"  # deps M0-01 done: an ask today
    g["tasks"][2] |= {"status": "needs-human", "deps": ["M0-02"]}  # M0-02 open: a later reminder
    p = tmp_path / "graph.json"
    p.write_text(json.dumps(g))
    assert graph.main(["--graph", str(p), "summary"]) == 0
    assert "ATTENTION M0-02\n" in capsys.readouterr().out


def test_cmd_dot(temp_graph: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ret = graph.main(["--graph", str(temp_graph), "dot"])
    assert ret == 0
    out = capsys.readouterr().out
    assert "digraph tasks" in out
    assert '"M0-01" -> "M0-02";' in out


def test_harness_cli_graph_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    ret = harness_main(["graph", "summary"])
    assert ret == 0
    out = capsys.readouterr().out
    assert "M0:" in out
    assert "done" in out


def test_harness_cli_classify_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    ret = harness_main(["classify", "--base", "HEAD", "--json"])
    assert ret == 0
    out = json.loads(capsys.readouterr().out)
    assert "lane" in out


def test_harness_cli_policy_explain_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    ret = harness_main(["policy", "explain"])
    assert ret == 0
    out = capsys.readouterr().out
    assert "director" in out
    assert "harness-guards" in out


def test_harness_cli_ci_status_subcommand(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    payload = json.dumps([{"__typename": "CheckRun", "name": "ci", "conclusion": "SUCCESS", "startedAt": "1"}])
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    ret = harness_main(["ci-status"])
    assert ret == 0
    assert capsys.readouterr().out.strip() == "green"


def test_shims_line_count() -> None:
    root = Path(__file__).resolve().parents[1]
    for script_name in ["graph.py", "merge_policy.py", "ci_status.py"]:
        p = root / "scripts" / script_name
        # The acceptance criteria specifies <= 10 lines
        total_lines = len(p.read_text().splitlines())
        assert total_lines <= 10, f"{script_name} has {total_lines} lines (> 10)"


def test_pick_who_holds_what(monkeypatch: pytest.MonkeyPatch) -> None:
    def t(tid: str, status: str, *touches: str, pr: int | None = None) -> dict:
        return {"id": tid, "status": status, "touches": list(touches), "pr": pr}

    def held(active: dict, files: list[str], *touches: str) -> dict:
        new = t("B", "todo", *touches)
        return graph.pick({"tasks": [active, new]}, [new], 1, {7: files})[1].get("B", {})

    review = t("A", "in_review", "src/a.py", "src/b.py", pr=7)
    assert held(review, ["src/b.py"], "src/a.py") == {}  # planned, but the PR does not change it
    assert held(review, ["src/new/c.py"], "src/new/") == {"A": ["src/new/c.py"]}  # changed, but not planned
    assert held(review | {"pr": 8}, ["src/b.py"], "src/a.py") == {"A": ["src/a.py"]}  # its PR is not open
    assert held(review, [f"x/{i}" for i in range(100)], "src/a.py") == {"A": ["src/a.py"]}  # gh's list is cut at 100
    assert held(review | {"status": "claimed"}, ["src/b.py"], "src/a.py") == {"A": ["src/a.py"]}  # still being built
    monkeypatch.setattr(graph.LOOP, "shared_files", ["src/api/app.py"])
    claimed = t("A", "claimed", "src/api/")
    assert held(claimed, [], "src/api/app.py") == {}  # all they share is the shared file
    assert held(claimed, [], "src/api/", "src/api/app.py") == {"A": ["src/api/"]}
