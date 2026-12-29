"""A project named `demo` with this harness vendored in, laid out as in a consumer repo (fixtures/*.toml)."""

from __future__ import annotations

import atexit
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
FIXTURES = SOURCE / "tests" / "fixtures"
POLICY = FIXTURES / "merge_policy.toml"


def policy_without_hosts() -> str:
    """The fixture policy minus its [[agents.host]] tables: one local fake `paseo`."""
    return re.sub(r"(?ms)^\[\[agents\.host\]\]\n.*?(?=^\[)", "", POLICY.read_text())


def vendor(dst: Path) -> None:
    """Copy harness/ + scripts/ into `dst` with the demo config, policy and triage prompt."""
    for d in ("harness", "scripts"):
        # check.sh / init.sh are this repo's own gate, not part of the harness
        shutil.copytree(SOURCE / d, dst / d, ignore=shutil.ignore_patterns("__pycache__", "check.sh", "init.sh"))
    for src, rel in ((FIXTURES / "harness.toml", ".harness.toml"), (POLICY, "config/merge_policy.toml")):
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dst / rel)
    (dst / "agents" / "prompts").mkdir(parents=True)
    (dst / "agents" / "prompts" / "triage.md").write_text("Triage the requests.\n")


def _shared() -> Path:
    root = Path(tempfile.mkdtemp(prefix="harness-tests-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    vendor(root)
    task = {"id": "M0-05", "milestone": "M0", "title": "CSV export", "tier": "T2"}
    task |= {"deps": [], "status": "todo", "acceptance": ["a"], "verify": ["true"], "touches": ["src/"]}
    (root / "work").mkdir()
    (root / "work" / "graph.json").write_text(json.dumps({"milestones": ["M0"], "tasks": [task]}))
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    return root


ROOT = _shared()  # one per test process, for tests that only read it
