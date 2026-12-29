"""graph/policy must honour .harness.toml, fail loudly on bad config, and find their own repo."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from demo_repo import ROOT

GRAPH = {
    "milestones": ["X"],
    "tasks": [
        {
            "id": "ZZ-9",
            "milestone": "X",
            "title": "custom",
            "tier": "T0",
            "deps": [],
            "status": "todo",
            "acceptance": ["a"],
            "verify": ["v"],
            "touches": [],
        }
    ],
}
POLICY = """
[global]
automerge_enabled = true
[default]
lane = "agent"
[size]
auto_max_lines = 150
[guards]
task_tier_director = ["T0"]
[[rule]]
name = "custom-only-rule"
lane = "auto"
paths = ["*.txt"]
"""


def run(args: list[str], env_extra: dict[str, str], cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "HARNESS_CONFIG"} | env_extra
    return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True)


def write_config(tmp_path: Path) -> Path:
    (tmp_path / "graph.json").write_text(json.dumps(GRAPH))
    (tmp_path / "policy.toml").write_text(POLICY)
    cfg = tmp_path / "harness.toml"
    cfg.write_text(
        "[project]\n"
        'task_id_regex = "^feature/([A-Z]+-[0-9]+)"\n'
        f'graph_file = "{tmp_path / "graph.json"}"\n'
        "[policy]\n"
        f'file = "{tmp_path / "policy.toml"}"\n'
    )
    return cfg


def test_graph_uses_configured_graph_file(tmp_path: Path) -> None:
    r = run(["scripts/graph.py", "summary"], {"HARNESS_CONFIG": str(write_config(tmp_path))})
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip() == "X: 0/1 done, 0 review, 0 active, 1 ready"


def test_policy_uses_configured_policy_file(tmp_path: Path) -> None:
    r = run(["scripts/merge_policy.py", "explain"], {"HARNESS_CONFIG": str(write_config(tmp_path))})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "custom-only-rule" in r.stdout and "harness-guards" not in r.stdout


def test_policy_uses_configured_task_id_regex_and_graph(tmp_path: Path) -> None:
    code = (
        "from harness import policy as mp\n"
        "print(mp.task_tier('feature/ZZ-9-x'), mp.task_tier('t/ZZ-9-x'))\n"
        "res = mp.classify([mp.FileStat('a.txt', 1, 0)], [], 'feature/ZZ-9-x', mp.load_policy())\n"
        "print(mp.effective_lane(res))\n"
    )
    r = run(["-c", code], {"HARNESS_CONFIG": str(write_config(tmp_path)), "PYTHONPATH": str(ROOT)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.splitlines() == ["('ZZ-9', 'T0') (None, None)", "director"]


@pytest.mark.invariant
def test_invalid_config_exits_2_with_hint(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("[project]\ngraph_file = 5\n")
    for script in (["scripts/graph.py", "summary"], ["scripts/merge_policy.py", "explain"]):
        r = run(script, {"HARNESS_CONFIG": str(bad)})
        assert r.returncode == 2, (script, r.stdout)
        assert r.stdout.startswith("ERROR harness-config: invalid value for 'project.graph_file'")
        assert "hint:" in r.stdout


def test_missing_explicit_config_exits_2(tmp_path: Path) -> None:
    r = run(["scripts/graph.py", "summary"], {"HARNESS_CONFIG": str(tmp_path / "nope.toml")})
    assert r.returncode == 2 and "ERROR harness-config: HARNESS_CONFIG points to missing file" in r.stdout


@pytest.mark.invariant
def test_graph_shim_uses_its_own_repo_not_cwd_repo(tmp_path: Path) -> None:
    other = tmp_path / "other"
    (other / "work").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / "work" / "graph.json").write_text(json.dumps(GRAPH))
    mine = run([str(ROOT / "scripts" / "graph.py"), "summary"], {})
    there = run([str(ROOT / "scripts" / "graph.py"), "summary"], {}, cwd=other)
    assert there.returncode == 0, there.stdout + there.stderr
    # The other repo's milestone is "X": match it as a whole line prefix, not a substring
    # (a real milestone like "M0X:" contains "X:" and made this flaky).
    assert there.stdout == mine.stdout
    assert not any(line.startswith("X:") for line in there.stdout.splitlines())
