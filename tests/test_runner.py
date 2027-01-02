"""The built-in runner, `harness loop` and `harness setup`, with a real process and real git; only the agent is fake."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import time
from pathlib import Path

import pytest
from test_core_flow import Env, add, e, hub, solo  # noqa: F401  (fixtures)

from harness import runner, setup
from harness.config import AgentsConfig, HarnessConfig, HarnessConfigError

# The prompt is a shell script, so each test says what its agent does.
FAKE_AGENT = '#!/usr/bin/env bash\necho "model=$1"\neval "$2"\n'


@pytest.fixture
def repo(e: Env, hub: Path) -> Path:  # noqa: F811
    (e.tmp / "bin/fake").write_text(FAKE_AGENT)
    (e.tmp / "bin/fake").chmod(0o755)
    (e.tmp / "bin/gh").rename(e.tmp / "bin/gh-prs")
    (e.tmp / "bin/gh").write_text('#!/usr/bin/env bash\n[[ "$1" == auth ]] || exec gh-prs "$@"\n')
    (e.tmp / "bin/gh").chmod(0o755)
    toml = (hub / ".harness.toml").read_text() + '\n[agents.commands]\nfake = "fake -{model} {prompt}"\n'
    pol = (hub / "config/merge_policy.toml").read_text().replace('_provider = "claude"', '_provider = "fake/m1"')
    e.commit(hub, {".harness.toml": toml, "config/merge_policy.toml": pol}, "chore: fake agent")
    e.sh(hub, "git", "push", "-q", "origin", "main")
    return hub


def start(e: Env, repo: Path, prompt: str, *more: str, rc: int = 0) -> str:  # noqa: F811
    where = more or ("--new-branch", "t/M0-01-x")
    out = e.h(
        repo, "runner", "run", "--no-wait", "--title", "acme: M0-01 builder", "--provider", "fake/m1",
        "--label", "role=builder", "--new-workspace", "worktree", *where, prompt, rc=rc,
    )  # fmt: skip
    return out.split()[0] if rc == 0 else out


def ls(e: Env, repo: Path, *a: str) -> list[dict]:  # noqa: F811
    return json.loads(e.h(repo, "runner", "ls", "-g", *a, "--json"))


def until(f, seconds: float = 20):  # noqa: ANN001, ANN201
    end = time.time() + seconds
    while not (got := f()) and time.time() < end:
        time.sleep(0.1)
    assert got
    return got


def closed(e: Env, repo: Path, aid: str) -> dict:  # noqa: F811
    return until(lambda: next((a for a in ls(e, repo) if a["id"] == aid and a["status"] == "closed"), None))


def test_agent_runs_in_the_background_and_can_be_stopped(e: Env, repo: Path) -> None:  # noqa: F811
    with (e.tmp / "loop.lock").open("w") as lock:
        # the loop holds a lock on an open file while it starts agents; an agent that inherited it would block the loop
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.set_inheritable(lock.fileno(), True)
        aid = start(e, repo, "touch wip; sleep 300 & sleep 300")
    with (e.tmp / "loop.lock").open("w") as again:
        fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)
    [a] = ls(e, repo, "--label", "role=builder")
    assert (a["status"], a["id"]) == ("running", aid) and ls(e, repo, "--label", "role=reviewer") == []
    assert e.sh(Path(a["cwd"]), "git", "branch", "--show-current").strip() == "t/M0-01-x"
    assert "is running" in e.h(repo, "runner", "archive", aid, rc=1)
    e.h(repo, "runner", "archive", "--force", aid)
    assert ls(e, repo) == []
    # stopping an agent keeps its files; the worktree goes only when asked
    [w] = json.loads(e.h(repo, "runner", "workspace", "ls", "--json"))
    assert (Path(w["cwd"]) / "wip").exists() and w["project"] == "acme"
    e.h(repo, "runner", "workspace", "archive", w["workspaceId"])
    assert not Path(w["cwd"]).exists()


def test_agent_that_dies_at_once_is_a_failed_launch_and_leaves_nothing(e: Env, repo: Path) -> None:  # noqa: F811
    out = start(e, repo, "echo Please log in; exit 1", rc=1)
    assert "stopped at once: Please log in" in out
    assert ls(e, repo) == [] and "t/M0-01-x" not in e.sh(repo, "git", "branch", "-a")
    closed(e, repo, start(e, repo, "true"))  # so the next pass can try the same branch again


def test_agent_on_an_existing_branch(e: Env, repo: Path) -> None:  # noqa: F811
    e.sh(repo, "git", "push", "-q", "origin", "main:refs/heads/t/M0-02-y")
    on = ("--worktree-mode", "checkout-branch", "--branch", "t/M0-02-y")
    first = start(e, repo, "echo a > a && git add a && git commit -qm a && git push -q; sleep 60", *on)
    until(lambda: "a" in e.sh(repo, "git", "ls-tree", "--name-only", "origin/t/M0-02-y").split())  # plain push works
    second = start(e, repo, "true", *on)  # e.g. a reviewer next to a live builder: must not share its files
    cwd = {a["id"]: Path(a["cwd"]) for a in ls(e, repo)}
    assert cwd[first] != cwd[second] and e.sh(cwd[second], "git", "branch", "--show-current").strip() == ""
    e.h(repo, "runner", "archive", "--force", first)
    third = start(e, repo, "test -f a", *on)  # the builder is gone and left nothing behind: go on where it was
    assert Path(closed(e, repo, third)["cwd"]) == cwd[first]


def test_unpushed_commits_are_never_reset(e: Env, repo: Path) -> None:  # noqa: F811
    closed(e, repo, start(e, repo, "git commit -q --allow-empty -m precious"))
    assert "already exists with other commits" in start(e, repo, "true", rc=1)
    assert "precious" in e.sh(repo, "git", "log", "--format=%s", "t/M0-01-x")


def test_loop_builds_a_task_without_paseo(e: Env, repo: Path) -> None:  # noqa: F811
    """`harness loop once` to an open PR, by an agent that knows only what the loop tells it."""
    add(e, repo)
    (e.tmp / "bin/fake").write_text(
        '#!/usr/bin/env bash\nset -e\nid=$(grep -oE "M0-[0-9]+" <<<"$2" | head -1)\nscripts/harness start "$id"\n'
        "echo hello > app.txt; git add -A; git commit -qm hello\nscripts/harness finish --note done\n"
    )
    (e.tmp / "bin/paseo").write_text("#!/usr/bin/env bash\ntouch $HOME/paseo-was-called\nexit 1\n")
    (e.tmp / "bin/paseo").chmod(0o755)
    out = e.h(repo, "loop", "once", HARNESS_PR_AUTHOR="t")
    assert "builder started: M0-01" in out and "WARN" not in out, out
    log = next((e.tmp / "home/.acme/agents").glob("*.log"))
    until(lambda: e.task(repo, "M0-01")["status"] == "in_review" or "ERROR" in log.read_text(), 60)
    assert e.task(repo, "M0-01")["status"] == "in_review", log.read_text()
    assert e.prs() and not (e.tmp / "home/paseo-was-called").exists()
    # once the agent is done its worktree and record are cleaned up by the loop's own rules
    until(lambda: ls(e, repo)[0]["status"] == "closed")
    e.sh(e.tmp / "home/.acme/loop/acme", "bash", "harness/agents/reap.sh", HARNESS_PR_AUTHOR="t")
    assert ls(e, repo) == []


def test_loop_start_and_stop(e: Env, repo: Path) -> None:  # noqa: F811
    tab = e.tmp / "crontab"
    (e.tmp / "bin/crontab").write_text(
        f'#!/usr/bin/env bash\nif [[ "$1" == -l ]]; then cat {tab} 2>/dev/null; else cat > {tab}.new; mv {tab}.new {tab}; fi\n'
    )
    (e.tmp / "bin/crontab").chmod(0o755)
    tab.write_text("0 1 * * * mine\n")
    assert "--yes" in e.h(repo, "loop", "start", rc=1)  # never starts agents without a yes
    assert "without asking" in e.h(repo, "loop", "start", "--yes")
    mine, line = tab.read_text().splitlines()
    assert mine == "0 1 * * * mine" and "merge_loop.sh" in line and f"{e.tmp / 'bin'}:" in line
    assert (e.tmp / "home/.acme/loop/acme/.harness.toml").exists()
    assert "on, every 5 min" in e.h(repo, "loop", "status")
    e.h(repo, "loop", "stop")
    assert tab.read_text() == "0 1 * * * mine\n" and "off" in e.h(repo, "loop", "status")


def test_commands_leave_out_what_is_not_set() -> None:
    cfg = HarnessConfig(agents=AgentsConfig(commands={"mine": "mycli --model={model} --yes {prompt}", "bad": "x"}))
    claude = runner.agent_argv(cfg, "claude", "", "do {model} it")
    assert claude == ["claude", "-p", "--permission-mode", "bypassPermissions", "do {model} it"]
    assert runner.agent_argv(cfg, "omp/router/m", "high", "p")[3:7] == ["--model", "router/m", "--thinking", "high"]
    assert runner.agent_argv(cfg, "mine", "high", "p") == ["mycli", "--yes", "p"]
    for name in ("bad", "nope"):
        with pytest.raises(HarnessConfigError):
            runner.agent_argv(cfg, name, "", "p")


def test_setup_shows_what_it_would_install_and_asks(e: Env, repo: Path) -> None:  # noqa: F811
    bare = e.tmp / "bare"  # a machine with little on it
    bare.mkdir()
    for t in ("git", "bash", "env", "cat", "python3", "curl", "perl", "dirname", "readlink"):
        (bare / t).symlink_to(shutil.which(t) or f"/usr/bin/{t}")
    (bare / "apt-get").write_text("#!/bin/bash\nexit 1\n")
    (bare / "apt-get").chmod(0o755)
    out = e.h(repo, "setup", "--agent", "codex", rc=1, PATH=str(bare))
    assert (
        "apt-get install -y cron gh jq util-linux" in out
        and "nodejs.org" in out
        and "npm install -g --prefix ~/.local @openai/codex" in out
    )
    assert "nothing installed" in out and "fake/m1" in (repo / "config/merge_policy.toml").read_text()


def test_setup_checks_that_the_agent_answers(e: Env, repo: Path) -> None:  # noqa: F811
    for name, body in (("codex", "echo READY"), ("claude", "echo 'Invalid API key' >&2; exit 1"), ("crontab", "true")):
        (e.tmp / "bin" / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (e.tmp / "bin" / name).chmod(0o755)
    before = (repo / "config/merge_policy.toml").read_text()
    out = e.h(repo, "setup", "--agent", "codex")
    assert "codex answers" in out and "commit and push" in out
    assert (repo / "config/merge_policy.toml").read_text() == before.replace('"fake/m1"', '"codex"')
    out = e.h(repo, "setup", "--agent", "claude", rc=1)
    assert "Invalid API key" in out and "log in: run `claude` once" in out


def test_labels_are_created_once_and_doctor_names_missing_ones(e: Env, repo: Path) -> None:  # noqa: F811
    """Without `director-approved` on GitHub nobody can approve the first director-lane PR."""
    (e.tmp / "bin/fake").write_text("#!/usr/bin/env bash\necho READY\n")
    (e.tmp / "bin/crontab").write_text("#!/usr/bin/env bash\n[[ $1 == -l ]] || cat > /dev/null\n")
    (e.tmp / "bin/crontab").chmod(0o755)
    have = e.tmp / "prs.json.labels"
    have.write_text("bug\nPlan\n")
    out = e.h(repo, "doctor", "--quick")
    assert "labels missing on GitHub: director-approved, needs-director" in out and "fix: harness setup" in out
    assert "403" in e.h(repo, "setup", rc=1, GH_READ_ONLY="1")
    assert "created labels on GitHub: director-approved" in e.h(repo, "setup")
    names = have.read_text().split()
    assert {"bug", "Plan", "director-approved", "needs-human", "automerged", "tier:T2"} <= set(names)
    assert "plan" not in names and len(names) == len(set(names))  # GitHub ignores case
    assert "created labels" not in e.h(repo, "setup") and have.read_text().split() == names
    assert "GitHub has the labels" in e.h(repo, "doctor", "--quick")
    have.write_text("")
    assert "created labels" in e.h(repo, "loop", "start", "--yes")  # the repo got to GitHub after setup
    e.sh(repo, "git", "remote", "remove", "origin")
    assert "later   the PR labels" in e.h(repo, "setup")


def test_set_key_adds_a_missing_section(tmp_path: Path) -> None:
    f = tmp_path / "a.toml"
    f.write_text('[project]\nname = "x"  # keep\n')
    assert setup.set_key(f, "agents", "runner", "paseo") and not setup.set_key(f, "agents", "runner", "paseo")
    assert setup.set_key(f, "project", "name", "y")
    assert f.read_text().startswith('[project]\nname = "y"  # keep\n') and '[agents]\nrunner = "paseo"' in f.read_text()


def test_a_mac_with_an_old_node_gets_homebrews(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, body in (("node", "echo v20.1.0"), ("npm", ""), ("brew", 'echo "$*" >>$HOME/brewed; echo /opt/node')):
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(setup.sys, "platform", "darwin")
    monkeypatch.setattr(setup.shutil, "which", lambda t: None if t in ("paseo", "codex") else f"/bin/{t}")
    cmds = setup.plan("codex", True)
    assert not any("linux" in c for c in cmds) and cmds[1:] == [setup.AGENTS["codex"], setup.PASEO]
    setup.subprocess.run(["bash", "-c", cmds[0]], check=True)
    assert (tmp_path / "brewed").read_text().startswith("install node\n")
    assert (tmp_path / ".local/bin/node").readlink() == Path("/opt/node/bin/node")
