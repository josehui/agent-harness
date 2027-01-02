"""harness dash actions: whitelist, CSRF/host/origin gate, rate limit, merge gate, freeze PR, audit."""

import json
import subprocess
import threading
from datetime import UTC, datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from harness import dash
from harness.dash import actions, server

pytestmark = pytest.mark.usefixtures("demo")

ALLOWED = {"run_loop", "start_review", "relay_fix", "fast_lane", "freeze", "unfreeze", "merge"}
ALLOWED |= {
    "set_status",
    "start_task",
    "stop_task",
    "set_director_tiers",
    "set_director_relax",
    "set_agent_caps",
    "set_agent_model",
    "clear_relaxed",
}


def pr_view(ci="SUCCESS", verdict="APPROVE", mergeable="MERGEABLE", branch="t/X-05-x", path="harness/policy.py"):
    comments = [{"body": verdict, "author": {"login": "owner"}, "createdAt": "2026-01-03T12:00:00Z"}] if verdict else []
    return {
        "number": 7,
        "title": "t",
        "url": "u",
        "headRefName": branch,
        "headRefOid": "abc123",
        "labels": [],
        "mergeable": mergeable,
        "isDraft": False,
        "files": [{"path": path, "additions": 1, "deletions": 0}],
        "commits": [{"committedDate": "2026-01-03T11:00:00Z"}],
        "author": {"login": "owner"},
        "comments": comments,
        "statusCheckRollup": [{"name": "check", "conclusion": ci if ci != "PENDING" else "", "status": "IN_PROGRESS"}],
    }


class FakeRunner:
    def __init__(self, view=None, fail=()):
        self.calls, self.view, self.fail = [], view, fail
        self.started, self.hold = threading.Event(), None

    def __call__(self, argv):
        self.calls.append(argv)
        self.started.set()
        if self.hold:
            self.hold.wait(5)
        if any(set(f) <= set(argv) for f in self.fail):
            raise subprocess.CalledProcessError(1, argv, stderr="boom")
        if argv[:3] == ["gh", "pr", "view"]:
            return json.dumps(self.view)
        if argv[:3] == ["gh", "pr", "create"]:
            return "https://github.com/o/r/pull/99\n"
        if argv[:4] == ["git", "worktree", "add", "-b"]:
            dst = Path(argv[5]) / "config"
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "merge_policy.toml").write_text("[global]\nfreeze = false  # note\n[x]\nfreeze = true\n")
        return "ok"

    def cmds(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def srv(tmp_path):
    runner, clock = FakeRunner(), Clock()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.BaseHTTPRequestHandler)
    port = httpd.server_address[1]
    gate = server.Gate(port, clock, tailnet_hosts=("box.tail1.ts.net",))
    httpd.RequestHandlerClass = server.make_handler(dash.Cache({}), gate, runner, tmp_path / "a.log")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield type("S", (), {"port": port, "gate": gate, "runner": runner, "clock": clock, "log": tmp_path / "a.log"})
    httpd.shutdown()


def post(s, name, body=b'{"pr": 7}', token=None, origin="ok", host="ok", extra=None):
    c = HTTPConnection("127.0.0.1", s.port, timeout=5)
    c.putrequest("POST", f"/api/action/{name}", skip_host=True)
    h = f"127.0.0.1:{s.port}"
    hdrs = {"Host": h if host == "ok" else host, "Origin": f"http://{h}" if origin == "ok" else origin}
    hdrs |= {"X-Harness-Token": s.gate.token if token is None else token, "Content-Length": str(len(body))}
    for k, v in (hdrs | (extra or {})).items():
        if v is not None:
            c.putheader(k, v)
    c.endheaders(body)
    r = c.getresponse()
    return r.status, r.read()


@pytest.mark.invariant
def test_whitelist_exact_and_unknown_404(srv):
    assert actions.ACTIONS == ALLOWED
    assert post(srv, "rm_rf")[0] == 404
    assert srv.runner.calls == []


@pytest.mark.invariant
@pytest.mark.parametrize(
    "kw",
    [
        {"extra": {"X-Harness-Token": None}},  # missing token
        {"token": "wrong"},
        {"token": "ünï"},  # non-ASCII: must be 403, not 500
        {"origin": "http://evil.example"},
        {"origin": None},  # missing Origin
        {"host": "evil.example:80"},
        {"host": None},  # missing Host
    ],
)
def test_forbidden_403_and_no_rate_slot(srv, kw):
    assert post(srv, "fast_lane", **kw)[0] == 403
    assert srv.runner.calls == []
    assert post(srv, "fast_lane")[0] == 200  # 403 didn't consume the slot
    assert "refused: bad" in srv.log.read_text().splitlines()[0]
    assert srv.gate.token not in srv.log.read_text()


@pytest.mark.invariant
def test_tailnet_host_needs_https_origin(srv):
    """Behind `tailscale serve`: Host is the MagicDNS name, Origin is https://<name>."""
    t = "box.tail1.ts.net"
    assert post(srv, "fast_lane", host=t, origin=f"https://{t}")[0] == 200
    srv.clock.t += 10
    assert post(srv, "fast_lane", host=t, origin=f"http://{t}")[0] == 403  # scheme must match
    assert post(srv, "fast_lane", host="other.tail1.ts.net", origin="https://other.tail1.ts.net")[0] == 403


def test_tailnet_hosts_from_status():
    assert server.tailnet_hosts(lambda _: '{"Self": {"DNSName": "box.tail1.ts.net."}}') == ("box.tail1.ts.net",)

    def boom(_):
        raise FileNotFoundError("tailscale")

    assert server.tailnet_hosts(boom) == ()


def test_page_embeds_token(srv):
    c = HTTPConnection("127.0.0.1", srv.port, timeout=5)
    c.request("GET", "/")
    assert srv.gate.token.encode() in c.getresponse().read()


@pytest.mark.parametrize("body", [b'{"pr": "1;rm"}', b'{"pr": true}', b'{"pr": 0}', b"[1]", b"{nope", b"x" * 5000])
def test_bad_body_400(srv, body):
    assert post(srv, "start_review", body=body)[0] == 400
    assert srv.runner.calls == []


def test_bad_content_length_400(srv):
    assert post(srv, "run_loop", body=b"{}", extra={"Content-Length": "abc"})[0] == 400


def test_rate_limit_fake_clock(srv):
    assert post(srv, "run_loop", body=b"{}")[0] == 200
    srv.clock.t += 4.9
    assert post(srv, "run_loop", body=b"{}")[0] == 429
    srv.clock.t += 0.1
    assert post(srv, "run_loop", body=b"{}")[0] == 200


@pytest.mark.invariant
def test_concurrent_posts_one_runs(srv):
    srv.runner.hold = threading.Event()
    out = []
    t = threading.Thread(target=lambda: out.append(post(srv, "run_loop", body=b"{}")[0]))
    t.start()
    assert srv.runner.started.wait(5)
    out.append(post(srv, "run_loop", body=b"{}")[0])  # while the first still holds the lock
    srv.runner.hold.set()
    t.join(5)
    assert sorted(out) == [200, 429] and len(srv.runner.calls) == 1


def test_comment_failure_does_not_abort(tmp_path):
    r = FakeRunner(fail=[("gh", "pr", "comment")])
    code, res = actions.run_action("fast_lane", {"pr": 7}, r, tmp_path / "a.log")
    assert code == 200 and "comment_error" in res and "comment failed" in (tmp_path / "a.log").read_text()


def test_audit_failure_keeps_result(tmp_path):
    (tmp_path / "f").write_text("")
    code, res = actions.run_action("run_loop", {}, FakeRunner(), tmp_path / "f" / "a.log")
    assert code == 200 and "audit_error" in res


@pytest.mark.invariant
def test_merge_ok_matches_head_and_marks_done(tmp_path):
    r = FakeRunner(pr_view())
    code, res = actions.run_action("merge", {"pr": 7}, r, tmp_path / "a.log")
    assert code == 200, res
    assert r.cmds("gh", "pr", "merge") == [
        ["gh", "pr", "merge", "7", "--squash", "--delete-branch", "--match-head-commit", "abc123"]
    ]
    assert r.cmds("python3", "scripts/graph.py", "done") == [
        ["python3", "scripts/graph.py", "done", "X-05", "--pr", "7"]
    ]
    assert r.cmds("gh", "pr", "comment")


@pytest.mark.invariant
@pytest.mark.parametrize(
    ("view", "why"),
    [
        (pr_view(ci="PENDING"), "CI pending"),
        (pr_view(verdict=""), "review none"),
        (pr_view(verdict="CHANGES: fix it"), "review CHANGES"),
        (pr_view(mergeable="CONFLICTING"), "mergeable=CONFLICTING"),
        (pr_view(branch="docs/x", path="docs/a.md"), "lane auto"),
    ],
)
def test_merge_refused_409(tmp_path, view, why):
    r = FakeRunner(view)
    code, res = actions.run_action("merge", {"pr": 7}, r, tmp_path / "a.log")
    assert code == 409 and res["error"].startswith(why)
    assert not r.cmds("gh", "pr", "merge")
    assert f"refused: {why}" in (tmp_path / "a.log").read_text()
    # UI reason comes from the same gate function over the same row builder.
    row = dash._prs([view], actions.policy.load_policy(), actions.graph.GRAPH, tmp_path)[0]
    assert row["merge_block"] == res["error"]


def test_merge_partial_when_graph_done_fails(tmp_path):
    r = FakeRunner(pr_view(), fail=[("python3", "scripts/graph.py", "done")])
    code, res = actions.run_action("merge", {"pr": 7}, r, tmp_path / "a.log")
    assert code == 502 and res["merged"] is True and res["graph_done"].startswith("failed")
    assert "partial" in (tmp_path / "a.log").read_text()


def test_flip_freeze_global_only():
    src = "[global]\nfreeze = false  # c\n[x]\nfreeze = false\n"
    assert actions.flip_freeze(src, True) == "[global]\nfreeze = true  # c\n[x]\nfreeze = false\n"
    with pytest.raises(actions.Refused, match="already frozen"):
        actions.flip_freeze("[global]\nfreeze = true\n", True)
    with pytest.raises(actions.Refused, match="not found"):
        actions.flip_freeze("[x]\nfreeze = false\n", True)


def now():
    return datetime(2026, 1, 3, 12, 0, tzinfo=UTC)


def test_freeze_opens_policy_pr(tmp_path):
    r = FakeRunner()
    code, res = actions.run_action("freeze", {}, r, tmp_path / "a.log", now=now)
    assert code == 200 and res["url"].endswith("/pull/99")
    branch = "policy/freeze-20260103120000"
    assert r.calls[0] == ["git", "fetch", "origin", "main"]
    add = r.cmds("git", "worktree", "add")[0]
    assert add[4] == branch and add[-1] == "origin/main" and add[5] != str(actions.graph.ROOT)
    assert r.cmds("git", "-C", add[5], "push")
    assert "director-approved" in r.cmds("gh", "pr", "create")[0]
    assert r.cmds("git", "worktree", "remove") == [["git", "worktree", "remove", add[5]]]


def test_unfreeze_already_unfrozen_409_no_pr(tmp_path):
    r = FakeRunner()
    code, res = actions.run_action("unfreeze", {}, r, tmp_path / "a.log", now=now)
    assert code == 409 and "already unfrozen" in res["error"]
    assert not r.cmds("git", "-C") and not r.cmds("gh", "pr", "create")
    assert r.cmds("git", "worktree", "remove")


def test_freeze_push_failure_still_removes_worktree(tmp_path):
    r = FakeRunner(fail=[("push",)])
    code, res = actions.run_action("freeze", {}, r, tmp_path / "a.log", now=now)
    assert code == 502 and "boom" in res["error"]
    assert r.cmds("git", "worktree", "remove") and not r.cmds("gh", "pr", "create")


@pytest.mark.invariant
def test_non_loopback_bind_refused(capsys):
    assert dash.main(["--bind", "0.0.0.0"]) == 2
    assert "refused" in capsys.readouterr().out


# --- task actions --------------------------------------------------------------------
@pytest.fixture
def one_task(monkeypatch):
    monkeypatch.setattr(actions.graph, "load", lambda path=None: {"tasks": [{"id": "M1-13", "status": "todo"}]})


def test_start_task_refusal_reason_reaches_ui(tmp_path, one_task):
    def runner(argv):
        raise subprocess.CalledProcessError(2, argv, output="ERROR dispatch: M1-13 deps not done: M1-01\n")

    code, res = actions.run_action("start_task", {"task": "M1-13"}, runner, tmp_path / "a.log")
    assert code == 502 and "deps not done: M1-01" in res["error"]


@pytest.mark.invariant
@pytest.mark.parametrize(
    "body",
    [
        {"task": "M1-13; rm -rf /"},
        {"task": "m1-13"},
        {"task": 13},
        {"task": "M9-99"},  # well-formed but not in the graph
        {"task": "M1-13", "status": "done"},  # done only via merge
        {"task": "M1-13", "status": "claimed"},
        {"task": "M1-13", "status": "todo", "reason": "x" * 201},
    ],
)
def test_task_args_rejected(one_task, body):
    with pytest.raises(actions.Refused) as e:
        actions.parse_args("set_status", body)
    assert e.value.code == 400


def test_stop_task_stops_live_agents_and_resets_todo(tmp_path, one_task):
    name = actions.graph._cfg.project.name

    class R(FakeRunner):
        def __call__(self, argv):
            super().__call__(argv)
            if argv[:2] == ["paseo", "ls"]:
                return json.dumps(
                    [
                        {"id": "a1", "name": f"{name}: M1-13 builder", "status": "running"},
                        {"id": "a2", "name": f"{name}: M1-13 reviewer", "status": "idle"},
                        {"id": "a3", "name": f"{name}: M1-13 fixer", "status": "closed"},
                        {"id": "o1", "name": "other: M1-13 builder", "status": "running"},
                    ]
                )
            return "ok"

    r = R()
    code, res = actions.run_action(
        "stop_task", actions.parse_args("stop_task", {"task": "M1-13"}), r, tmp_path / "a.log"
    )
    assert code == 200 and res == {"stopped": 2, "status": "todo"}
    assert ["paseo", "ls", "-g", "--label", "task=M1-13", "--json"] in r.calls
    assert r.cmds("paseo", "archive") == [
        ["paseo", "archive", "--force", "a1"],
        ["paseo", "archive", "--force", "a2"],
    ]
    assert r.calls[-1][:5] == ["python3", "scripts/graph.py", "status", "M1-13", "todo"]


@pytest.mark.invariant
def test_set_director_tiers_writes_switch_and_keeps_floor(tmp_path, monkeypatch):
    sw = tmp_path / "state" / "director-tiers"
    monkeypatch.setattr(actions.policy, "director_tiers_file", lambda project=None: sw)
    code, res = actions._set_director_tiers(["T1"])
    assert code == 200 and sw.read_text().split() == ["T1"] and "T0" in res["effective"] and res["extra"] == ["T1"]
    code, res = actions._set_director_tiers([])  # unticking everything removes the switch, not the floor
    assert not sw.exists() and "T0" in res["effective"]
    for bad in ({"tiers": "T1"}, {"tiers": ["T9"]}, {}):
        with pytest.raises(actions.Refused):
            actions.parse_args("set_director_tiers", bad)
    assert actions.parse_args("set_director_tiers", {"tiers": ["T1", "T1"]}) == {"tiers": ["T1"]}


@pytest.fixture
def caps_env(tmp_path, monkeypatch):
    pol = tmp_path / "policy.toml"
    pol.write_text(
        "[agents]\n"
        '[[agents.host]]\nname = "a"\npaseo = ""\nmax_builders = 3\nmax_reviewers = 2\n'
        '[[agents.host]]\nname = "b"\npaseo = "b:1"\nmax_builders = 1\nmax_reviewers = 1\n'
    )
    monkeypatch.setattr(actions.policy, "POLICY", pol)
    monkeypatch.setattr(actions, "_project", lambda: "demo")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home" / ".demo" / "state" / "agent-caps.json"


@pytest.mark.invariant
@pytest.mark.parametrize(
    "body",
    [
        {"host": "zz", "caps": {"builder": 1}},  # unknown host
        {"caps": {"builder": 1}},
        {"host": "a", "caps": {"fixer": 1}},  # unknown role
        {"host": "a", "caps": {"builder": True}},
        {"host": "a", "caps": {"builder": 1.0}},
        {"host": "a", "caps": {"builder": -1}},
        {"host": "a", "caps": {"builder": 4}},  # ceiling + 1
        {"host": "b", "caps": {"reviewer": 2}},
        {"host": "a", "caps": {}},
        {"host": "a", "caps": [1]},
    ],
)
def test_set_agent_caps_refused(caps_env, body):
    with pytest.raises(actions.Refused) as e:
        actions.parse_args("set_agent_caps", body)
    assert e.value.code == 400


def test_set_agent_caps_partial_noop_and_two_hosts(caps_env, tmp_path):
    log = tmp_path / "audit.log"

    def go(body):
        return actions.run_action("set_agent_caps", actions.parse_args("set_agent_caps", body), FakeRunner(), log)

    code, res = go({"host": "a", "caps": {"builder": 1}})
    assert code == 200 and res == {"host": "a", "before": {"builder": 3, "reviewer": 2},
                                   "after": {"builder": 1, "reviewer": 2}}  # fmt: skip
    code, res = go({"host": "a", "caps": {"reviewer": 0}})  # builder keeps its file value
    assert res["after"] == {"builder": 1, "reviewer": 0}
    code, res = go({"host": "a", "caps": {"reviewer": 0}})  # no-op
    assert res["before"] == res["after"] == {"builder": 1, "reviewer": 0}
    go({"host": "b", "caps": {"builder": 0, "reviewer": 0}})  # stop new work on b
    assert json.loads(caps_env.read_text()) == {
        "a": {"builder": 1, "reviewer": 0},
        "b": {"builder": 0, "reviewer": 0},
    }
    go({"host": "a", "caps": {"builder": 3}})  # raised back to the ceiling
    assert json.loads(caps_env.read_text())["a"]["builder"] == 3
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert len(lines) == 5 and all(x["action"] == "set_agent_caps" for x in lines)
    assert '"before": {"builder": 3, "reviewer": 2}' in lines[0]["result"]
    assert '"after": {"builder": 1, "reviewer": 2}' in lines[0]["result"]


def test_set_agent_caps_refusal_audited_over_http(srv, caps_env):
    code, body = post(srv, "set_agent_caps", body=b'{"host": "a", "caps": {"builder": 99}}')
    assert code == 400 and b"0..3" in body
    assert "refused: builder must be an integer 0..3" in srv.log.read_text()
    assert srv.runner.calls == []


@pytest.mark.invariant
def test_set_director_relax_writes_clears_and_refuses(tmp_path, monkeypatch):
    sw = tmp_path / "state" / "director-relax.json"
    monkeypatch.setattr(actions.policy, "director_relax_file", lambda project=None: sw)
    args = actions.parse_args("set_director_relax", {"hours": 72, "scope": ["engine", "plan", "engine"]})
    assert args == {"hours": 72, "scope": ["engine", "plan"]}
    now = datetime(2026, 1, 15, 10, 0, tzinfo=UTC)
    code, res = actions.run_action("set_director_relax", args, FakeRunner(), now=lambda: now)
    d = json.loads(sw.read_text())
    assert code == 200 and d == res["relax"]
    assert (d["until"], d["scope"], d["set_by"]) == ("2026-01-18T10:00:00Z", ["engine", "plan"], "dashboard")
    code, res = actions.run_action("set_director_relax", {"hours": 0, "scope": []}, FakeRunner())
    assert code == 200 and res == {"relax": None} and not sw.exists()
    for bad in (
        {"hours": 73, "scope": ["engine"]},  # over 72 h
        {"hours": 1.5, "scope": ["engine"]},
        {"hours": 2, "scope": []},
        {"hours": 2, "scope": ["irreversible"]},
        {"hours": 2, "scope": ["harness-guards"]},
        {"hours": 2, "scope": ["tier:T0"]},
    ):
        with pytest.raises(actions.Refused):
            actions.parse_args("set_director_relax", bad)


def test_clear_relaxed_removes_the_label_from_the_listed_prs(srv):
    assert post(srv, "clear_relaxed", b'{"prs": [5, 6]}')[0] == 200
    edit = ["gh", "pr", "edit"]
    assert srv.runner.calls == [[*edit, n, "--remove-label", "merged-relaxed"] for n in ("5", "6")]


@pytest.mark.parametrize(
    "body", [b"{}", b'{"prs": []}', b'{"prs": 5}', b'{"prs": ["5"]}', b'{"prs": [0]}', b'{"prs": [true]}']
)
def test_clear_relaxed_bad_body_400(srv, body):
    assert post(srv, "clear_relaxed", body)[0] == 400
    assert srv.runner.calls == []
