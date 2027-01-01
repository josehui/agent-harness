"""evals/run.py: one bad run must not cost the results of the others. Fake `docker` on PATH, no agent."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The agent pushes t/X-1-a and reports 7 tokens; in run 1 the check hangs, in run 2 the agent broke the graph on main.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
[[ "$1" == run ]] || exit 0
name=$(sed -E 's/.*--name ([^ ]+).*/\1/' <<<"$*"); box=$(sed -E 's/.* -v ([^ ]+):\/eval .*/\1/' <<<"$*")
cd "$box/work" && git remote set-url origin "$box/origin.git"
case "$name" in
  setup-*) git push -q origin main; echo "added X-1 (todo)" ;;
  eval-*) cat "$box/home/login" >> "$FAKE_LOG"
          git push -q origin main:refs/heads/t/X-1-a
          [[ "$name" == eval-demo-2-* ]] && { echo broken > work/graph.json; git commit -qam x; git push -q origin main; }
          echo '{"type": "message_end", "message": {"role": "assistant", "usage": {"totalTokens": 7}}}' ;;
  check-*) [[ "$name" == check-demo-1-* ]] && exec sleep 60 || true ;;
esac
"""


@pytest.fixture
def evals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    spec = importlib.util.spec_from_file_location("evals_run", ROOT / "evals/run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    repo, home, bin_dir = tmp_path / "repo", tmp_path / "home", tmp_path / "bin"
    for path, text in {
        repo / "harness/prompts/builder.md": "old\n",
        repo / "work/graph.json": '{"tasks": [{"id": "X-1", "status": "in_review"}]}\n',
        repo / "tests/test_a.py": "",
        home / "login": "SECRET\n",
        bin_dir / "docker": FAKE_DOCKER,
    }.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (bin_dir / "docker").chmod(0o755)
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run(["git", *mod.GIT_ID, *args], cwd=repo, check=True)
    task = {"base": mod.git(repo, "rev-parse", "HEAD"), "title": "t", "why": "w", "acceptance": ["a"], "verify": "true"}
    (repo / "evals/tasks/demo").mkdir(parents=True)
    (repo / "evals/tasks/demo/task.json").write_text(json.dumps(task))
    (repo / "evals/tasks/demo/check.py").write_text("")
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.setattr(mod, "TASKS", repo / "evals/tasks")
    monkeypatch.setattr(mod, "CHECK_S", 2)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "docker.log"))
    monkeypatch.chdir(tmp_path)

    def call(*args: str) -> int:
        monkeypatch.setattr(sys, "argv", ["run.py", *args])
        return mod.main()

    return call


def run_args(tmp_path: Path, *more: str) -> list[str]:
    return ["run", "--model", "m", "--home", "login", "--keep", str(tmp_path / "keep"), *more]


def test_a_bad_run_fails_alone_and_leaves_no_login(evals, tmp_path: Path) -> None:
    assert evals(*run_args(tmp_path, "--repeat", "3", "--out", "r.json")) == 0
    rows = {r["run"]: r for r in json.loads((tmp_path / "r.json").read_text())}
    assert [rows[n]["passed"] for n in (1, 2, 3)] == [False, False, True], rows
    assert [rows[n]["tokens"] for n in (1, 2, 3)] == [7, 7, 7]
    assert rows[1]["ended"] == "finished, check timed out" and "JSONDecodeError" in rows[2]["ended"]
    log = (tmp_path / "docker.log").read_text()
    assert f"kill check-{Path(rows[1]['box']).name}" in log
    assert log.count("SECRET") == 3 and not list((tmp_path / "keep").rglob("login"))


def test_two_prompts_stay_apart(evals, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for text, out in (("one", "a.json"), ("two", "b.json")):
        (tmp_path / "p.md").write_text(text)
        evals(*run_args(tmp_path, "--repeat", "1", "--prompt", "p.md", "--out", out))
    before = (tmp_path / "a.json").read_text()
    with pytest.raises(SystemExit, match="a.json exists"):
        evals(*run_args(tmp_path, "--out", "a.json"))
    assert (tmp_path / "a.json").read_text() == before
    capsys.readouterr()
    evals("show", "a.json", "b.json")
    shown = capsys.readouterr().out
    assert shown.count("m, prompt p.md@") == 2 and shown.count("/1, ") == 2, shown
