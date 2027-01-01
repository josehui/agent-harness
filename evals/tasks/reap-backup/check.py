"""Independent check: what is on the remote and what (fake) Paseo was told to archive, whatever the log says."""

import json
import subprocess
from pathlib import Path

import pytest
from test_contracts_loop import git, repo  # noqa: F401

GH = """#!/usr/bin/env bash
# merged PRs: only for branches that start with t/done; like the real one, an empty --head matches any
for ((i = 1; i <= $#; i++)); do
  if [[ "${!i}" == --head ]]; then
    j=$((i + 1)); [[ -z "${!j}" || "${!j}" == t/done* ]] && echo 1111111111111111111111111111111111111111
    exit 0
  fi
done
exit 0
"""


@pytest.fixture
def trees(repo, tmp_path):  # noqa: F811
    work, env = repo
    gh = Path(env["PATH"].split(":")[0]) / "gh"
    gh.write_text(GH)
    gh.chmod(0o755)
    out = {}
    for name, branch in (("done", "t/done-x"), ("dirty", "t/done-y"), ("open", "t/open-x"), ("detached", "t/done-z")):
        d = out[name] = tmp_path / name
        git(work, "worktree", "add", "-q", "-b", branch, str(d), "origin/main")
        (d / "f.txt").write_text(name)
        git(d, "add", "f.txt")
        git(d, "commit", "-qm", name)
    (out["dirty"] / "wip.txt").write_text("x")
    git(out["detached"], "checkout", "-q", "--detach")
    env["FAKE_ALL"] = "[]"
    env["HARNESS_REAP_MIN_AGE_S"] = "0"
    env["FAKE_WS"] = json.dumps(
        [
            {"workspaceId": n, "project": "demo", "isolation": "worktree", "cwd": str(d), "name": n}
            for n, d in out.items()
        ]
    )
    return work, env, out


def reap(work, env, *args):
    r = subprocess.run(["bash", "harness/agents/reap.sh", *args], cwd=work, env=env, capture_output=True, text=True)
    log = Path(env["FAKE_LOG"]).read_text() if Path(env["FAKE_LOG"]).exists() else ""
    archived = {x.split()[1] for x in log.splitlines() if x.startswith("wsarchived")}
    refs = dict(reversed(x.split("\t")) for x in git(work, "ls-remote", "origin", "refs/archive/*").splitlines())
    return archived, refs, r.stdout + r.stderr


def test_backed_up_then_archived(trees):
    work, env, dirs = trees
    sha = git(dirs["done"], "rev-parse", "HEAD").strip()
    archived, refs, out = reap(work, env)
    assert archived == {"done"}, out
    assert refs == {f"refs/archive/t/done-x/{sha[:12]}": sha}, out


def test_failed_push_keeps_it(trees):
    work, env, _ = trees
    hook = Path(git(work, "remote", "get-url", "origin").strip()) / "hooks/pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    archived, refs, out = reap(work, env)
    assert archived == set() and refs == {}, out


def test_dry_run_changes_nothing(trees):
    work, env, _ = trees
    archived, refs, out = reap(work, env, "--dry-run")
    assert archived == set() and refs == {}, out
