from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the in-process harness modules (graph, policy, dash) at the demo repo; temp HOME."""
    from demo_repo import ROOT

    from harness import graph, policy
    from harness.config import load_config

    cfg = load_config(ROOT / ".harness.toml")
    monkeypatch.setattr(graph, "ROOT", ROOT)
    monkeypatch.setattr(graph, "GRAPH", ROOT / cfg.project.graph_file)
    monkeypatch.setattr(policy, "HARNESS_ROOT", ROOT)
    monkeypatch.setattr(policy, "POLICY", ROOT / cfg.policy.file)
    monkeypatch.setattr(policy, "GRAPH", ROOT / cfg.project.graph_file)
    monkeypatch.setattr(policy, "_cfg", cfg)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HARNESS_CONFIG", raising=False)
    return ROOT


@pytest.fixture(autouse=True)
def paseo_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """In-process code reads this repo's own settings, which use the built-in runner; most tests fake `paseo`."""
    monkeypatch.setenv("HARNESS_PASEO_PROJECT_ROOT", "/nonexistent")
