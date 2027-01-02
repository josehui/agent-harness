"""harness dash: state assembly from fixtures (no network), SSE change detection, error capture."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from demo_repo import policy_without_hosts

from harness import dash, policy
from harness.dash import asks


@pytest.fixture(autouse=True)
def _policy_without_hosts(demo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The repo policy minus its [[agents.host]] tables: these tests fake the one local `paseo ls`
    (host polling runs the real CLI; covered in test_hosts.py).
    `max_rounds` pinned to 3 to match the PR #8 fixture (live value is a Director tunable)."""
    p = tmp_path / "policy.toml"
    p.write_text(re.sub(r"(?m)^max_rounds = \d+", "max_rounds = 3", policy_without_hosts()))
    monkeypatch.setattr(policy, "POLICY", p)


GRAPH = {
    "version": 1,
    "milestones": ["M0", "H"],
    "tasks": [
        {
            "id": "M0-01",
            "milestone": "M0",
            "title": "a",
            "tier": "T2",
            "deps": [],
            "status": "done",
            "claimed_by": "b-1",
            "pr": 1,
            "acceptance": ["x"],
            "verify": ["make check"],
            "touches": ["src/a.py"],
        },
        {
            "id": "H-01",
            "milestone": "H",
            "title": "b",
            "tier": "T1",
            "deps": ["M0-01"],
            "status": "needs-human",
            "claimed_by": None,
            "pr": None,
            "acceptance": ["y"],
            "verify": ["make check"],
            "touches": [],
            "notes": "3 review rounds",
        },
    ],
}


def pr(number: int, branch: str, path: str, comments: list[str]) -> dict:
    return {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "headRefName": branch,
        "labels": [],
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "files": [{"path": path, "additions": 5, "deletions": 0}],
        "commits": [{"committedDate": "2026-01-03T07:00:00Z"}],
        "author": {"login": "owner"},
        "comments": [{"body": b, "author": {"login": "owner"}, "createdAt": "2026-01-03T08:00:00Z"} for b in comments],
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "ci",
                "workflowName": "ci",
                "conclusion": "SUCCESS",
                "startedAt": "2026-01-03T07:01:00Z",
            }
        ],
    }


PRS = [
    pr(7, "t/M0-01-a", "config/merge_policy.toml", ["APPROVE looks good"]) | {"labels": [{"name": "needs-director"}]},
    pr(8, "t/H-01-b", "docs/x.md", ["CHANGES: a", "CHANGES: b", "CHANGES: c"]),
]
RELAXED_MERGED: list[dict] = []  # `gh pr list --state merged --label merged-relaxed`
AGENTS = [
    {
        "id": "u1",
        "shortId": "u1",
        "name": "demo: H-01 build",
        "status": "running",
        "provider": "p",
        "created": "now",
    },
    {"id": "u2", "shortId": "u2", "name": "demo: review PR #8", "status": "idle", "provider": "p"},
    {"id": "u3", "shortId": "u3", "name": "other: M0-01 build", "status": "running", "provider": "p"},
]


def canned(cmd: list[str]) -> str:
    if cmd[:3] == ["gh", "pr", "list"]:
        if "merged-relaxed" in cmd:
            return json.dumps(RELAXED_MERGED)
        assert "commits" not in cmd[cmd.index("--json") + 1]  # 30 GraphQL points a poll
        return json.dumps([{k: v for k, v in p.items() if k != "commits"} for p in PRS])
    if cmd[:3] == ["gh", "api", "graphql"]:
        nodes = [{"number": p["number"], "commits": {"nodes": [{"commit": p["commits"][-1]}]}} for p in PRS]
        return json.dumps({"data": {"repository": {"pullRequests": {"nodes": nodes}}}})
    if cmd[:2] == ["paseo", "ls"]:
        return json.dumps(AGENTS)
    if cmd[:3] == ["paseo", "provider", "models"]:
        return json.dumps([{"id": "router/model-d", "thinkingOptionIds": ["low", "high"]}])
    if cmd[:3] == ["gh", "run", "list"]:
        assert cmd[cmd.index("--workflow") + 1] == "ci.yml"  # check.workflow, not whatever ran last
        return json.dumps([{"conclusion": "success", "status": "completed", "url": "u"}])
    if cmd[:3] == ["gh", "repo", "view"]:
        return "https://github.com/o/r\n"
    raise AssertionError(cmd)


def collect(tmp_path: Path, runner=canned, perf: dict | None = None) -> dict:
    gp = tmp_path / "graph.json"
    gp.write_text(json.dumps(GRAPH))
    log = tmp_path / "loop.log"
    log.write_text("\n".join(f"line {i}" for i in range(50)))
    pp = tmp_path / "perf-nightly.json"
    if perf is not None:
        pp.write_text(json.dumps(perf))
    dash._CATALOG.clear()  # in-process 10-min cache would leak between tests
    return dash.collect(
        runner=runner,
        log_path=log,
        graph_path=gp,
        perf_path=pp,
        launch_path=tmp_path / "launch-failures.json",
        requests_path=tmp_path / "requests.json",
        untested_path=tmp_path / "main-untested",  # the host's real mark would leak in
        stall_dir=tmp_path,
    )


def test_state_assembly(tmp_path: Path) -> None:
    s = collect(tmp_path)
    assert s["errors"] == {}
    assert s["model_catalog"]["omp"] == [{"id": "omp/router/model-d", "thinking": ["low", "high"]}]
    assert s["project"] == "demo" and s["repo_url"].startswith("https://github.com/")
    assert [t["id"] for t in s["tasks"]] == ["M0-01", "H-01"]
    assert s["tasks"][1]["deps"] == ["M0-01"] and s["tasks"][0]["pr"] == 1
    assert set(s["tasks"][1]) == set(dash.TASK_LIST_FIELDS)  # acceptance/notes/… only via /api/task/<id>
    m0, h = s["milestones"]
    assert (m0["id"], m0["done"], m0["total"], h["needs-human"]) == ("M0", 1, 1, 1)
    p7, p8 = s["prs"]
    assert (p7["lane"], p7["ci"], p7["review"], p7["task"]) == (
        "director",
        "green",
        "APPROVE looks good",
        "M0-01",
    )
    assert (p8["review"], p8["round"]) == ("CHANGES: c", 3)
    assert [a["id"] for a in s["agents"]] == ["u1", "u2"]  # other project filtered out
    assert (s["agents"][0]["role"], s["agents"][0]["task"]) == ("builder", "H-01")
    assert s["agents"][1]["role"] == "reviewer"
    assert len(s["loop_log"]) == 30 and s["loop_log"][-1] == "line 49"
    assert s["main_ci"]["conclusion"] == "success"
    assert {"freeze", "automerge_hours", "in_hours", "budgets"} <= s["policy"].keys()
    kinds = {(n["kind"], n.get("pr") or n.get("task")) for n in s["needs_you"]}
    assert kinds == {("merge", 7), ("needs-human", "H-01"), ("rounds", 8)}  # 7: labelled needs-director


def test_perf_nightly_shown_and_two_red_nights_need_you(tmp_path: Path) -> None:
    assert collect(tmp_path)["perf_nightly"] is None  # no state file yet
    red = {"status": "red", "streak": 1, "failed": ["test_a"], "url": "u", "issue": None}
    s = collect(tmp_path, perf=red)
    assert s["perf_nightly"]["failed"] == ["test_a"]
    assert all(n["kind"] != "perf-nightly" for n in s["needs_you"])  # one red night: visible, not a note
    s = collect(tmp_path, perf=red | {"streak": 2, "issue": 206})
    (n,) = [n for n in s["needs_you"] if n["kind"] == "perf-nightly"]
    assert n["issue"] == 206 and "red 2 nights: test_a" in n["why"]


def test_stale_and_director_requests_need_you(tmp_path: Path) -> None:
    req = {"waiting": [4, 5, 6], "stale": [4], "director": [9], "options": {"9": "Paid or free source?"}}
    (tmp_path / "requests.json").write_text(json.dumps(req))
    s = collect(tmp_path)
    assert [(n["kind"], n["issue"]) for n in s["needs_you"] if n["kind"] == "request"] == [
        ("request", 4),
        ("request", 9),
    ]
    (d,) = [n for n in s["needs_you"] if n.get("issue") == 9]
    assert "Paid or free source?" in d["why"] and "/decide <n>: note" in d["why"]


def test_needs_human_waits_for_its_deps(tmp_path: Path) -> None:
    later = GRAPH["tasks"][1] | {"id": "P2-01", "deps": ["H-01"]}  # H-01 is not done
    gp = tmp_path / "graph.json"
    gp.write_text(json.dumps(GRAPH | {"tasks": [*GRAPH["tasks"], later]}))
    s = dash.collect(runner=canned, log_path=tmp_path / "none.log", graph_path=gp)
    assert {n.get("task") for n in s["needs_you"]} >= {"H-01"}
    assert all(n.get("task") != "P2-01" for n in s["needs_you"])


@pytest.mark.parametrize(
    ("notes", "ask", "parked"),
    [
        ("old | needs-human: key? | blocked: parked: until M1", None, "until M1"),
        ("needs-human: parked: until M1", None, "until M1"),
        ("parked: until M1", None, "until M1"),
        ("parked: until M1 | needs-human: which key?", ("Answer", "which key?"), None),  # the newest note decides
        ("needs-human: key? | Director 2026-01-01: later", None, "Director 2026-01-01: later"),
        ("Director 2026-01-01: later | blocked: no key", ("Answer", "no key"), None),
        ("why it exists | blocked: Built. Director: run steps 1-3", ("Do", "run steps 1-3 (Built.)"), None),
        ("needs-human: not parked: asks", ("Answer", "not parked: asks"), None),
        ("", ("Answer", "blocked"), None),
        ("blocked: key? | todo: Director 2026-01-01: use a | b", None, "Director 2026-01-01: use a | b"),
        # a question that cites an earlier decision, or a decision that leaves a step to the Director, is asked
        (
            "needs-human: provider A from Director 2026-01-01 needs a paid key. Director: buy the key",
            ("Do", "buy the key (provider A from Director 2026-01-01 needs a paid key.)"),
            None,
        ),
        (
            "blocked: the Director 2026-01-01 choice does not work, which one now?",
            ("Answer", "the Director 2026-01-01 choice does not work, which one now?"),
            None,
        ),
        (
            "blocked: Director 2026-01-01 choice fails, which one now?",
            ("Answer", "Director 2026-01-01 choice fails, which one now?"),
            None,
        ),
        (
            "blocked: Director 2026-01-01: go. Director: buy the key",
            ("Do", "buy the key (Director 2026-01-01: go.)"),
            None,
        ),
    ],
)
def test_newest_note_asks_or_parks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notes: str, ask: tuple[str, str] | None, parked: str | None
) -> None:
    t = GRAPH["tasks"][1] | {"status": "blocked", "notes": notes}
    monkeypatch.setitem(GRAPH, "tasks", [GRAPH["tasks"][0], t])
    s = collect(tmp_path)
    assert [(n["do"], n["why"]) for n in s["needs_you"] if n.get("task") == "H-01"] == ([ask] if ask else [])
    assert s["parked"] == ([{"task": "H-01", "why": parked}] if parked else [])
    # its PR at the round limit is the same wait
    assert [n["pr"] for n in s["needs_you"] if n["kind"] == "rounds"] == ([] if parked else [8])


@pytest.mark.parametrize(
    ("head", "at", "body", "listed"),
    [
        ("new", "2026-01-03T08:00:00Z", "APPROVE ok", True),
        ("old", "2026-01-03T08:00:00Z", "APPROVE ok", False),  # pushed since: not approved, whatever the label says
        ("new", "2026-01-03T07:30:00Z", "APPROVE ok", False),  # recorded for an earlier APPROVE
        ("new", "2026-01-03T08:00:00Z", "CHANGES: x", False),
    ],
)
def test_approve_the_loop_carried_over_a_rebase_still_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, at: str, body: str, listed: bool
) -> None:
    p = pr(7, "t/M0-01-a", "config/merge_policy.toml", [body]) | {"labels": [{"name": "needs-director"}]}
    p |= {"headRefOid": "new", "commits": [{"committedDate": "2026-01-03T09:00:00Z"}]}
    monkeypatch.setattr(sys.modules[__name__], "PRS", [p])
    (tmp_path / "approved").mkdir()
    (tmp_path / "approved" / "7").write_text(f"{head}\t{at}\n")
    s = collect(tmp_path)
    assert [n["do"] for n in s["needs_you"] if n.get("pr") == 7] == (["Merge"] if listed else [])
    assert (s["prs"][0]["merge_block"] is None) == listed and s["throughput"]["on_director"] == listed


def test_do_not_merge_pr_shows_that_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held = PRS[0] | {"labels": [{"name": "needs-director"}, {"name": "do-not-merge"}]}
    monkeypatch.setattr(sys.modules[__name__], "PRS", [held])
    s = collect(tmp_path)
    (n,) = [n for n in s["needs_you"] if n.get("pr") == 7]
    assert n["do"] == "Release or close" and n["why"].startswith("do-not-merge")
    assert s["prs"][0]["merge_block"] == "do-not-merge"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_needs_panel_folds_parked_and_relaxed() -> None:
    page = dash.INDEX.read_text()
    fn = page.split("// needsHtml:begin")[1].split("// needsHtml:end")[0].split("\n", 1)[1]
    esc = page.split("const esc = ")[1].split(";\n")[0]

    def html(**st: list[dict]) -> str:
        js = f"const esc = {esc};\nconst prLink = (n) => `#${{n}}`;\n{fn}\n"
        js += f"process.stdout.write(needsHtml({json.dumps({'needs_you': [], **st})}));"
        return subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout

    assert html() == "nothing"
    out = html(
        needs_you=[{"kind": "merge", "pr": 7, "do": "Merge", "why": "CI <green>"}],
        parked=[{"task": "M1-04", "why": "until M1-02"}],
        relaxed_merged=[{"number": 5, "title": "a"}, {"number": 6, "title": "b"}],
    )
    assert "<b>Merge</b> #7 — CI &lt;green&gt;" in out
    assert "<summary>Parked (1)</summary>" in out and "until M1-02" in out
    assert out.count("2 PRs merged while relaxed") == 1 and "#5 a" in out and "clear all" in out


def test_ready_task_of_a_tier_the_loop_never_starts_needs_you(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def t(tid: str, tier: str, **kw: object) -> dict:
        return GRAPH["tasks"][0] | {"id": tid, "tier": tier, "status": "todo", "pr": None} | kw

    waits = [
        t("M0-02", "T0"),
        t("M0-03", "T1"),  # the loop starts it
        t("M0-04", "T0", deps=["M0-02"]),
        t("M0-05", "T0", notes="old | blocked: parked: until spring"),
        t("M0-06", "T0", status="claimed"),
    ]
    monkeypatch.setitem(GRAPH, "tasks", [*GRAPH["tasks"], *waits])
    s = collect(tmp_path)
    (n,) = [n for n in s["needs_you"] if n["kind"] == "start"]
    assert (n["do"], n["task"]) == ("Start", "M0-02") and n["why"].startswith("T0: ")
    key, _, line = asks.item(n, s)
    assert key == "start:M0-02" and "1) start it" in line and line.startswith('Start task M0-02 "a"')


def test_needs_human_pr_needs_you_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ci_fix.sh labels a PR needs-human: listed, unless its task (needs-human too) already is."""
    nh = [{"name": "needs-human"}]
    lone = pr(11, "fix/x", "docs/y.md", []) | {"labels": nh}
    monkeypatch.setattr(
        sys.modules[__name__], "PRS", [*PRS, lone, pr(12, "t/H-01-b", "docs/z.md", []) | {"labels": nh}]
    )
    s = collect(tmp_path)
    assert [n["pr"] for n in s["needs_you"] if n["kind"] == "needs-human" and "pr" in n] == [11]


def test_main_untested_needs_you(tmp_path: Path) -> None:
    gp = tmp_path / "graph.json"
    gp.write_text(json.dumps(GRAPH))
    up = tmp_path / "main-untested"
    s = dash.collect(runner=canned, log_path=tmp_path / "none.log", graph_path=gp, untested_path=up)
    assert "main_untested" not in s and all(n["kind"] != "main-untested" for n in s["needs_you"])
    up.write_text("abc1234def0 42\n")  # written by main_untested_check (merge loop)
    s = dash.collect(runner=canned, log_path=tmp_path / "none.log", graph_path=gp, untested_path=up)
    (n,) = [n for n in s["needs_you"] if n["kind"] == "main-untested"]
    assert s["main_untested"] == {"sha": "abc1234def0", "minutes": 42} and "after 42 min" in n["why"]
    assert n["url"].endswith("/commit/abc1234def0")


def test_stalls_one_entry_per_cause_once_old(tmp_path: Path) -> None:
    now = int(time.time())
    old, red = now - 121 * 60, "main is red"
    log = ["[04:00:01] main fixer: not started (no host: x)", "[04:00:02] main is RED at abc"]

    def stalls(main: str | None, prs: dict) -> list[dict]:
        (tmp_path / "waiting-prs.json").write_text(json.dumps(prs))
        (tmp_path / "main-red").unlink(missing_ok=True)
        if main:
            (tmp_path / "main-red").write_text(main)
        return dash.stall_needs(tmp_path, 120, now, lambda: log, "https://github.com/o/r")

    def row(since: int, cause: str, note: str = "n") -> dict:
        return {"since": since, "cause": cause, "note": note}

    assert stalls(f"{now - 119 * 60} red", {"8": row(now - 119 * 60, red)}) == []
    (n,) = stalls(f"{old} red", {"8": row(old, red), "9": row(now, red)})  # the PRs it holds are not asks of their own
    assert n["why"] == "main CI is red for 121 min, holding #8, #9. Loop log: main fixer: not started (no host: x)"
    cap = "daily cap reached"
    got = stalls(
        None, {"8": row(old, cap), "9": row(old, cap), "10": row(old, "", "merge conflict"), "11": row(now, "")}
    )
    assert [(n["cause"], n["ref"]) for n in got] == [(cap, "#8"), ("#10: merge conflict", "#10")]
    assert got[0]["why"].startswith("#8, #9 green and approved, not merged for 121 min")


def test_repeated_launch_failure_needs_you(tmp_path: Path) -> None:
    gp = tmp_path / "graph.json"
    gp.write_text(json.dumps(GRAPH))
    lp = tmp_path / "launch-failures.json"  # written by paseo_launch (_common.sh)
    row = {
        "host": "local",
        "reason": "Error: Failed to create agent: Transport",
        "last": "2026-01-02T12:00:00Z",
    }
    lp.write_text(
        json.dumps({"demo: M0-05 builder": row | {"count": 2}, "demo: pr9 reviewer PR #9": row | {"count": 1}})
    )

    def launches() -> list[dict]:
        s = dash.collect(runner=canned, log_path=tmp_path / "none.log", graph_path=gp, launch_path=lp)
        assert "launch_failures" not in s["errors"]
        return [n for n in s["needs_you"] if n["kind"] == "launch"]

    (n,) = launches()  # one failure is not yet a pattern
    assert n["why"] == "launch failing x2: demo: M0-05 builder - Error: Failed to create agent: Transport"
    assert n["at"] == "2026-01-02T12:00:00Z"
    lp.write_text(json.dumps({"demo: pr9 reviewer PR #9": row | {"count": 1}}))  # M0-05 started
    assert launches() == []
    lp.write_text("{not json")
    s = dash.collect(runner=canned, log_path=tmp_path / "none.log", graph_path=gp, launch_path=lp)
    assert "launch_failures" in s["errors"] and s["tasks"]  # a source error, not a crash


def test_source_failure_is_captured(tmp_path: Path) -> None:
    def broken(cmd: list[str]) -> str:
        if cmd[0] == "paseo":
            raise FileNotFoundError("paseo")
        return canned(cmd)

    s = collect(tmp_path, broken)
    assert "agents" in s["errors"] and s["agents"] == []
    assert len(s["prs"]) == 2 and len(s["tasks"]) == 2


def test_sse_changed_only_on_difference() -> None:
    cache = dash.Cache({"a": 1, "collected_at": "t0"})
    events = dash.sse_events(cache, heartbeat=0.05)
    assert next(events).startswith("event: heartbeat")
    assert not cache.update({"a": 1, "collected_at": "t1"})  # only the timestamp moved
    assert next(events).startswith("event: heartbeat")

    got: list[str] = []
    th = threading.Thread(target=lambda: got.append(next(dash.sse_events(cache, heartbeat=5))))
    th.start()
    while not cache.cond._waiters:  # type: ignore[attr-defined]  # wait until the listener blocks
        pass
    assert cache.update({"a": 2})
    th.join(2)
    assert got == [f"event: changed\ndata: {cache.hash}\n\n"]


def test_polls_fast_only_while_a_page_is_open(tmp_path: Path) -> None:
    """with no browser open the dash still started paseo and gh every 20 s, all day. An opened
    page gets a fresh state at once; after it closes the idle pace is back."""
    import http.client
    import time
    from http.server import ThreadingHTTPServer

    from harness.dash import server

    cache, polls = dash.Cache(), []

    def collector() -> dict:
        polls.append(time.monotonic())
        return {"n": len(polls)}

    def until(ok: Callable[[], bool]) -> None:
        end = time.monotonic() + 20
        while not ok():
            assert time.monotonic() < end
            time.sleep(0.01)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cache))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    poller = threading.Thread(target=dash.poll_forever, args=(cache, 0.05, collector, 3600), daemon=True)
    poller.start()
    until(lambda: len(polls) == 1)
    time.sleep(0.3)
    assert len(polls) == 1  # idle
    page = http.client.HTTPConnection("127.0.0.1", httpd.server_port)
    page.request("GET", "/api/events")
    frame = page.getresponse()
    assert frame.readline() == b"event: changed\n"  # collected because the page opened
    until(lambda: len(polls) >= 4)
    frame.close()
    page.close()
    until(lambda: cache.viewers == 0)  # the next frame finds the page gone
    time.sleep(0.2)
    n = len(polls)
    time.sleep(0.3)
    assert len(polls) == n
    httpd.shutdown()
    httpd.server_close()


def test_state_gzip_and_task_detail(tmp_path: Path) -> None:
    """Big JSON goes gzipped when accepted (plain otherwise); the side panel gets the full task by id."""
    import gzip
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    from harness.dash import server

    gp = tmp_path / "graph.json"
    gp.write_text(json.dumps(GRAPH))
    state = {"tasks": [{"id": f"X-{i}", "title": "t" * 40} for i in range(100)]}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(dash.Cache(state), graph_path=gp))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def get(path: str, enc: str | None = None) -> tuple[int, str | None, bytes]:
        req = urllib.request.Request(base + path, headers={"Accept-Encoding": enc} if enc else {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers.get("Content-Encoding"), r.read()
        except urllib.error.HTTPError as e:
            return e.code, None, e.read()

    try:
        code, enc, body = get("/api/state", "br, gzip;q=0.8")
        plain = get("/api/state")
        refused = get("/api/state", "gzip;q=0")
        detail = get("/api/task/H-01", "gzip")
        missing = get("/api/task/NOPE")
    finally:
        httpd.shutdown()
    assert (code, enc) == (200, "gzip") and json.loads(gzip.decompress(body))["tasks"][99]["id"] == "X-99"
    assert len(body) < len(plain[2]) / 4
    assert plain[1] is None and refused[1] is None and json.loads(refused[2]) == json.loads(plain[2])
    assert detail[0] == 200 and json.loads(detail[2])["notes"] == "3 review rounds"  # small: not gzipped
    assert json.loads(detail[2])["acceptance"] == ["y"]
    assert missing[0] == 404


def test_bad_config_exits_2_without_traceback(tmp_path: Path, monkeypatch) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[dashboard]\nport = 'x'\n")
    env = {**os.environ, "HARNESS_CONFIG": str(bad)}
    r = subprocess.run([sys.executable, "-m", "harness", "dash"], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 2, r.stdout + r.stderr
    assert r.stdout.startswith("ERROR harness-config: invalid value for 'dashboard.port'") and "hint:" in r.stdout
    assert "Traceback" not in r.stdout + r.stderr

    monkeypatch.setenv("HARNESS_CONFIG", str(bad))  # config breaking mid-run: page keeps serving
    s = collect(tmp_path)
    assert "config" in s["errors"] and len(s["tasks"]) == 2


def test_relax_switch_shown_and_relaxed_merges_listed_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime, timedelta

    sw = tmp_path / "director-relax.json"
    monkeypatch.setattr(policy, "director_relax_file", lambda project=None: sw)
    s = collect(tmp_path)
    assert s["policy"]["director_relax"] is None
    scopes = {x["name"]: x["locked"] for x in s["policy"]["relax_scopes"]}
    assert scopes["irreversible"] and scopes["harness-guards"] and not scopes["engine"] and not scopes["plan"]
    until = (datetime.now(UTC) + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sw.write_text(json.dumps({"until": until, "scope": ["engine"], "set_at": "x", "set_by": "dashboard"}))
    monkeypatch.setattr(sys.modules[__name__], "RELAXED_MERGED", [{"number": 5, "title": "t", "url": "u"}])
    s = collect(tmp_path)
    assert s["policy"]["director_relax"]["until"] == until
    assert [p["number"] for p in s["relaxed_merged"]] == [5] and all(n.get("pr") != 5 for n in s["needs_you"])


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
def test_relax_panel_renders_with_node() -> None:
    page = dash.INDEX.read_text()
    fn = page.split("// relaxHtml:begin")[1].split("// relaxHtml:end")[0].split("\n", 1)[1]
    esc = page.split("const esc = ")[1].split(";\n")[0]
    scopes = [
        {"name": "irreversible", "why": "T0", "locked": True},
        {"name": "engine", "why": "T1", "locked": False},
    ]
    for rx in (
        None,
        {"until": "2026-01-16T10:00:00Z", "scope": ["engine"], "set_at": "a", "set_by": "dashboard"},
    ):
        st = {"policy": {"director_relax": rx, "relax_scopes": scopes, "max_relax_hours": 72}}
        js = f"const esc = {esc};\n{fn}\nprocess.stdout.write(relaxHtml({json.dumps(st)}));"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout
        assert '<input type="checkbox" disabled> irreversible' in out and 'value="engine" checked' in out
        assert ("restore now" in out and "RELAXED until 2026-01-16T10:00:00Z" in out) == bool(rx)


def test_review_counts_only_the_authors_comments() -> None:
    from harness.dash import _review

    p = pr(7, "t/X-01-a", "a.py", ["CHANGES: one"])
    forged = {"body": "APPROVE", "author": {"login": "stranger"}, "createdAt": "2026-01-03T09:00:00Z"}
    p["comments"].append(forged)
    assert _review(p) == ("CHANGES: one", 1)
    assert _review(p | {"author": {"login": "stranger"}, "isCrossRepository": True}) == ("none", 0)  # approves itself


def test_an_approve_older_than_the_last_commit_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PRS[0], "commits", [{"committedDate": "2026-01-03T09:00:00Z"}])  # pushed after the APPROVE
    p7 = next(p for p in dash.open_prs(canned) if p["number"] == 7)
    assert dash._review(p7) == ("none", 0)


@pytest.mark.parametrize(("recorded", "verdict"), [("new", "CHANGES: one"), ("old", "none")])
def test_changes_the_loop_carried_over_a_merge_of_main_still_hold(tmp_path: Path, recorded: str, verdict: str) -> None:
    p = pr(7, "t/X-01-a", "a.py", ["CHANGES: one"])
    p |= {"headRefOid": "new", "commits": [{"committedDate": "2026-01-03T09:00:00Z"}]}
    (tmp_path / "7").write_text(f"{recorded}\t2026-01-03T08:00:00Z\n")
    assert dash._review(p, tmp_path) == (verdict, 1)


@pytest.mark.parametrize(
    ("rules", "old", "level"),
    [
        ((1, '{"message":"Upgrade to GitHub Pro"}'), (0, "false"), "warn"),  # private repo on a free plan
        ((1, '{"message":"Not Found"}'), (1, '{"message":"Not Found"}'), "warn"),
        ((0, "0"), (0, "false"), "warn"),
        ((0, "2"), (0, "false"), "ok"),
        ((0, "0"), (0, "true"), "ok"),
    ],
)
def test_doctor_does_not_take_an_error_for_protection(
    monkeypatch: pytest.MonkeyPatch, rules: tuple[int, str], old: tuple[int, str], level: str
) -> None:
    from harness import doctor

    def gh(*a: str) -> subprocess.CompletedProcess:
        rc, out = rules if "/rules/" in a[1] else old
        return subprocess.CompletedProcess(a, rc, out + "\n", "")

    monkeypatch.setattr(doctor.tasks, "gh", gh)
    assert doctor.protection()[0] == level
