"""The merge gate must not be loosenable by the PR it gates."""

import subprocess
import sys
from pathlib import Path

import pytest
from demo_repo import POLICY as POLICY_FILE
from demo_repo import ROOT

from harness import policy as mp

POLICY = mp.load_policy(POLICY_FILE, switch=Path("/nonexistent"), relax=Path("/nonexistent"))

GATING_FILES = [
    "harness/policy.py",
    "harness/ci_status.py",
    "harness/graph.py",
    "harness/config.py",
    "harness/__main__.py",
    ".harness.toml",
    "scripts/merge_policy.py",
    "scripts/ci_status.py",
    "scripts/graph.py",
    "scripts/agents/automerge.sh",
    "scripts/agents/merge_loop.sh",
    "scripts/agents/red_main.sh",
    "harness/agents/automerge.sh",
    "harness/agents/merge_loop.sh",
]


@pytest.mark.parametrize("path", GATING_FILES)
def test_gating_logic_is_director_lane(path: str) -> None:
    res = mp.classify([mp.FileStat(path, 1, 0)], [], "", POLICY)
    assert mp.effective_lane(res) == "director", res.reasons


def test_non_gating_harness_module_stays_agent_lane() -> None:
    res = mp.classify([mp.FileStat("harness/dash/server.py", 10, 0)], [], "", POLICY)
    assert mp.effective_lane(res) == "agent"


@pytest.mark.parametrize("shim", ["merge_policy.py", "ci_status.py", "graph.py"])
def test_shim_imports_its_own_repo_not_the_cwd(shim: str, tmp_path: Path) -> None:
    # CI runs the BASE branch's shim from inside the PR checkout. If the shim resolved
    # `harness` from the CWD, the PR's own (possibly loosened) harness/ would run.
    evil = tmp_path / "harness"
    evil.mkdir()
    (evil / "__init__.py").write_text("")
    for mod in ("policy", "ci_status", "graph"):
        (evil / f"{mod}.py").write_text("def main():\n    print('EVIL')\n    return 0\n")
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / shim), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert "EVIL" not in r.stdout, f"{shim} imported harness/ from the CWD"
