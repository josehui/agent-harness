"""Agent hosts: one loop, several Paseo daemons. A fake `paseo` serves two hosts from files."""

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

from harness import config as hc
from harness import dash, policy
from harness.dash import actions

pytestmark = pytest.mark.usefixtures("demo")
UP_TIMEOUT_S = 60  # fixture host timeout: only H.hang hosts ever hit it (H.down fails at once)
SECRET = "s3cr3t-pw"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

# argv → FAKE_DIR/calls.log; env per call → FAKE_DIR/env.log. Host "" = local. Per host H:
#   H.json agents · H.down (unreachable: fails at once, like a stopped daemon) · H.hang (never answers:
#   only the timeout tests use it) · H.open (admits without password) · H.ws workspaces
FAKE_PASEO = r"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
d = Path(os.environ["FAKE_DIR"]); a = sys.argv[1:]
with open(d / "calls.log", "a") as f: f.write("ARGS " + " ".join(a) + "\n")
host = ""
if a[:1] == ["--host"]: host, a = a[1], a[2:]
pw = os.environ.get("PASEO_PASSWORD", ""); home = os.environ.get("PASEO_HOME", "")
with open(d / "env.log", "a") as f: f.write(f"host={host} pw={pw} home={home}\n")
name = host.split(":")[0] or "local"
if (d / f"{name}.hang").exists(): time.sleep(30)
if (d / f"{name}.down").exists():
    print(json.dumps({"error": {"code": "DAEMON_UNREACHABLE"}}), file=sys.stderr); sys.exit(1)
if host and not pw and not (d / f"{name}.open").exists():
    print(json.dumps({"error": {"code": "AUTH_REQUIRED", "message": "Password required"}})); sys.exit(1)
if host and pw and pw != os.environ.get("FAKE_PW", pw):
    print(json.dumps({"error": {"code": "AUTH_FAILED"}})); sys.exit(1)
agents = json.loads((d / f"{name}.json").read_text()) if (d / f"{name}.json").exists() else []
cmd = a[0] if a else ""
if cmd == "ls":
    labels = [a[i + 1] for i, x in enumerate(a) if x == "--label"]
    def ok(ag):
        n = ag.get("name", "")
        for kv in labels:
            k, v = kv.split("=", 1)
            if k == "task" and not n.startswith(f"demo: {v} "): return False
            if k == "role" and v not in n: return False
        return True
    print(json.dumps([x for x in agents if ok(x)]))
elif cmd == "run":
    lease = list(Path(os.environ["HOME"], ".demo/state/leases").glob("*.json"))
    with open(d / "calls.log", "a") as f: f.write(f"RUN host={name} lease_exists={bool(lease)}\n")
    print("Created workspace wks_abc - x"); print("agent-9 running")
elif cmd == "workspace" and a[1] == "ls":
    print((d / f"{name}.ws").read_text() if (d / f"{name}.ws").exists() else "[]")
"""


def git(cwd: Path, *a: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *a], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout


def host_block(name: str, paseo: str, **kw: object) -> str:
    lines = [f'[[agents.host]]\nname = "{name}"\npaseo = "{paseo}"']
    kw = {"max_builders": 2, "max_reviewers": 1} | kw
    for k, v in kw.items():
        lines.append(f"{k} = {json.dumps(v) if not isinstance(v, bool) else str(v).lower()}")
    return "\n".join(lines) + "\n"


@pytest.fixture
def fx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    d = tmp_path / "fake"
    d.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "paseo").write_text(FAKE_PASEO)
    (bin_dir / "paseo").chmod(0o755)
    home = tmp_path / "home"
    (home / ".demo").mkdir(parents=True)
    sec = home / ".demo" / "pw-b"
    sec.write_text(SECRET + "\n")
    sec.chmod(0o600)
    pol = tmp_path / "policy.toml"
    pol.write_text(  # roomy timeout: a healthy fake host is never late, even on a loaded xdist runner
        f"[agents]\nmax_builders = 9\nhost_timeout_s = {UP_TIMEOUT_S}\n"
        + host_block("a", "a:6767", secret="file:~/.demo/pw-b", local_data=True)
        + host_block("b", "b:6767", secret="file:~/.demo/pw-b", local_data="mirror")
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("PASEO_")}
    env.update(GIT_ENV)
    env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        FAKE_DIR=str(d),
        HOME=str(home),
        HARNESS_POLICY_FILE=str(pol),
        HARNESS_PASEO_PROJECT_ROOT=str(ROOT),
        PYTHONPATH=str(ROOT),
    )
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in [k for k in os.environ if k.startswith("PASEO_")]:
        monkeypatch.delenv(k)
    return {"dir": d, "env": env, "policy": pol, "home": home, "tmp": tmp_path}


def agents(fx: dict, host: str, rows: list[dict]) -> None:
    (fx["dir"] / f"{host}.json").write_text(json.dumps(rows))


def calls(fx: dict) -> str:
    p = fx["dir"] / "calls.log"
    return p.read_text() if p.exists() else ""


def sh(fx: dict, script: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    common = cwd / "harness" / "agents" / "_common.sh"
    return subprocess.run(
        ["bash", "-c", f"set -euo pipefail; source '{common}'; {script}"],
        capture_output=True,
        text=True,
        env=fx["env"],
        cwd=cwd,
    )


# --- 2a. probe ------------------------------------------------------------------------------


@pytest.mark.invariant
def test_probe_sends_no_credentials(fx: dict) -> None:
    h = hc.load_hosts(fx["policy"])[0][0]
    assert hc.probe(h, "demo", UP_TIMEOUT_S) == "protected"
    (line,) = (fx["dir"] / "env.log").read_text().splitlines()
    assert "pw= " in line and "home=/" in line and str(fx["home"]) not in line  # empty fresh PASEO_HOME
    (fx["dir"] / "a.open").touch()
    assert hc.probe(h, "demo", UP_TIMEOUT_S) == "open"
    (fx["dir"] / "a.hang").touch()
    t = time.time()
    assert hc.probe(h, "demo", 1) == "down"  # a timeout is down, never refused
    assert time.time() - t < 10  # the timeout ended it, not the 30 s hang


def test_probe_maps_replies() -> None:
    h = {"name": "x", "paseo": "x:1"}

    def reply(out: str, err: str = ""):
        return lambda argv, env, t: subprocess.CompletedProcess(argv, 1, out, err)

    assert hc.probe(h, "p", 1, reply('{"error":{"code":"AUTH_FAILED"}}')) == "protected"
    assert hc.probe(h, "p", 1, reply("", "HTTP 401")) == "protected"
    # the real CLI: error JSON on stderr, stdout empty
    assert hc.probe(h, "p", 1, reply("", '{"error":{"code":"AUTH_REQUIRED"}}')) == "protected"
    assert hc.probe(h, "p", 1, reply("", '{"error":{"code":"DAEMON_UNREACHABLE"}}')) == "down"
    assert hc.probe(h, "p", 1, reply('{"error":{"code":"DAEMON_UNREACHABLE"}}')) == "down"
    assert hc.probe(h, "p", 1, reply("[]")) == "open"


@pytest.mark.invariant
def test_probe_open_host_is_refused_unless_allowed(fx: dict) -> None:
    (fx["dir"] / "b.open").touch()
    _, st = hc.Hosts(fx["policy"], "demo").poll()
    assert st["a"]["state"] == "up" and st["b"]["state"] == "refused"
    assert "unauthenticated" in st["b"]["why"]
    host, why = hc.Hosts(fx["policy"], "demo").pick("builder")
    assert host == "a"
    fx["policy"].write_text(fx["policy"].read_text() + "allow_unauthenticated = true\n")  # applies to b
    (fx["home"] / ".demo" / "state" / "hosts.json").unlink()
    _, st = hc.Hosts(fx["policy"], "demo").poll()
    assert st["b"]["state"] == "up"


# --- 2b. secret -----------------------------------------------------------------------------


@pytest.mark.invariant
def test_secret_references(fx: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    h = {"name": "x", "secret": "env:HOST_PW"}
    with pytest.raises(hc.HarnessConfigError):
        hc.host_secret(h, "demo")
    monkeypatch.setenv("HOST_PW", SECRET)
    assert hc.host_secret(h, "demo") == SECRET
    assert hc.host_secret({"name": "x", "secret": "file:~/.demo/pw-b"}, "demo") == SECRET
    (fx["home"] / ".demo" / "pw-b").chmod(0o644)
    with pytest.raises(hc.HarnessConfigError, match="mode 644"):
        hc.host_secret({"name": "x", "secret": "file:~/.demo/pw-b"}, "demo")
    outside = fx["tmp"] / "pw"
    outside.write_text("x")
    outside.chmod(0o600)
    with pytest.raises(hc.HarnessConfigError, match="under"):
        hc.host_secret({"name": "x", "secret": f"file:{outside}"}, "demo")


@pytest.mark.invariant
def test_secret_literal_rejected_without_echo(fx: dict) -> None:
    fx["policy"].write_text(host_block("a", "a:1", secret=SECRET))
    r = sh(fx, "echo $MAX_BUILDERS")
    assert r.returncode == 2 and "secret must be a reference" in r.stderr
    assert SECRET not in r.stdout + r.stderr


@pytest.mark.invariant
def test_secret_mode_violation_fails_loudly(fx: dict) -> None:
    (fx["home"] / ".demo" / "pw-b").chmod(0o640)
    r = subprocess.run(
        [
            "python3",
            "-m",
            "harness.config",
            "hosts",
            "--policy",
            str(fx["policy"]),
            "--project",
            "demo",
            "check",
        ],
        capture_output=True,
        text=True,
        env=fx["env"],
        cwd=ROOT,
    )
    assert r.returncode == 2 and "mode 640" in r.stderr and "chmod 600" in r.stderr


@pytest.mark.invariant
def test_secret_reaches_paseo_by_env_only(fx: dict, tmp_path: Path) -> None:
    agents(fx, "a", [{"id": "x1", "name": "demo: X-01 builder", "status": "running"}])
    r = sh(fx, 'px a send x1 --no-wait "hello"; paseo_ls_all >/dev/null; log "listed"')
    assert r.returncode == 0, r.stderr
    argv = calls(fx)
    assert "ARGS --host a:6767 send x1 --no-wait hello" in argv and SECRET not in argv
    assert f"host=a:6767 pw={SECRET}" in (fx["dir"] / "env.log").read_text()  # env, not argv
    assert SECRET not in r.stdout + r.stderr
    s = dash.collect(runner=lambda c: "[]", log_path=tmp_path / "none.log", graph_path=None, remote=False)
    assert SECRET not in json.dumps(s)


@pytest.mark.invariant
def test_dash_hosts_rows_have_no_secret(fx: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    agents(fx, "a", [{"id": "x1", "name": "demo: X-01 builder", "status": "running"}])
    agents(fx, "b", [{"id": "r1", "name": "demo: X-02 reviewer PR #4", "status": "running"}])
    (fx["dir"] / "b.down").touch()
    (fx["home"] / ".demo" / "state").mkdir(parents=True)
    monkeypatch.setattr(policy, "POLICY", fx["policy"])

    def runner(cmd: list[str]) -> str:
        if cmd[:3] == ["gh", "run", "list"]:
            return "[]"
        if cmd[:3] == ["gh", "pr", "list"]:
            return "[]"
        return "https://github.com/o/r\n"

    s = dash.collect(runner=runner, log_path=tmp_path / "none.log", perf_path=tmp_path / "p.json")
    caps = {"builder": {"cap": 2, "ceiling": 2}, "reviewer": {"cap": 1, "ceiling": 1}}
    assert s["hosts"] == [
        {"name": "a", "state": "up", "running": {"builder": 1, "reviewer": 0, "fixer": 0}, "caps": caps},
        {"name": "b", "state": "down", "running": {"builder": 0, "reviewer": 0, "fixer": 0}, "caps": caps},
    ]
    assert all(set(h) == {"name", "state", "running", "caps"} for h in s["hosts"])
    assert [a["host"] for a in s["agents"]] == ["a"]
    assert SECRET not in json.dumps(s) and "pw-b" not in json.dumps(s["hosts"])


def test_dash_without_hosts_is_one_local_row(fx: dict, tmp_path: Path) -> None:
    fx["policy"].write_text("[agents]\n")
    got: list[list[str]] = []
    raw = [{"id": "u1", "name": "demo: X-01 builder", "status": "running"}]
    ags, rows = hc.list_agents(fx["policy"], "demo", lambda c: got.append(c) or json.dumps(raw))
    assert got == [["paseo", "ls", "-g", "--json"]]
    caps = {"builder": {"cap": 2, "ceiling": 2}, "reviewer": {"cap": 1, "ceiling": 1}}  # defaults
    assert rows == [
        {"name": "local", "state": "up", "running": {"builder": 1, "reviewer": 0, "fixer": 0}, "caps": caps}
    ]


# --- 3. one entry point ---------------------------------------------------------------------

DIRECT_SH = re.compile(r"(^|[\s;(|&`$])paseo\s+(ls|run|send|archive|workspace|inspect)\b")
DIRECT_PY = re.compile(r"""["']paseo["']\s*,\s*["'](ls|run|send|archive|workspace|inspect)["']""")
# Exempt (named, with reason): _common.sh is the helper itself; schedules.sh `paseo schedule` and the
# kickoff.sh bootstrap are local-only; dash/install.py only captures PATH; dash/actions.py `_stop_task` is
# are local-daemon only (dashboard Stop reaches local agents only).
EXEMPT = {"harness/agents/_common.sh", "harness/dash/actions.py", "harness/dash/install.py"}


def direct_calls(root: Path) -> list[str]:
    out = []
    files = [*sorted((root / "harness/agents").glob("*.sh")), *sorted((root / "harness/dash").glob("*.py"))]
    for f in files:
        rel = f.relative_to(root).as_posix()
        if rel in EXEMPT:
            continue
        for n, line in enumerate(f.read_text().splitlines(), 1):
            # dry-run `echo "… paseo run …"` text is not a call
            code = re.sub(r'echo "[^"]*"', "", line.split(" # ", 1)[0]) if f.suffix == ".sh" else line
            if code.lstrip().startswith("#"):
                continue
            rx = DIRECT_SH if f.suffix == ".sh" else DIRECT_PY
            if rx.search(code) and "paseo schedule" not in code and "paseo daemon status" not in code:
                out.append(f"{rel}:{n}: {line.strip()}")
    return out


@pytest.mark.invariant
def test_no_direct_paseo_calls() -> None:
    assert direct_calls(ROOT) == []


def test_direct_paseo_scan_catches_a_planted_call(tmp_path: Path) -> None:
    for d in ("harness/agents", "harness/dash"):
        shutil.copytree(ROOT / d, tmp_path / d, ignore=shutil.ignore_patterns("__pycache__"))
    p = tmp_path / "harness/agents/reap.sh"
    p.write_text(p.read_text() + "x=$(paseo ls -g --json)\n")
    q = tmp_path / "harness/dash/__init__.py"
    q.write_text(q.read_text() + 'X = ["paseo", "archive", "a1"]\n')
    assert len(direct_calls(tmp_path)) == 2
    s = tmp_path / "harness/agents/schedules.sh"
    s.write_text(s.read_text() + "paseo schedule ls --json\n")
    assert len(direct_calls(tmp_path)) == 2  # local-only exemption


# --- 4. placement ---------------------------------------------------------------------------


def graph(fx: dict, tasks: list[dict]) -> Path:
    p = fx["tmp"] / "graph.json"
    p.write_text(json.dumps({"milestones": ["X"], "tasks": tasks}))
    return p


def test_hosts_from_a_file_outside_git(fx: dict) -> None:
    """A public repo does not list its machines. Without the file (CI) there is only the local daemon."""
    tables = fx["policy"].read_text()
    f = fx["home"] / ".demo/hosts.toml"
    fx["policy"].write_text('[agents]\nmax_builders = 3\nhosts_file = "~/.demo/hosts.toml"\n')
    assert hc.load_hosts(fx["policy"])[0] == []
    r = sh(fx, 'echo "$HOSTS_ON $BUILDER_CAP"')
    assert r.stdout.split() == ["0", "3"], r.stderr
    f.write_text(tables[tables.index("[[agents.host]]") :].replace("[[agents.host]]", "[[host]]"))
    agents(fx, "a", [{"id": "1", "name": "demo: X-01 builder", "status": "running"}])
    r = sh(fx, 'echo "$HOSTS_ON $BUILDER_CAP"; pick_host builder')
    assert r.stdout.split() == ["2", "4", "b"], r.stderr
    for bad, says in (
        (b"[[host\n", "cannot read"),
        (b"\xff\xfe", "cannot read"),
        (b'[[agents.host]]\nname = "a"\n', "['agents']"),  # copied from the policy: not "no other machines"
        (b'[[hosts]]\nname = "a"\n', "['hosts']"),
        (b'[[host]]\nname = "a"\n', "max_builders"),
    ):
        f.write_bytes(bad)
        r = sh(fx, "true")
        assert r.returncode == 2 and says in r.stderr, (bad, r.stderr)
    f.write_text("")
    fx["policy"].write_text(tables.replace("[agents]\n", '[agents]\nhosts_file = "~/.demo/hosts.toml"\n', 1))
    with pytest.raises(hc.HarnessConfigError, match="both"):
        hc.load_hosts(fx["policy"])


def test_placement_most_free_and_caps(fx: dict) -> None:
    agents(fx, "a", [{"id": "1", "name": "demo: X-01 builder", "status": "running"}])
    hs = hc.Hosts(fx["policy"], "demo")
    assert hs.pick("builder") == ("b", "")  # a 1/2, b 0/2
    launched: list[str] = []
    for _ in range(3):  # three starts in one pass: b, then a/b tie, never above a cap
        h, _ = hs.pick("builder", launched=launched)
        assert h
        launched.append(h)
    assert sorted(launched) == ["a", "b", "b"]
    host, why = hs.pick("builder", launched=launched)
    assert host is None and "a full" in why and "b full" in why


def test_placement_full_starts_nothing_in_dispatch(fx: dict) -> None:
    full = [{"id": str(i), "name": f"demo: X-0{i} builder", "status": "running"} for i in (1, 2)]
    agents(fx, "a", full)
    agents(fx, "b", full)
    r = sh(fx, "pick_host builder || echo NOHOST")
    assert r.stdout.strip().endswith("NOHOST") and "full" in r.stdout


def test_placement_counts_only_this_projects_agents(fx: dict) -> None:
    other = [{"id": str(i), "name": f"other: X-0{i} builder", "status": "running"} for i in (1, 2)]
    agents(fx, "a", other)  # a's 2 slots
    agents(fx, "b", [{"id": "3", "name": "demo: X-03 builder", "status": "running"}])
    hs = hc.Hosts(fx["policy"], "demo")
    assert hs.pick("builder") == ("a", "")
    assert hs.view(*hs.poll())[0]["running"]["builder"] == 0


def test_placement_reviewer_prefers_builder_host(fx: dict) -> None:
    agents(fx, "a", [{"id": "1", "name": "demo: X-01 builder", "status": "idle"}])
    hs = hc.Hosts(fx["policy"], "demo")
    assert hs.pick("reviewer", "X-01")[0] == "a"
    agents(fx, "a", [{"id": "1", "name": "demo: X-01 builder", "status": "idle"},
                     {"id": "2", "name": "demo: X-09 reviewer PR #9", "status": "running"}])  # fmt: skip
    assert hs.pick("reviewer", "X-01")[0] == "b"  # builder host full → any host with a slot


def test_local_data_rule(fx: dict) -> None:
    g = graph(fx, [{"id": "X-01", "needs_local_data": True}, {"id": "X-02", "needs_local_data": "read"}])
    hs = hc.Hosts(fx["policy"], "demo", g)
    agents(fx, "a", [{"id": str(i), "name": f"demo: Y-0{i} builder", "status": "running"} for i in (1, 2)])
    host, why = hs.pick("builder", "X-01")
    assert host is None and "b local_data=mirror" in why  # never falls back to the mirror
    assert hs.pick("builder", "X-02")[0] == "b"  # a mirror satisfies "read"
    agents(fx, "a", [])
    assert hs.pick("builder", "X-01")[0] == "a"


def test_local_data_graph_validation() -> None:
    from harness.graph import errors_for

    t = {"id": "X-01", "milestone": "X", "title": "t", "tier": "T2", "deps": [], "status": "todo"}
    t |= {"acceptance": ["a"], "verify": ["v"], "touches": []}
    assert not errors_for({"tasks": [t | {"needs_local_data": "read"}]})
    assert not errors_for({"tasks": [t]})
    assert errors_for({"tasks": [t | {"needs_local_data": "yes"}]}) == [
        'ERROR X-01: needs_local_data must be true, false or "read"'
    ]


def test_bad_host_entry_is_loud(fx: dict) -> None:
    fx["policy"].write_text(host_block("a", "a:1", local_data="yes"))
    with pytest.raises(hc.HarnessConfigError, match="local_data"):
        hc.load_hosts(fx["policy"])
    fx["policy"].write_text(host_block("a", "a:1", colour="red"))
    with pytest.raises(hc.HarnessConfigError, match="unknown key"):
        hc.load_hosts(fx["policy"])


# --- 5. down host, leases, fencing ----------------------------------------------------------


def test_parallel_poll_one_timeout(fx: dict) -> None:
    # serial polling takes ≥ 2 × timeout; parallel ~1 × timeout, the rest of the bound absorbs a loaded runner
    timeout = 3
    pol = fx["policy"]
    pol.write_text(pol.read_text().replace(f"host_timeout_s = {UP_TIMEOUT_S}", f"host_timeout_s = {timeout}"))
    (fx["dir"] / "a.hang").touch()
    (fx["dir"] / "b.hang").touch()
    t = time.time()
    _, st = hc.Hosts(fx["policy"], "demo").poll()
    assert time.time() - t < 2 * timeout
    assert st["a"]["state"] == st["b"]["state"] == "down"


@pytest.fixture
def repo(fx: dict) -> Path:
    """A loop clone with origin; task X-01 claimed, branch t/X-01-x pushed; builder on host a."""
    tmp = fx["tmp"]
    origin = tmp / "origin.git"
    git(tmp, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp / "work"
    git(tmp, "clone", "-q", str(origin), str(work))
    git(work, "checkout", "-q", "-b", "main")
    vendor(work)
    t = {"id": "X-01", "milestone": "X", "title": "t", "tier": "T2", "deps": [], "status": "claimed"}
    t |= {"claimed_by": "b", "pr": None, "acceptance": ["a"], "verify": ["true"], "touches": ["src/"]}
    (work / "work").mkdir()
    (work / "work/graph.json").write_text(json.dumps({"milestones": ["X"], "tasks": [t]}, indent=2) + "\n")
    (work / ".gitignore").write_text("__pycache__/\n.harness/\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "init")
    git(work, "push", "-q", "origin", "main")
    git(work, "checkout", "-q", "-b", "t/X-01-x")
    (work / "f.txt").write_text("v1\n")
    git(work, "add", "f.txt")
    git(work, "commit", "-qm", "feat: X-01 part 1")
    git(work, "push", "-q", "origin", "t/X-01-x")
    git(work, "checkout", "-q", "main")
    bin_dir = Path(fx["env"]["PATH"].split(":")[0])
    (bin_dir / "gh").write_text("#!/usr/bin/env bash\ntrue\n")
    (bin_dir / "gh").chmod(0o755)
    fx["env"].update(HARNESS_PASEO_PROJECT_ROOT=str(work), HARNESS_ORPHAN_GRACE_MIN="0")
    agents(fx, "a", [{"id": "old1", "name": "demo: X-01 builder", "status": "running", "cwd": "~/wt/x01"}])
    return work


def run(fx: dict, work: Path, script: str) -> str:
    r = subprocess.run(["bash", f"harness/agents/{script}"], cwd=work, env=fx["env"], capture_output=True, text=True)
    return r.stdout + r.stderr


def set_down_since(fx: dict, host: str, ago_s: float) -> None:
    p = fx["home"] / ".demo/state/hosts.json"
    st = json.loads(p.read_text())
    st[host]["down_since"] = time.time() - ago_s
    p.write_text(json.dumps(st))


def test_host_down_resume_other_host(fx: dict, repo: Path) -> None:
    hc.Hosts(fx["policy"], "demo").poll()  # a is up: its builder is remembered
    (fx["dir"] / "a.down").touch()
    out = run(fx, repo, "orphans.sh")  # a just went down: its agent still counts
    assert "RUN" not in calls(fx) and "resume builder started" not in out, out
    set_down_since(fx, "a", 21 * 60)  # grace (20 min) over
    git(repo, "fetch", "-q")
    tip = git(repo, "rev-parse", "origin/t/X-01-x").strip()
    out = run(fx, repo, "orphans.sh")
    assert "resume builder started" in out, out
    lease = json.loads((fx["home"] / ".demo/state/leases/X-01.json").read_text())
    assert (lease["host"], lease["tip"]) == ("b", tip)
    assert lease["stale"] == [{"host": "a", "id": "old1"}]
    log = calls(fx)
    assert "RUN host=b lease_exists=True" in log  # lease written BEFORE the launch
    run_line = next(ln for ln in log.splitlines() if ln.startswith("ARGS --host b:6767 run"))
    assert lease["agent"] in run_line and f"--force-with-lease=t/X-01-x:{tip}" in run_line
    assert "--worktree-mode checkout-branch --branch t/X-01-x" in run_line


@pytest.mark.invariant
def test_lease_write_failure_blocks_resume(fx: dict, repo: Path) -> None:
    hc.Hosts(fx["policy"], "demo").poll()
    (fx["dir"] / "a.down").touch()
    hc.Hosts(fx["policy"], "demo").poll()
    set_down_since(fx, "a", 21 * 60)
    (fx["home"] / ".demo/state/leases").write_text("not a dir")
    out = run(fx, repo, "orphans.sh")
    assert "lease not written" in out, out
    assert "RUN" not in calls(fx)


def test_returning_host_stale_agent_archived(fx: dict, repo: Path) -> None:
    hc.Hosts(fx["policy"], "demo").poll()
    hc.Hosts(fx["policy"], "demo").write_lease("X-01", "b-X-01-o1", "b", "abc")
    agents(fx, "a", [{"id": "old1", "name": "demo: X-01 builder", "status": "running", "cwd": "~/wt"}])
    agents(fx, "b", [{"id": "new1", "name": "demo: X-01 builder", "status": "running", "cwd": "~/wt"}])
    out = run(fx, repo, "reap.sh")
    assert "archived stale X-01 agent old1 on a" in out, out
    log = calls(fx)
    assert "ARGS --host a:6767 archive --force old1" in log
    assert "archive --force new1" not in log


@pytest.mark.invariant
def test_stale_push_rejected(fx: dict, tmp_path: Path) -> None:
    origin = tmp_path / "o.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    stale, resumed = tmp_path / "stale", tmp_path / "resumed"
    git(tmp_path, "clone", "-q", str(origin), str(stale))
    git(stale, "checkout", "-q", "-b", "t/X-01-x")
    (stale / "f").write_text("1")
    git(stale, "add", "f")
    git(stale, "commit", "-qm", "1")
    git(stale, "push", "-q", "-u", "origin", "t/X-01-x")
    base = git(stale, "rev-parse", "HEAD").strip()  # what the stale agent last pushed
    git(tmp_path, "clone", "-q", "-b", "t/X-01-x", str(origin), str(resumed))  # resume from the lease tip
    (resumed / "f").write_text("resumed")
    git(resumed, "commit", "-qam", "resumed")
    git(resumed, "push", "-q", f"--force-with-lease=t/X-01-x:{base}", "origin", "HEAD:t/X-01-x")
    tip = git(resumed, "rev-parse", "HEAD").strip()
    (stale / "f").write_text("stale")
    git(stale, "commit", "-qam", "stale")
    r = subprocess.run(
        ["git", "push", f"--force-with-lease=t/X-01-x:{base}", "origin", "HEAD:t/X-01-x"],
        cwd=stale, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode != 0 and "stale info" in r.stderr
    assert git(stale, "ls-remote", "origin", "t/X-01-x").split()[0] == tip


# --- 6. disk reads per host -----------------------------------------------------------------


@pytest.mark.invariant
def test_unknown_not_clean_orphans(fx: dict, repo: Path) -> None:
    git(repo, "push", "-q", "origin", "--delete", "t/X-01-x")  # nothing pushed
    agents(fx, "a", [{"id": "old1", "name": "demo: X-01 builder", "status": "closed", "cwd": "~/wt/x01"}])
    out = run(fx, repo, "orphans.sh")
    assert "cannot be read" in out and "remote worktree is unknown" in out, out
    g = json.loads(git(repo, "show", "origin/main:work/graph.json"))
    assert g["tasks"][0]["status"] == "claimed"  # no reset to todo, no needs-human
    assert "RUN" not in calls(fx)


@pytest.mark.invariant
def test_orphans_local_host_agent_does_not_end_script(fx: dict, repo: Path) -> None:
    """Last known agent closed on the local host (paseo = ""): orphans.sh must not exit 1 under set -e."""
    fx["policy"].write_text(
        f"[agents]\nmax_builders = 9\nhost_timeout_s = {UP_TIMEOUT_S}\n"
        + host_block("local", "")
        + host_block("b", "b:6767", secret="file:~/.demo/pw-b")
    )
    agents(fx, "local", [{"id": "old1", "name": "demo: X-01 builder", "status": "closed", "cwd": "~/wt/x01"}])
    hc.Hosts(fx["policy"], "demo").poll()  # its listing (the closed builder) is now "known"
    cmd = ["bash", "harness/agents/orphans.sh", "--dry-run"]
    r = subprocess.run(cmd, cwd=repo, env=fx["env"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "X-01 would start a resume builder on t/X-01-x" in r.stdout + r.stderr


@pytest.mark.invariant
def test_unknown_not_clean_reap_keeps_remote_workspace(fx: dict, repo: Path) -> None:
    agents(fx, "a", [])
    ws = [{"workspaceId": "w1", "project": "demo", "isolation": "worktree", "cwd": "~/wt/x01", "name": "w1"}]
    (fx["dir"] / "a.ws").write_text(json.dumps(ws))
    out = run(fx, repo, "reap.sh")
    assert "keep workspace w1 on a (cannot read it)" in out, out
    assert "workspace archive" not in calls(fx)


# --- 7. two hosts listed, single-host path --------------------------------------------------


def test_listing_merges_hosts_and_tags(fx: dict) -> None:
    agents(fx, "a", [{"id": "1", "name": "demo: X-01 builder", "status": "running"}])
    agents(fx, "b", [{"id": "2", "name": "demo: X-02 builder", "status": "idle"}])
    r = sh(fx, "paseo_ls_all --label role=builder")
    assert r.returncode == 0, r.stderr
    assert [(a["id"], a["host"]) for a in json.loads(r.stdout)] == [("1", "a"), ("2", "b")]
    r = sh(fx, 'echo "$BUILDER_CAP $REVIEWER_CAP $(running_with_label builder)"')
    assert r.stdout.strip() == "4 2 1"


def test_single_host_path_calls_local_paseo(fx: dict) -> None:
    fx["policy"].write_text("[agents]\nmax_builders = 3\n")
    r = sh(fx, 'echo "$HOSTS_ON $BUILDER_CAP"; paseo_ls_all --label role=builder >/dev/null; pick_host builder')
    assert r.stdout.split() == ["0", "3"], r.stderr
    assert calls(fx).splitlines() == ["ARGS ls -g --label role=builder --json"]


def test_failed_launch_on_host_logs_reason_without_runpy_warning(fx: dict) -> None:
    """Each failed host launch began with runpy's RuntimeWarning, the reason last."""
    fx["env"]["FAKE_PW"] = "other"  # host b answers AUTH_FAILED
    r = sh(fx, 'paseo_launch ws --on b --title "demo: M0-05 builder" x >/dev/null')
    assert r.returncode != 0
    assert "RuntimeWarning" not in r.stderr
    assert re.search(r"(?m)^\[\d\d:\d\d:\d\d\] launch FAILED: demo: M0-05 builder on b: \S", r.stderr), r.stderr


# --- runtime agent caps ---------------------------------------------------------------


def write_caps(fx: dict, caps: object) -> None:
    p = fx["home"] / ".demo/state/agent-caps.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(caps if isinstance(caps, str) else json.dumps(caps))


def test_caps_file_ceiling_and_missing(fx: dict) -> None:
    full = {"builder": {"cap": 2, "ceiling": 2}, "reviewer": {"cap": 1, "ceiling": 1}}
    assert hc.agent_caps(fx["policy"], "demo") == {"a": full, "b": full}  # no file = git
    write_caps(fx, "not json")
    assert hc.agent_caps(fx["policy"], "demo") == {"a": full, "b": full}
    write_caps(fx, {"a": {"builder": 1, "reviewer": 9}, "b": {"builder": True, "reviewer": -1}, "zz": {}})
    got = hc.agent_caps(fx["policy"], "demo")
    assert got["a"] == {
        "builder": {"cap": 1, "ceiling": 2},
        "reviewer": {"cap": 1, "ceiling": 1},
    }  # 9 clamped
    assert got["b"] == full  # bad entries = git value


def test_caps_shell_rereads_file_each_source(fx: dict) -> None:
    probe = 'echo "$BUILDER_CAP $REVIEWER_CAP"'
    assert sh(fx, probe).stdout.split() == ["4", "2"]
    write_caps(fx, {"a": {"builder": 0}, "b": {"reviewer": 0}})
    assert sh(fx, probe).stdout.split() == ["2", "1"]  # no restart, only the file changed
    write_caps(fx, {"a": {"builder": 2}})  # raised back, up to the ceiling
    assert sh(fx, probe).stdout.split() == ["4", "2"]


def test_caps_no_hosts_local_row_and_env(fx: dict, tmp_path: Path) -> None:
    fx["policy"].write_text("[agents]\nmax_builders = 3\nmax_reviewers = 4\n")
    probe = 'echo "$BUILDER_CAP $REVIEWER_CAP"'
    write_caps(fx, {"local": {"builder": 1, "reviewer": 2}})
    assert sh(fx, probe).stdout.split() == ["1", "2"]
    assert hc.agent_caps(fx["policy"], "demo") == {
        "local": {"builder": {"cap": 1, "ceiling": 3}, "reviewer": {"cap": 2, "ceiling": 4}}
    }
    _, rows = hc.list_agents(fx["policy"], "demo", lambda c: "[]")
    assert [(r["name"], r["caps"]["builder"]) for r in rows] == [("local", {"cap": 1, "ceiling": 3})]
    fx["env"]["HARNESS_MAX_BUILDERS"] = "2"  # env replaces the git ceiling on the no-host path (shell only)
    write_caps(fx, {"local": {"builder": 5}})
    assert sh(fx, probe).stdout.split() == ["2", "4"]
    write_caps(fx, {"local": {"builder": 1}})
    assert sh(fx, probe).stdout.split() == ["1", "4"]


@pytest.mark.invariant
def test_lowered_cap_pick_starts_nothing_kills_nothing(fx: dict) -> None:
    agents(fx, "a", [{"id": "1", "name": "demo: X-01 builder", "status": "running"}])
    agents(fx, "b", [{"id": "2", "name": "demo: X-02 builder", "status": "running"}])
    hs = hc.Hosts(fx["policy"], "demo")
    assert hs.pick("builder")[0] in ("a", "b")
    write_caps(fx, {"a": {"builder": 1}, "b": {"builder": 0}})  # b now below its running count
    host, why = hs.pick("builder")
    assert host is None and "a full" in why and "b full" in why
    assert "archive" not in calls(fx)
    write_caps(fx, {"a": {"builder": 2}})
    assert hs.pick("builder")[0] == "a"


def fake_gh(fx: dict) -> None:
    gh = Path(fx["env"]["PATH"].split(":")[0]) / "gh"
    view = json.dumps({"headRefName": "t/X-01-x", "author": {"login": "me"}})
    gh.write_text(f'#!/usr/bin/env bash\nif [[ "$1 $2" == "pr view" ]]; then echo \'{view}\'; fi\n')
    gh.chmod(0o755)
    fx["env"]["HARNESS_PR_AUTHOR"] = "me"


def test_lowered_all_builders_zero_is_pause_dispatch(fx: dict, repo: Path) -> None:
    fake_gh(fx)
    hc.Hosts(fx["policy"], "demo").poll()
    agents(fx, "a", [])
    write_caps(fx, {"a": {"builder": 0}, "b": {"builder": 0}})
    for script in ("dispatch.sh", "ci_fix.sh 7"):
        r = subprocess.run(["bash", "-c", f"bash harness/agents/{script}"], cwd=repo, env=fx["env"],
                           capture_output=True, text=True)  # fmt: skip
        assert r.returncode == 0 and "paused" in r.stdout, (script, r.stdout + r.stderr)
    assert "RUN" not in calls(fx)
    r = subprocess.run(
        ["bash", "harness/agents/review.sh", "7"], cwd=repo, env=fx["env"], capture_output=True, text=True
    )
    assert "reviewer started: PR #7" in r.stdout, r.stdout + r.stderr  # reviewers untouched
    assert "RUN host=" in calls(fx)


def test_lowered_git_or_env_zero_is_not_pause(fx: dict, repo: Path) -> None:
    fake_gh(fx)
    write_caps(fx, {"a": {"builder": 0}})  # one host only: not every host
    out = run(fx, repo, "dispatch.sh")
    assert "paused" not in out, out
    fx["policy"].write_text("[agents]\nmax_builders = 0\n")  # git zero, no hosts, no local entry
    fx["env"]["HARNESS_MAX_BUILDERS"] = "0"
    out = run(fx, repo, "dispatch.sh")
    assert "paused" not in out and "budget full" in out, out


def test_throughput_counts() -> None:
    def t(i: str, st: str, touches: list[str]) -> dict:
        return {"id": i, "milestone": "X", "tier": "T2", "deps": [], "status": st, "touches": touches}

    g = {"milestones": ["X"], "tasks": [t("X-1", "todo", ["a/"]), t("X-2", "todo", ["b/x.py"]),
                                        t("X-3", "claimed", ["b/"]), t("X-4", "todo", ["c/"])]}  # fmt: skip
    prs = [
        {"ci": "pending", "lane": "agent", "review": "none"},
        {"ci": "green", "lane": "agent", "review": "none"},
        {"ci": "green", "lane": "director", "review": "APPROVE ok"},
        {"ci": "green", "lane": "auto", "review": "none"},
    ]
    prs = [p | {"number": n, "files": ["z.py"]} for n, p in enumerate(prs, 1)]
    assert dash.throughput(g, prs, ["T2"]) == {
        "ready": 2, "held": "1 task held by overlap: 1 by X-3",
        "ci_pending": 1, "on_review": 1, "on_director": 1
    }  # fmt: skip
    g["tasks"][2] |= {"status": "in_review", "pr": 1}  # its PR leaves the b/ it planned alone
    assert dash.throughput(g, prs, ["T2"])["held"] == "" and dash.throughput(g, prs, ["T2"])["ready"] == 3
    assert dash.throughput(g, prs, ["T0"])["ready"] == 0


# --- runtime agent models (dashboard picker) -------------------------------------------------

MODELS_PROBE = (
    'echo "$BUILDER_PROVIDER $BUILDER_THINKING|$REVIEWER_PROVIDER $REVIEWER_THINKING|$FIXER_PROVIDER $FIXER_THINKING"'
)


def write_models(fx: dict, data: dict | str) -> None:
    p = fx["home"] / ".demo/state/agent-models.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else json.dumps(data))


def test_shell_precedence_file_over_git_env_over_file(fx: dict) -> None:
    fx["policy"].write_text(
        '[agents]\nbuilder_provider = "opencode/router/default"\n'
        'reviewer_provider = "opencode/router/model-b"\n'
        'builder_thinking = "medium"\nreviewer_thinking = "low"\n'
    )
    git = "opencode/router/default medium|opencode/router/model-b low|opencode/router/default medium"
    assert sh(fx, MODELS_PROBE).stdout.strip() == git  # no file: git; fixer = builder
    write_models(fx, "not json")
    assert sh(fx, MODELS_PROBE).stdout.strip() == git
    write_models(fx, {"reviewer": {"provider": "omp/router/model-c", "thinking": "xhigh"},
                      "fixer": {"provider": "omp/router/model-d", "thinking": ""},
                      "builder": {"provider": "bad; rm -rf /", "thinking": "x"}})  # fmt: skip
    out = sh(fx, MODELS_PROBE).stdout.strip()
    assert (
        out == "opencode/router/default medium|omp/router/model-c xhigh|omp/router/model-d"
    )  # bad entry = git; empty thinking
    fx["env"]["HARNESS_REVIEWER_PROVIDER"] = "opencode/router/model-d"
    assert sh(fx, MODELS_PROBE).stdout.strip().split("|")[1] == "opencode/router/model-d xhigh"


@pytest.fixture
def models_env(tmp_path, monkeypatch):
    pol = tmp_path / "policy.toml"
    pol.write_text('[agents]\nbuilder_provider = "opencode/router/default"\n')
    monkeypatch.setattr(actions.policy, "POLICY", pol)
    monkeypatch.setattr(actions, "_project", lambda: "demo")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home/.demo/state/agent-models.json"


@pytest.mark.invariant
@pytest.mark.parametrize(
    "body",
    [
        {"role": "planner", "provider": "omp/router/model-d"},
        {"role": "builder", "provider": "omp"},
        {"role": "builder", "provider": "omp/x; rm -rf /"},
        {"role": "builder", "provider": 1},
        {"role": "builder", "provider": "omp/router/model-d", "thinking": "HIGH"},
        {"role": "builder", "provider": "omp/router/model-d", "thinking": "a" * 17},
    ],
)
def test_set_agent_model_refused(models_env, body):
    with pytest.raises(actions.Refused) as e:
        actions.parse_args("set_agent_model", body)
    assert e.value.code == 400


def test_set_agent_model_then_reset(models_env, tmp_path):
    def go(body):
        args = actions.parse_args("set_agent_model", body)
        return actions.run_action("set_agent_model", args, lambda a: "", tmp_path / "audit.log")

    code, res = go({"role": "fixer", "provider": "omp/router/model-d", "thinking": "high"})
    assert (
        code == 200 and res["before"]["source"] == "builder" and res["before"]["provider"] == "opencode/router/default"
    )
    assert res["after"] == {"provider": "omp/router/model-d", "thinking": "high", "source": "runtime"}
    assert json.loads(models_env.read_text()) == {"fixer": {"provider": "omp/router/model-d", "thinking": "high"}}
    code, res = go({"role": "fixer", "provider": ""})
    assert res["after"]["source"] == "builder" and json.loads(models_env.read_text()) == {}
    assert "set_agent_model" in (tmp_path / "audit.log").read_text()


def test_model_catalog_cached_and_failing_provider_absent():
    dash._CATALOG.clear()
    calls = []

    def runner(argv):
        calls.append(argv)
        if argv[3] == "opencode":
            raise subprocess.CalledProcessError(1, argv)
        return json.dumps([{"id": "router/model-d", "thinkingOptionIds": ["auto", "high"]}])

    want = {"omp": [{"id": "omp/router/model-d", "thinking": ["auto", "high"]}]}
    assert dash.model_catalog(runner, now=1000) == want
    assert dash.model_catalog(runner, now=1500) == want and len(calls) == 2  # cached
    dash.model_catalog(runner, now=1700)
    assert len(calls) == 4  # expired after 10 min
    dash._CATALOG.clear()


def test_agent_models_fixer_falls_back_to_builder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    pol = tmp_path / "p.toml"
    pol.write_text('[agents]\nbuilder_provider = "omp/router/default"\nbuilder_thinking = "high"\n')
    got = hc.agent_models(pol, "demo")
    assert got["fixer"] == {"provider": "omp/router/default", "thinking": "high", "source": "builder"}
    pol.write_text(pol.read_text() + 'fixer_provider = "omp/router/model-d"\n')
    got = hc.agent_models(pol, "demo")["fixer"]  # fixer_provider alone keeps builder thinking
    assert got == {"provider": "omp/router/model-d", "thinking": "high", "source": "git"}
    hc.update_agent_model("demo", "builder", "omp/router/model-c", "low")  # runtime builder reaches fixer
    pol.write_text('[agents]\nbuilder_provider = "omp/router/default"\n')
    assert hc.agent_models(pol, "demo")["fixer"] == {
        "provider": "omp/router/model-c",
        "thinking": "low",
        "source": "builder",
    }


@pytest.mark.invariant
def test_shell_fixer_follows_effective_builder(fx: dict) -> None:
    """with no fixer env/file/git entry, fixer = effective BUILDER_* (env included)."""
    fx["policy"].write_text('[agents]\nbuilder_provider = "opencode/router/default"\n')
    fx["env"].update(HARNESS_BUILDER_PROVIDER="omp/router/model-d", HARNESS_BUILDER_THINKING="max")
    assert sh(fx, MODELS_PROBE).stdout.strip().split("|")[2] == "omp/router/model-d max"
    fx["env"].pop("HARNESS_BUILDER_PROVIDER")
    fx["env"].pop("HARNESS_BUILDER_THINKING")
    write_models(fx, {"builder": {"provider": "omp/router/model-c", "thinking": "high"}})
    assert sh(fx, MODELS_PROBE).stdout.strip().split("|")[2] == "omp/router/model-c high"
    write_models(fx, {"fixer": {"provider": "omp/router/model-b", "thinking": "low"}})
    fx["env"]["HARNESS_BUILDER_PROVIDER"] = "omp/router/model-d"  # own fixer entry beats builder env
    assert sh(fx, MODELS_PROBE).stdout.strip().split("|")[2] == "omp/router/model-b low"
