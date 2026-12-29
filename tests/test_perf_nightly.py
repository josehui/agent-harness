"""harness/perf_nightly.py: red nights are visible, and a red streak opens exactly one issue."""

import json
from pathlib import Path

import pytest

from harness import perf_nightly as pn

LOG = (
    "x\n____ test_a ____\nE assert 1\n____ test_b[sweep] ____\n"
    "PERF-NIGHTLY: 1 failed: t.py::test_a · 1 busy-skipped: t.py::test_c\n"
)


class Gh:
    def __init__(self) -> None:
        self.runs: list[dict] = []
        self.calls: list[list[str]] = []
        self.open: list[dict] = []

    def night(self, ok: bool, concl: str = "failure") -> None:
        n = len(self.runs) + 1
        concl = "success" if ok else concl
        run = {"databaseId": n, "conclusion": concl, "status": "completed", "createdAt": f"2026-01-{n:02d}"}
        self.runs.insert(0, run | {"url": f"u/{n}", "headSha": f"{n:07d}"})

    def __call__(self, cmd: list[str]) -> str:
        self.calls.append(cmd)
        if cmd[:3] == ["gh", "run", "list"]:
            assert cmd[cmd.index("--branch") + 1] == "main"  # a dispatched branch run is not a night
            return json.dumps(self.runs)
        if cmd[:3] == ["gh", "run", "view"]:  # red: only the failed steps (ci_fix.sh); green has none
            assert cmd[-1] == ("--log" if self.runs[0]["conclusion"] == "success" else "--log-failed")
            return LOG
        if cmd[:3] == ["gh", "issue", "list"]:
            return json.dumps([{"number": i["number"], "title": i["title"]} for i in self.open])
        if cmd[:3] == ["gh", "issue", "create"]:
            self.open.append({"number": 200 + len(self.open), "title": cmd[cmd.index("--title") + 1]})
            return f"https://github.com/o/r/issues/{self.open[-1]['number']}\n"
        if cmd[:3] == ["gh", "issue", "close"]:
            self.open = [i for i in self.open if i["number"] != int(cmd[3])]
        return ""

    def n(self, verb: str) -> int:
        return sum(c[:3] == ["gh", "issue", verb] for c in self.calls)


@pytest.mark.invariant
def test_two_red_nights_open_one_issue_then_comment_then_close_on_green() -> None:
    gh, s = Gh(), {}
    gh.night(False)
    s = pn.update(s, gh)
    assert (s["status"], s["streak"], s["failed"], s["busy"]) == (
        "red",
        1,
        ["t.py::test_a"],
        ["t.py::test_c"],
    )
    assert gh.n("create") == 0  # one red night: visible, no note
    gh.night(False)
    s = pn.update(s, gh)
    assert gh.n("create") == 1 and s["issue"] == 200 and s["streak"] == 2
    s = pn.update(s, gh)  # the loop runs every few minutes: same night, nothing new
    assert gh.n("create") == 1 and gh.n("comment") == 0
    gh.night(False, "cancelled")  # the 45 min job timeout: red too, never invisible
    s = pn.update({k: v for k, v in s.items() if k != "issue"}, gh)  # state lost: finds the open issue
    assert gh.n("create") == 1 and gh.n("comment") == 1 and (s["issue"], s["streak"]) == (200, 3)
    gh.night(True)
    s = pn.update(s, gh)
    assert (s["status"], s["streak"], s["issue"]) == ("green", 0, None) and gh.n("close") == 1
    assert gh.n("create") == 1


def test_main_writes_state(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/perf-nightly.yml").write_text("name: perf\n")
    (tmp_path / ".harness.toml").write_text('[project]\nname = "demo"\n')
    monkeypatch.setattr(pn, "ROOT", tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HARNESS_CONFIG", raising=False)
    gh = Gh()
    gh.night(False)
    assert pn.main([], gh) == 0
    assert json.loads((tmp_path / "home/.demo/state/perf-nightly.json").read_text())["status"] == "red"
    assert capsys.readouterr().out.startswith("perf-nightly: red streak=1")


def test_repo_without_the_workflow_does_nothing(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pn, "ROOT", tmp_path)
    gh, state = Gh(), tmp_path / "s.json"
    assert pn.main(["--state", str(state)], gh) == 0
    assert gh.calls == [] and capsys.readouterr().out == "" and not state.exists()


def test_a_missing_run_log_still_records_the_night() -> None:
    gh = Gh()
    gh.night(False)

    def no_log(cmd: list[str]) -> str:  # `gh run view --log` on an expired log blob: exit 1
        if cmd[:3] == ["gh", "run", "view"]:
            gh.calls.append(cmd)
            raise pn.subprocess.CalledProcessError(1, cmd)
        return gh(cmd)

    s = pn.update({}, no_log)
    assert (s["status"], s["run"], s["failed"], s["unreadable"]) == ("red", 1, ["(run log unavailable)"], 1)
    n = len(gh.calls)
    assert pn.update(s, no_log)["failed"] == s["failed"]  # same night: not re-read every loop
    assert not any(c[:3] == ["gh", "run", "view"] for c in gh.calls[n:])
    gh.night(True)
    assert "unreadable" not in pn.update(s, gh)  # a readable night clears the marker
