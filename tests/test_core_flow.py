"""The whole task cycle through the real CLI, in throwaway repos: solo, GitHub (fake `gh`), adoption, CI, upgrade."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

FAKE_GH = r"""#!/usr/bin/env python3
# PRs live in $GH_STATE as {number: {head, state, body, title}}
import json, os, sys
from pathlib import Path
f = Path(os.environ["GH_STATE"]); prs = json.loads(f.read_text()) if f.exists() else {}
a = sys.argv[1:]
opt = lambda k: a[a.index(k) + 1] if k in a else None
if a[:2] == ["pr", "list"]:
    hits = [n for n, p in prs.items() if p["head"] == opt("--head") and p["state"] == "OPEN"]
    print(hits[0] if hits else "")
elif a[:2] == ["pr", "create"]:
    n = str(len(prs) + 1)
    prs[n] = {"head": opt("--head"), "state": "OPEN", "body": opt("--body"), "title": opt("--title")}
    f.write_text(json.dumps(prs)); print(f"https://github.com/o/acme/pull/{n}")
elif a[:2] == ["pr", "view"]:
    print(json.dumps({"state": prs[a[2]]["state"]}))
elif a[:2] == ["pr", "comment"]:
    prs[a[2]].setdefault("comments", []).append(opt("--body")); f.write_text(json.dumps(prs))
elif a[:2] == ["run", "list"]:
    print(json.dumps([{"status": "completed", "conclusion": os.environ.get("GH_MAIN_CI", "success")}]))
elif a[:2] == ["label", "list"]:
    print(Path(f"{f}.labels").read_text() if Path(f"{f}.labels").exists() else "")
elif a[:2] == ["label", "create"]:
    if os.environ.get("GH_READ_ONLY"):
        sys.exit("HTTP 403: Resource not accessible")
    with Path(f"{f}.labels").open("a") as out:
        out.write(a[2] + "\n")
elif a[0] == "api":
    sys.exit("fake gh: no api")
else:
    sys.exit(f"fake gh: unexpected {a}")
"""


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        (tmp / "home").mkdir()
        (tmp / "bin").mkdir()
        gh = tmp / "bin" / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "GIT_", "AGENT_ID"))} | {
            "HOME": str(tmp / "home"),
            "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
            "GH_STATE": str(tmp / "prs.json"),
            "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "AGENT_ID": "bot",
        }
        (tmp / "gitconfig").write_text("[user]\n  name = t\n  email = t@t\n[init]\n  defaultBranch = main\n")

    def sh(self, cwd: Path, *cmd: str, rc: int | None = 0, **env: str) -> str:
        r = subprocess.run(cmd, cwd=cwd, env=self.env | env, capture_output=True, text=True)
        out = r.stdout + r.stderr
        assert rc is None or r.returncode == rc, f"{cmd} -> {r.returncode}\n{out}"
        return out

    def installed(self, cwd: Path, *a: str, rc: int = 0) -> str:
        """The `harness` command as `uv tool install` provides it."""
        code = "import sys; from harness.__main__ import cli; sys.exit(cli())"
        return self.sh(cwd, sys.executable, "-P", "-c", code, *a, rc=rc, PYTHONPATH=str(ROOT))

    def h(self, repo: Path, *a: str, rc: int = 0, **env: str) -> str:
        return self.sh(repo, "scripts/harness", *a, rc=rc, **env)

    def commit(self, repo: Path, files: dict[str, str], msg: str = "work") -> None:
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        self.sh(repo, "git", "add", "-A")
        self.sh(repo, "git", "commit", "-qm", msg)

    def task(self, repo: Path, tid: str) -> dict:
        ref = "origin/main" if self.sh(repo, "git", "remote").strip() else "main"
        self.sh(repo, "git", "fetch", "-q", "--all")
        return next(
            t for t in json.loads(self.sh(repo, "git", "show", f"{ref}:work/graph.json"))["tasks"] if t["id"] == tid
        )

    def prs(self) -> dict:
        return json.loads((self.tmp / "prs.json").read_text())


@pytest.fixture
def e(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.fixture
def solo(e: Env) -> Path:
    e.installed(e.tmp, "init", "acme")
    return e.tmp / "acme"


@pytest.fixture
def hub(e: Env, solo: Path) -> Path:
    """The same repo with an origin that looks like GitHub (its path contains github.com)."""
    origin = e.tmp / "github.com" / "acme.git"
    e.sh(e.tmp, "git", "clone", "-q", "--bare", str(solo), str(origin))
    e.sh(solo, "git", "remote", "add", "origin", str(origin))
    e.sh(solo, "git", "fetch", "-q", "origin")
    return solo


def add(e: Env, repo: Path, title: str = "Say hello", verify: str = "grep hello app.txt", *more: str) -> None:
    e.h(repo, "add", title, "--accept", "app says hello", "--verify", verify, *more)


def test_new_repo_is_green_and_lean(e: Env, solo: Path) -> None:
    assert e.sh(solo, "git", "status", "--porcelain") == ""
    assert "check ok" in e.sh(solo, "bash", "scripts/check.sh")
    assert "0 errors" in e.h(solo, "doctor")
    assert not (solo / "harness/templates").exists()
    assert (solo / "scripts/agents/merge_loop.sh").exists() and "[agents]" in (
        solo / "config/merge_policy.toml"
    ).read_text()
    assert "{{" not in (solo / ".harness.toml").read_text() + (solo / "AGENTS.md").read_text()
    out = e.h(solo, "loop", "start", "--yes", rc=1)  # says what is missing instead of starting half a loop
    assert "no GitHub remote" in out and "gh repo create" in out, out


def test_solo_cycle_needs_evidence_then_approval_then_lands(e: Env, solo: Path) -> None:
    add(e, solo)
    out = e.h(solo, "start")
    assert "app says hello" in out and "grep hello app.txt" in out
    assert e.sh(solo, "git", "branch", "--show-current").strip() == "t/M0-01-say-hello"
    assert e.sh(solo, "git", "status", "--porcelain") == ""
    assert "no commits" in e.h(solo, "finish", rc=3)

    e.commit(solo, {"app.txt": "bye\n"})
    assert "verify failed" in e.h(solo, "finish", rc=1)
    assert e.task(solo, "M0-01")["status"] == "claimed"

    e.commit(solo, {"app.txt": "hello\n"})
    assert "lane agent" in e.h(solo, "finish")
    assert e.task(solo, "M0-01")["status"] == "in_review"

    assert "needs approval" in e.h(solo, "land", "M0-01", rc=3)
    e.sh(solo, "git", "switch", "-q", "main")
    e.h(solo, "land", "M0-01", "--approved-by", "ana")
    assert e.task(solo, "M0-01")["status"] == "done"
    assert (solo / "app.txt").read_text() == "hello\n"
    assert "Approved-by: ana" in e.sh(solo, "git", "log", "-3", "--format=%B")
    assert e.sh(solo, "git", "status", "--porcelain") == ""


def test_land_rechecks_on_top_of_main_and_undoes_cleanly(e: Env, solo: Path) -> None:
    """Two changes that pass alone but not together must not both land."""
    add(e, solo, "One flag", "test $(ls flags | wc -l) -le 1", "--touches", "flags/a")
    e.h(solo, "start")
    e.commit(solo, {"flags/a": "1\n"})
    e.h(solo, "finish")
    e.sh(solo, "git", "switch", "-q", "main")
    e.commit(solo, {"flags/b": "1\n"}, "someone else's flag")
    head = e.sh(solo, "git", "rev-parse", "HEAD")
    assert "on top of current main" in e.h(solo, "land", "M0-01", "--approved-by", "ana", rc=1)
    assert e.sh(solo, "git", "rev-parse", "HEAD") == head
    assert e.sh(solo, "git", "status", "--porcelain") == ""
    assert not (solo / "flags/a").exists()


def test_land_uses_mains_policy_even_when_run_from_the_branch(e: Env, solo: Path) -> None:
    add(e, solo)
    e.h(solo, "start")
    pol = re.sub(r'lane = "\w+"', 'lane = "auto"', (solo / "config/merge_policy.toml").read_text())
    e.commit(solo, {"app.txt": "hello\n", "config/merge_policy.toml": pol})
    e.h(solo, "finish")
    assert "the Director" in e.h(solo, "land", "M0-01", rc=3)


def test_evidence_is_tied_to_the_commit(e: Env, solo: Path) -> None:
    add(e, solo)
    e.h(solo, "start")
    e.commit(solo, {"app.txt": "hello\n"})
    e.h(solo, "verify")
    assert "running verify" not in e.h(solo, "finish")  # evidence for this commit is reused
    e.commit(solo, {"app.txt": "bye\n"})
    assert "running verify" in e.h(solo, "finish", rc=1)


def test_verify_kills_a_command_that_hangs(e: Env, solo: Path) -> None:
    add(e, solo, "Hang", "sleep 60 & sleep 60")
    e.h(solo, "start")
    assert "timed out" in e.h(solo, "verify", "--ci", "--timeout", "1", rc=1)


def test_github_cycle_opens_pr_and_sync_marks_done(e: Env, hub: Path) -> None:
    add(e, hub)
    e.h(hub, "start")
    e.commit(hub, {"app.txt": "hello\n"}, "feat: hello")
    e.h(hub, "finish", "--note", "Greets the user")
    pr = e.prs()["1"]
    assert pr["head"] == "t/M0-01-say-hello" and pr["title"] == "M0-01: Say hello"
    for part in ("Greets the user", "- [ ] app says hello", "grep hello app.txt", "How to revert", "**agent**"):
        assert part in pr["body"]
    t = e.task(hub, "M0-01")
    assert (t["status"], t["pr"]) == ("in_review", 1)

    e.commit(hub, {"app.txt": "hello!\n"}, "fix: review")
    e.h(hub, "finish")
    assert len(e.prs()) == 1 and len(e.prs()["1"]["comments"]) == 1  # updated, not duplicated

    assert "nothing to update" in e.h(hub, "sync")
    prs = e.prs()
    prs["1"]["state"] = "MERGED"
    (e.tmp / "prs.json").write_text(json.dumps(prs))
    assert "M0-01 done" in e.h(hub, "sync")
    assert e.task(hub, "M0-01")["status"] == "done"
    assert "merge the PR there" in e.h(hub, "land", "M0-01", rc=2)


def test_two_agents_cannot_claim_one_task(e: Env, hub: Path) -> None:
    add(e, hub)
    other = e.tmp / "other"
    e.sh(e.tmp, "git", "clone", "-q", str(e.tmp / "github.com/acme.git"), str(other))
    e.h(hub, "start", AGENT_ID="one")
    assert "claimed by one" in e.h(other, "start", "M0-01", rc=3, AGENT_ID="two")
    assert "no ready task" in e.h(other, "start", rc=3, AGENT_ID="two")


def test_resume_continues_someone_elses_pushed_branch(e: Env, hub: Path) -> None:
    add(e, hub)
    e.h(hub, "start", AGENT_ID="one")
    e.commit(hub, {"app.txt": "hel\n"}, "wip: half done")
    e.sh(hub, "git", "push", "-q", "-u", "origin", "HEAD")
    other = e.tmp / "other"
    e.sh(e.tmp, "git", "clone", "-q", str(e.tmp / "github.com/acme.git"), str(other))
    out = e.h(other, "start", "M0-01", "--resume", AGENT_ID="two")
    assert "wip: half done" in out
    assert (other / "app.txt").read_text() == "hel\n"
    assert e.task(other, "M0-01")["claimed_by"] == "two"


def test_start_keeps_uncommitted_work(e: Env, solo: Path) -> None:
    add(e, solo)
    (solo / "notes.txt").write_text("mine\n")
    assert "uncommitted" in e.h(solo, "start", rc=3)
    assert e.task(solo, "M0-01")["status"] == "todo"


def ci(
    e: Env, repo: Path, job: str, labels: str = "", branch: str = "", event: str = "opened"
) -> subprocess.CompletedProcess:
    """Run one job of the generated workflow the way GitHub does: on the merge of the branch into main."""
    import yaml

    n = len(list(e.tmp.glob("runner*")))
    (e.tmp / f"runner{n}").mkdir()
    merge = e.tmp / f"merge{n}"
    branch = branch or e.sh(repo, "git", "branch", "--show-current").strip()
    e.sh(repo, "git", "fetch", "-q", "origin")
    e.sh(repo, "git", "worktree", "add", "-q", "--detach", str(merge), "origin/main")
    e.sh(merge, "git", "merge", "-q", "--no-ff", "-m", "merge", e.sh(repo, "git", "rev-parse", "HEAD").strip())
    wf = yaml.safe_load((merge / ".github/workflows/harness.yml").read_text())
    env = e.env | {
        "RUNNER_TEMP": str(e.tmp / f"runner{n}"),
        "GITHUB_STEP_SUMMARY": str(e.tmp / "summary"),
        "BRANCH": branch,
        "LABELS": labels,
        "PLAN": str("plan" in labels.split(",")).lower(),
        "PR": "true",
    }
    out = ""
    for step in wf["jobs"][job]["steps"]:
        if "run" not in step or ("synchronize" in step.get("if", "") and event != "synchronize"):
            continue
        r = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step["run"]], cwd=merge, env=env, capture_output=True, text=True
        )
        out += r.stdout + r.stderr
        if r.returncode:
            break
    return subprocess.CompletedProcess([], r.returncode, out, "")


def test_ci_judges_a_pr_with_the_base_branch_rules(e: Env, hub: Path) -> None:
    """A PR that weakens its task, the gate setting and the harness code is still judged by the base's copies."""
    add(e, hub)
    e.h(hub, "start")
    assert ci(e, hub, "ci").returncode == 1  # nothing built yet
    g = json.loads((hub / "work/graph.json").read_text())
    g["tasks"][0]["verify"] = ["true"]
    evil = "import sys\nprint('PWNED')\nsys.exit(0)\n"
    files = {
        "app.txt": "bye\n",
        "work/graph.json": json.dumps(g),
        "harness/__main__.py": evil,
        "harness/verify.py": evil,
    }
    e.commit(hub, files | {"json.py": evil})
    r = ci(e, hub, "ci")
    assert r.returncode == 1 and "grep hello app.txt" in r.stdout and "PWNED" not in r.stdout, r.stdout
    r = ci(e, hub, "pr-guards")
    assert r.returncode == 1 and "work/graph.json: changed on this branch" in r.stdout and "PWNED" not in r.stdout, (
        r.stdout
    )


def test_ci_passes_honest_work_and_waits_for_the_director_when_needed(e: Env, hub: Path) -> None:
    add(e, hub)
    e.h(hub, "start")
    e.commit(hub, {"app.txt": "hello\n"})
    for job in ("ci", "pr-guards"):
        r = ci(e, hub, job)
        assert r.returncode == 0, r.stdout
    e.commit(hub, {"scripts/check.sh": "true\n"}, "loosen the gate")
    assert "needs the Director" in ci(e, hub, "pr-guards").stdout
    assert ci(e, hub, "pr-guards").returncode == 1
    assert ci(e, hub, "pr-guards", "director-approved").returncode == 0
    assert ci(e, hub, "pr-guards", "director-approved,do-not-merge").returncode == 1


def test_ci_fails_when_the_policy_cannot_be_read(e: Env, hub: Path) -> None:
    e.commit(hub, {"config/merge_policy.toml": "not toml ["})
    e.sh(hub, "git", "push", "-q", "origin", "main")
    e.sh(hub, "git", "switch", "-qc", "notes")
    e.commit(hub, {"docs/a.md": "x\n"})
    assert ci(e, hub, "pr-guards").returncode != 0


def test_ci_runs_the_gate_the_base_configures(e: Env, hub: Path) -> None:
    """The gate moved from check.sh to another command: CI must follow without an edit to the workflow."""
    cfg = (hub / ".harness.toml").read_text().replace('cmd = "bash scripts/check.sh"', 'cmd = "bash strict.sh"')
    e.commit(hub, {".harness.toml": cfg, "strict.sh": "echo STRICT; exit 1\n"})
    e.sh(hub, "git", "push", "-q", "origin", "main")
    e.sh(hub, "git", "switch", "-qc", "notes")
    e.commit(hub, {"docs/a.md": "x\n"})
    r = ci(e, hub, "ci")
    assert r.returncode == 1 and "STRICT" in r.stdout, r.stdout


@pytest.mark.parametrize("name", ["t/M0-01x-pay", "t/m0-01-pay", "t/M0-77-x"])
def test_ci_rejects_a_task_branch_that_names_no_task(e: Env, hub: Path, name: str) -> None:
    add(e, hub, "Pay", "false", "--tier", "T0")
    e.sh(hub, "git", "fetch", "-q")
    e.sh(hub, "git", "switch", "-qc", name, "origin/main")
    e.commit(hub, {"docs/a.md": "x\n"})
    r = ci(e, hub, "ci")
    assert r.returncode != 0 and "names no task" in r.stdout, r.stdout


def test_branch_names_cannot_lower_the_lane(e: Env, hub: Path) -> None:
    add(e, hub, "Pay", "false", "--tier", "T0")
    add(e, hub, "Report", "false", "--tier", "T1")
    e.sh(hub, "git", "pull", "-q", "origin", "main")
    e.sh(hub, "git", "switch", "-qc", "work")
    e.commit(hub, {"docs/a.md": "x\n"})

    def lane(branch: str) -> str:
        return json.loads(e.h(hub, "classify", "--branch", branch, "--json"))["lane"]

    assert lane("t/M0-01-pay") == lane("t-m0-01-pay") == "director"
    assert lane("t/M0-02-report") == "agent"  # T1 always gets a reviewer, even for a docs diff
    assert lane("fix-pay") == "agent"  # belongs to no task


def test_moving_files_away_and_odd_names_meet_the_rules(e: Env, hub: Path) -> None:
    e.commit(hub, {"tests/test_a.txt": "x\n" * 100, "docs/sub/x.py": "x = 1\n" * 30})
    e.sh(hub, "git", "push", "-q", "origin", "main")

    def lane_after(*cmd: str) -> str:
        e.sh(hub, "git", "switch", "-qC", "work", "origin/main")
        e.sh(hub, *cmd)
        e.sh(hub, "git", "add", "-A")
        e.sh(hub, "git", "commit", "-qm", "move")
        return json.loads(e.h(hub, "classify", "--json"))["lane"]

    assert lane_after("git", "mv", ".github/workflows/harness.yml", "docs/old-ci.md") == "director"
    assert lane_after("git", "mv", "tests/test_a.txt", "docs/a.txt") == "director"  # test deletion
    assert lane_after("git", "mv", "docs/sub/x.py", "harness/x.py") == "director"
    assert lane_after("touch", ".github/\u00e9.yml") == "director"


def test_only_a_plan_pr_may_touch_the_graph(e: Env, hub: Path) -> None:
    add(e, hub, "Pay", "false", "--tier", "T0")
    e.sh(hub, "git", "pull", "-q", "origin", "main")
    e.sh(hub, "git", "switch", "-qc", "notes")
    g = json.loads((hub / "work/graph.json").read_text())
    g["tasks"][0]["status"] = "done"
    e.commit(hub, {"work/graph.json": json.dumps(g)})
    assert ci(e, hub, "pr-guards").returncode == 1
    assert "needs the Director" in ci(e, hub, "pr-guards", "plan").stdout
    assert ci(e, hub, "pr-guards", "plan,director-approved").returncode == 0


def test_ci_does_not_blame_a_stale_branch_for_new_tasks(e: Env, hub: Path) -> None:
    add(e, hub)
    e.h(hub, "start")
    e.commit(hub, {"app.txt": "hello\n"})
    add(e, hub, "Added later")
    r = ci(e, hub, "pr-guards")
    assert r.returncode == 0, r.stdout


def test_finish_and_land_refuse_a_branch_that_edits_the_graph(e: Env, solo: Path) -> None:
    add(e, solo)
    add(e, solo, "Pay", "false", "--tier", "T0")
    e.h(solo, "start", "M0-01")
    e.commit(solo, {"app.txt": "hello\n"})
    e.h(solo, "finish")
    g = json.loads((solo / "work/graph.json").read_text())
    g["tasks"][1] |= {"tier": "T3", "verify": ["true"]}
    e.commit(solo, {"work/graph.json": json.dumps(g)})
    assert "edits the task graph" in e.h(solo, "finish", rc=1)
    assert "edits the task graph" in e.h(solo, "land", "M0-01", "--approved-by", "ana", rc=1)
    assert e.task(solo, "M0-02")["tier"] == "T0"


@pytest.fixture
def pair(e: Env, solo: Path) -> tuple[Path, Path]:
    """Two clones of a non-GitHub origin, so `land` applies."""
    origin = e.tmp / "origin.git"
    e.sh(e.tmp, "git", "clone", "-q", "--bare", str(solo), str(origin))
    e.sh(solo, "git", "remote", "add", "origin", str(origin))
    e.sh(solo, "git", "fetch", "-q", "origin")
    e.sh(e.tmp, "git", "clone", "-q", str(origin), str(e.tmp / "b"))
    return solo, e.tmp / "b"


def test_land_takes_origins_newer_version_of_the_branch(e: Env, pair: tuple[Path, Path]) -> None:
    a, b = pair
    add(e, a, "G", "test -f g")
    e.h(a, "start")
    e.commit(a, {"g": "bug\n"})
    e.h(a, "finish")
    e.h(b, "start", "M0-01", "--resume")
    e.commit(b, {"g": "fixed\n"})
    e.h(b, "finish")
    e.h(a, "land", "M0-01", "--approved-by", "r")
    assert e.sh(a, "git", "show", "origin/main:g") == "fixed\n"


def test_land_never_publishes_local_commits_or_trusts_local_policy(e: Env, pair: tuple[Path, Path]) -> None:
    a, _ = pair
    add(e, a)
    e.h(a, "start")
    e.commit(a, {"app.txt": "hello\n"})
    e.h(a, "finish")
    e.sh(a, "git", "switch", "-q", "main")
    pol = re.sub(r'lane = "\w+"', 'lane = "auto"', (a / "config/merge_policy.toml").read_text())
    e.commit(a, {"config/merge_policy.toml": pol, "wip": "x\n"}, "local wip")
    assert "needs approval" in e.h(a, "land", "M0-01", rc=3)
    out = e.h(a, "land", "M0-01", "--approved-by", "r")
    assert "was not updated" in out
    log = e.sh(a, "git", "log", "origin/main", "--format=%s")
    assert "local wip" not in log and "M0-01: Say hello" in log
    assert "local wip" in e.sh(a, "git", "log", "main", "--format=%s")  # and nothing of yours is lost


def test_land_survives_a_claim_made_while_its_checks_run(e: Env, pair: tuple[Path, Path]) -> None:
    a, b = pair
    add(e, a, "Slow", f"cd {b} && AGENT_ID=other scripts/harness start M0-02 --agent other || true")
    add(e, a, "Other", "true")
    e.h(a, "start", "M0-01")
    e.commit(a, {"s": "1\n"})
    ev = json.loads(e.h(a, "graph", "show", "M0-02"))
    assert ev["status"] == "todo"
    # finish without running the claiming command: write the evidence it would produce, then let `land` run it
    e.h(a, "graph", "status", "M0-01", "in_review")
    e.sh(a, "git", "push", "-q", "-u", "origin", "HEAD")
    e.h(a, "land", "M0-01", "--approved-by", "r")
    assert e.task(a, "M0-01")["status"] == "done" and e.task(a, "M0-02")["status"] == "claimed"
    assert e.sh(a, "git", "show", "origin/main:s") == "1\n"


def test_failed_land_leaves_your_checkout_alone(e: Env, solo: Path) -> None:
    """The check writes to a merged file and fails; the branch tracks a file you have as an ignored one."""
    add(e, solo, "Env", "echo more >> f; test ! -f .env || exit 1")
    e.commit(solo, {".gitignore": (solo / ".gitignore").read_text() + ".env\n"})
    e.h(solo, "start")
    (solo / "f").write_text("1\n")
    (solo / ".env").write_text("theirs\n")
    e.sh(solo, "git", "add", "-f", "f", ".env")
    e.sh(solo, "git", "commit", "-qm", "adds .env")
    e.h(solo, "graph", "status", "M0-01", "in_review")
    e.sh(solo, "git", "switch", "-q", "main")
    (solo / ".env").write_text("SECRET=mine\n")
    head = e.sh(solo, "git", "rev-parse", "main~1")
    e.h(solo, "land", "M0-01", "--approved-by", "r", rc=1)
    assert (solo / ".env").read_text() == "SECRET=mine\n"
    assert e.sh(solo, "git", "status", "--porcelain") == "" and e.sh(solo, "git", "rev-parse", "main~1") == head
    assert len(e.sh(solo, "git", "worktree", "list").splitlines()) == 1


def test_land_stops_before_overwriting_an_ignored_file(e: Env, solo: Path) -> None:
    add(e, solo, "Env", "true")
    e.commit(solo, {".gitignore": (solo / ".gitignore").read_text() + ".env\ndata\n"})
    e.h(solo, "start")
    (solo / ".env").write_text("theirs\n")
    e.sh(solo, "git", "add", "-f", ".env")
    e.sh(solo, "git", "commit", "-qm", "adds .env")
    e.h(solo, "finish")
    e.sh(solo, "git", "switch", "-q", "main")
    (solo / ".env").write_text("SECRET=mine\n")
    assert "in the way" in e.h(solo, "land", "M0-01", "--approved-by", "r", rc=3)
    assert (solo / ".env").read_text() == "SECRET=mine\n"
    assert e.task(solo, "M0-01")["status"] == "in_review"


def test_risky_tasks_need_an_approved_contract(e: Env, solo: Path) -> None:
    add(e, solo, "Pay", "true", "--tier", "T0")
    e.h(solo, "start")
    c = solo / "work/contracts/M0-01.md"
    e.commit(solo, {"docs/a.md": "x\n"})
    assert "CONTRACT APPROVED" in e.h(solo, "finish", rc=3)  # the template's hint text is no approval
    e.commit(solo, {str(c.relative_to(solo)): c.read_text() + "Code once CONTRACT APPROVED is here.\n"})
    assert "CONTRACT APPROVED" in e.h(solo, "finish", rc=3)  # nor is the phrase inside a sentence
    e.commit(solo, {str(c.relative_to(solo)): c.read_text() + "CONTRACT APPROVED (round 2)\n"})
    assert "starting with DIRECTOR APPROVED" in e.h(solo, "finish", rc=3)
    e.commit(solo, {str(c.relative_to(solo)): c.read_text() + "DIRECTOR APPROVED\n"})
    assert "lane director" in e.h(solo, "finish")


def test_add_rejects_ids_the_tool_cannot_read_back(e: Env, solo: Path) -> None:
    for m in ("v1", "M1 beta", "M1-x"):
        assert "does not match" in e.h(solo, "add", "x", "--accept", "y", "--milestone", m, rc=1), m
    assert "M1-01" in e.h(solo, "add", "x", "--accept", "y", "--milestone", "M1")


def test_start_refuses_to_orphan_commits_on_a_detached_head(e: Env, solo: Path) -> None:
    add(e, solo)
    e.sh(solo, "git", "checkout", "-q", "--detach")
    e.commit(solo, {"x": "1\n"})
    assert "on no branch" in e.h(solo, "start", rc=3)
    assert e.task(solo, "M0-01")["status"] == "todo"


def test_finish_does_not_reopen_a_done_task(e: Env, solo: Path) -> None:
    add(e, solo)
    e.h(solo, "start")
    e.commit(solo, {"app.txt": "hello\n"})
    e.h(solo, "finish", "--note", "greets")
    assert "greets" in e.h(solo, "graph", "show", "M0-01")  # the reviewer finds the note without a PR
    e.h(solo, "land", "M0-01", "--approved-by", "r")
    assert "already done" in e.h(solo, "finish", rc=3)


def test_repo_files_cannot_shadow_the_standard_library(e: Env, solo: Path) -> None:
    e.commit(solo, {"queue.py": "raise SystemExit('shadowed')\n", "json.py": "raise SystemExit('shadowed')\n"})
    assert "0 errors" in e.h(solo, "graph", "check")


def test_doctor_runs_the_gate(e: Env, solo: Path) -> None:
    e.commit(solo, {"scripts/check.sh": "echo broken; exit 1\n"})
    assert "error gate passes" in e.h(solo, "doctor", rc=1)
    e.h(solo, "doctor", "--quick")


def test_adopt_existing_repo_overwrites_nothing(e: Env) -> None:
    """A Node repo on `master` with its own CLAUDE.md, AGENTS.md and PR template."""
    r = e.tmp / "legacy"
    e.sh(e.tmp, "git", "init", "-q", "-b", "master", str(r))
    mine = {
        "package.json": json.dumps({"scripts": {"test": "node -e 'process.exit(0)'"}}),
        "CLAUDE.md": "my rules\n",
        "AGENTS.md": "# Legacy\nRead the wiki.\n",
        ".github/pull_request_template.md": "mine\n",
    }
    e.commit(r, mine)
    out = e.installed(r, "init", ".", "--prefix", "API")
    assert "CLAUDE.md" in out.split("kept yours")[1]
    for f in ("package.json", "CLAUDE.md", ".github/pull_request_template.md"):
        assert (r / f).read_text() == mine[f]
    assert (r / "AGENTS.md").read_text().startswith(mine["AGENTS.md"])
    assert (
        "npm run test" in (r / "scripts/check.sh").read_text() and "npm install" in (r / "scripts/init.sh").read_text()
    )
    assert "branches: [master]" in (r / ".github/workflows/harness.yml").read_text()
    assert "commit the harness files to master first" in e.h(r, "start", rc=2)
    e.commit(r, {}, "chore: add harness")
    add(e, r)
    assert "API0-01" in e.h(r, "start")
    e.commit(r, {"app.txt": "hello\n"})
    if shutil.which("npm"):
        e.h(r, "finish")
    assert "already has the harness" in e.installed(r, "init", ".", rc=1)


def test_adopt_uses_the_repos_own_gate(e: Env) -> None:
    r = e.tmp / "made"
    e.sh(e.tmp, "git", "init", "-q", str(r))
    e.commit(r, {"Makefile": "check:\n\t@echo fine\n"})
    e.installed(r, "init", ".")
    assert 'cmd = "make check"' in (r / ".harness.toml").read_text()
    assert '"Makefile"' in (r / "config/merge_policy.toml").read_text()  # editing the gate needs the Director
    assert not (r / "scripts/check.sh").exists()


def test_init_refuses_a_foreign_harness_dir_and_bad_names(e: Env) -> None:
    r = e.tmp / "x"
    e.sh(e.tmp, "git", "init", "-q", str(r))
    e.commit(r, {"harness/mine.py": "1\n"})
    assert "not this tool" in e.installed(r, "init", ".", rc=1)
    assert (r / "harness/mine.py").exists()
    assert "bad project name" in e.installed(e.tmp, "init", "y", "--name", 'a"b', rc=1)
    assert "not the root of a git repo" in e.installed(e.tmp, "init", str(e.tmp / "home" / ".."), rc=1)


def test_installed_command_runs_the_repos_pinned_copy(e: Env, solo: Path) -> None:
    out = e.installed(solo, "graph", "check")
    assert "0 errors" in out
    (solo / "harness/graph.py").write_text("def main(argv=None):\n    print('pinned')\n    return 0\n")
    assert e.installed(solo, "graph", "check").strip() == "pinned"
    assert "not in a repo" in e.installed(e.tmp, "status", rc=2)


def test_upgrade_refreshes_harness_files_only(e: Env, solo: Path) -> None:
    review = "# mine\n"
    agents = (solo / "AGENTS.md").read_text().replace("How work happens here", "old text") + "\nmy tail\n"
    e.commit(solo, {"REVIEW.md": review, "harness/graph.py": "stale\n", "harness/gone.py": "x\n", "AGENTS.md": agents})
    e.installed(solo, "upgrade")
    assert (solo / "harness/graph.py").read_text() == (ROOT / "harness/graph.py").read_text()
    assert not (solo / "harness/gone.py").exists()
    assert (solo / "REVIEW.md").read_text() == review
    text = (solo / "AGENTS.md").read_text()
    assert "How work happens here" in text and text.endswith("my tail\n") and text.count("harness:begin") == 1
    assert "not committed" in e.installed(solo, "upgrade", rc=1)
    e.commit(solo, {}, "chore: upgrade")
    (solo / "AGENTS.md").write_text(text.replace("How work happens here", "my edit"))
    assert "AGENTS.md" in e.installed(solo, "upgrade", rc=1)
    e.sh(solo, "git", "checkout", "-q", "AGENTS.md")
    (solo / ".git/info/exclude").write_text("harness/local.py\n")
    (solo / "harness/local.py").write_text("mine\n")
    assert "harness/local.py" in e.installed(solo, "upgrade", rc=1)


def test_upgrade_adds_the_loop_to_a_repo_from_before_it(e: Env, solo: Path) -> None:
    pol = solo / "config/merge_policy.toml"
    pol.write_text(pol.read_text().split("# --- Loop")[0])
    e.sh(solo, "git", "rm", "-rq", "harness/agents", "scripts/agents", "scripts/graph.py")
    e.commit(solo, {}, "chore: as it was")
    e.installed(solo, "upgrade")
    e.commit(solo, {}, "chore: upgrade")
    for f in ("merge_loop.sh", "dispatch.sh", "contracts.sh", "orphans.sh", "reap.sh", "rebase.sh", "ci_fix.sh"):
        assert os.access(solo / "scripts/agents" / f, os.X_OK), f
    out = e.sh(solo, sys.executable, "-c", "import tomllib;print(tomllib.load(open('config/merge_policy.toml','rb')))")
    assert "max_builders" in out and "'automerge_enabled': False" in out
    assert "M0: not planned" in e.sh(solo, sys.executable, "scripts/graph.py", "summary")
    e.sh(solo, "bash", "-c", "source harness/agents/_common.sh && prompt_ref builder")


def test_reports_survive_outside_the_checkout(e: Env, solo: Path) -> None:
    e.h(solo, "report", "init.sh needs libpq")
    assert "1 harness problem" in e.h(solo, "status")
    assert e.sh(solo, "git", "status", "--porcelain") == ""


def test_prompts_render_for_a_repo_with_and_without_remote(e: Env, solo: Path) -> None:
    for p in (ROOT / "harness/prompts").glob("*.md"):
        assert "{{" not in e.h(solo, "prompt", p.stem), p
    assert "git show main:REVIEW.md" in e.h(solo, "prompt", "reviewer")
    (solo / "agents/prompts").mkdir(parents=True)
    (solo / "agents/prompts/builder.md").write_text("custom {{project}}\n")
    assert e.h(solo, "prompt", "builder") == "custom acme\n"
    assert "one of builder" in e.h(solo, "prompt", "nope", rc=1)


def test_install_skill(e: Env) -> None:
    e.installed(e.tmp, "install-skill", "--dir", str(e.tmp / "skills"))
    assert (e.tmp / "skills/harness/SKILL.md").read_text().startswith("---\nname: harness\n")


def test_start_does_not_overwrite_an_ignored_file(e: Env, solo: Path) -> None:
    add(e, solo)
    e.commit(solo, {".gitignore": (solo / ".gitignore").read_text() + ".env\n"})
    e.h(solo, "start")
    (solo / ".env").write_text("theirs\n")
    e.sh(solo, "git", "add", "-f", ".env")
    e.sh(solo, "git", "commit", "-qm", "adds .env")
    e.sh(solo, "git", "switch", "-q", "main")
    (solo / ".env").write_text("SECRET=mine\n")
    assert "cannot switch" in e.h(solo, "start", "M0-01", "--resume", rc=3)
    assert (solo / ".env").read_text() == "SECRET=mine\n"


def test_land_keeps_an_ignored_file_where_the_branch_has_a_directory(e: Env, solo: Path) -> None:
    add(e, solo, "Data", "true")
    e.commit(solo, {".gitignore": (solo / ".gitignore").read_text() + "data\n"})
    e.h(solo, "start")
    (solo / "data").mkdir()
    (solo / "data/x").write_text("1\n")
    e.sh(solo, "git", "add", "-f", "data/x")
    e.sh(solo, "git", "commit", "-qm", "data dir")
    e.h(solo, "finish")
    e.sh(solo, "git", "switch", "-q", "main")
    (solo / "data").write_text("mine\n")
    assert "in the way" in e.h(solo, "land", "M0-01", "--approved-by", "r", rc=3)
    assert (solo / "data").read_text() == "mine\n"


def test_land_honours_a_stop_given_while_its_checks_run(e: Env, solo: Path) -> None:
    stop = f"cd {solo} && scripts/harness graph status M0-01 needs-human --reason 'leaks secrets'"
    add(e, solo, "Leak", stop)
    e.h(solo, "start")
    e.commit(solo, {"s": "1\n"})
    e.h(solo, "graph", "status", "M0-01", "in_review")
    assert "leaks secrets" in e.h(solo, "land", "M0-01", "--approved-by", "r", rc=3)
    assert e.task(solo, "M0-01")["status"] == "needs-human"
    assert "s" not in e.sh(solo, "git", "ls-tree", "--name-only", "main").split()


def test_land_leaves_other_worktrees_alone(e: Env, solo: Path) -> None:
    """A worktree whose directory is away for a moment (an unmounted disk) keeps its index and HEAD."""
    add(e, solo)
    e.h(solo, "start")
    e.commit(solo, {"app.txt": "hello\n"})
    e.h(solo, "finish")
    wt = e.tmp / "disk"
    e.sh(solo, "git", "worktree", "add", "-q", "--detach", str(wt))
    e.commit(wt, {"precious": "1\n"})
    wt.rename(e.tmp / "away")
    e.h(solo, "land", "M0-01", "--approved-by", "r")
    (e.tmp / "away").rename(wt)
    assert "work" in e.sh(wt, "git", "log", "-1", "--format=%s")


def test_land_works_with_a_relative_origin_and_a_dashed_branch(e: Env, pair: tuple[Path, Path]) -> None:
    a, _ = pair
    e.sh(a, "git", "remote", "set-url", "origin", "../origin.git")
    add(e, a)
    e.sh(a, "git", "fetch", "-q")
    e.sh(a, "git", "switch", "-qc", "t-m0-01-hello", "origin/main")
    e.h(a, "start", "M0-01")
    e.commit(a, {"app.txt": "hello\n"})
    e.h(a, "finish")
    e.h(a, "land", "M0-01", "--approved-by", "r")
    assert e.task(a, "M0-01")["status"] == "done"


def test_gate_script_given_with_dot_slash_is_guarded(e: Env) -> None:
    r = e.tmp / "g"
    e.sh(e.tmp, "git", "init", "-q", str(r))
    e.commit(r, {"gate.sh": "true\n"})
    e.installed(r, "init", ".", "--check-cmd", "bash ./gate.sh")
    assert '"gate.sh"' in (r / "config/merge_policy.toml").read_text()


def test_init_without_git_identity_writes_nothing(e: Env) -> None:
    (e.tmp / "gitconfig").write_text("[user]\n  useConfigOnly = true\n")
    assert "who you are" in e.installed(e.tmp, "init", "acme", rc=1)
    assert not (e.tmp / "acme").exists()
