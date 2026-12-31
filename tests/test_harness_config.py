"""Tests for harness/config.py loader, dataclasses, CLI, and constraints."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from demo_repo import ROOT

from harness.__main__ import main
from harness.config import (
    HarnessConfigError,
    load_config,
    load_config_with_warnings,
)


def test_defaults(tmp_path: Path) -> None:
    """Missing file or empty config produces documented defaults."""
    cfg = load_config(tmp_path / "absent.toml", warn=False)
    p, a, d = cfg.project, cfg.agents, cfg.dashboard
    assert (p.name, p.task_id_regex, p.paseo_root, p.timezone, p.graph_file) == (
        "",
        r"^t/([A-Z][A-Z0-9]*-[0-9A-Za-z]+)",
        "",
        "UTC",
        "work/graph.json",
    )
    assert (
        cfg.check.cmd,
        cfg.check.ci_cmd,
        cfg.check.pre_push_cmd,
        cfg.demo.cmd,
        cfg.loop.interval_minutes,
    ) == (
        "make check",
        "CI=true make check",
        "make check",
        "",
        5,
    )
    assert (a.builder_provider, a.max_builders, a.max_reviewers, a.auto_dispatch_tiers) == (
        "claude",
        2,
        1,
        ["T2", "T3"],
    )
    assert (d.bind, d.port, d.poll_seconds, cfg.prompts.dir, cfg.policy.file) == (
        "127.0.0.1",
        8780,
        20,
        "agents/prompts",
        "config/merge_policy.toml",
    )


def test_override(tmp_path: Path) -> None:
    """Explicit values in .harness.toml override defaults."""
    cfg_file = tmp_path / ".harness.toml"
    cfg_file.write_text(
        "[project]\nname = 'custom'\ntimezone = 'America/Chicago'\n"
        "[check]\ncmd = 'pytest tests/fast'\n"
        "[agents]\nbuilder_provider = 'provider/custom-b'\nmax_builders = 4\n"
        "auto_dispatch_tiers = ['T3', 'T1']\n"
        "[dashboard]\nport = 9000\n[policy]\nfile = 'custom/policy.toml'\n"
    )
    cfg, warnings = load_config_with_warnings(cfg_file)
    assert warnings == []
    assert (cfg.project.name, cfg.project.timezone, cfg.check.cmd) == (
        "custom",
        "America/Chicago",
        "pytest tests/fast",
    )
    assert (cfg.agents.builder_provider, cfg.agents.max_builders, cfg.agents.auto_dispatch_tiers) == (
        "provider/custom-b",
        4,
        ["T3", "T1"],
    )
    assert (cfg.dashboard.port, cfg.policy.file) == (9000, "custom/policy.toml")


def test_unknown_key_warning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Unknown keys produce WARN lines on stderr, while valid keys load cleanly."""
    cfg_file = tmp_path / ".harness.toml"
    cfg_file.write_text("[project]\nname = 'warn_test'\nbogus_key = 1\n[weird_section]\nval = 2\n")
    cfg, warnings = load_config_with_warnings(cfg_file)
    assert cfg.project.name == "warn_test"
    assert any("project.bogus_key" in w for w in warnings) and any("weird_section" in w for w in warnings)

    assert load_config(cfg_file, warn=True).project.name == "warn_test"
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "WARN harness: unknown config key 'project.bogus_key'" in cap.err
    assert "WARN harness: unknown config section or key 'weird_section'" in cap.err


def test_bad_toml_error_with_hint(tmp_path: Path) -> None:
    """Syntax errors in TOML produce HarnessConfigError with descriptive hint."""
    cfg_file = tmp_path / ".harness.toml"
    cfg_file.write_text("broken = [1, 2,")
    with pytest.raises(HarnessConfigError) as exc_info:
        load_config(cfg_file)
    err = exc_info.value
    assert "failed to parse" in err.message
    assert "fix the TOML syntax in" in err.hint and "delete the file to use defaults" in err.hint


def test_wrong_typed_config_errors(tmp_path: Path) -> None:
    """Type mismatch in config values raises HarnessConfigError with hints."""
    for content, bad_key in [
        ("[agents]\nmax_builders = 'abc'", "agents.max_builders"),
        ("[agents]\nmax_reviewers = true", "agents.max_reviewers"),
        ("[agents]\nauto_dispatch_tiers = 'T3'", "agents.auto_dispatch_tiers"),
        ("[agents]\nnight_tiers = 123", "agents.night_tiers"),
    ]:
        f = tmp_path / f"bad_{bad_key}.toml"
        f.write_text(content)
        with pytest.raises(HarnessConfigError) as exc:
            load_config(f)
        assert f"invalid value for '{bad_key}'" in exc.value.message and exc.value.hint != ""


def test_cli_config_json(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """harness config --json outputs resolved config for current repo."""
    monkeypatch.chdir(ROOT)
    assert main(["config", "--json"]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    data: dict[str, Any] = json.loads(cap.out)
    assert (data["project"]["name"], data["check"]["cmd"], data["policy"]["file"]) == (
        "demo",
        "make check",
        "config/merge_policy.toml",
    )


def test_cli_config_get(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """harness config --get <key> prints value; bad key exits 1 with hint."""
    monkeypatch.chdir(ROOT)
    for key, expected in [
        ("project.name", "demo"),
        ("check.cmd", "make check"),
        ("agents.auto_dispatch_tiers", "T1,T2,T3"),
    ]:
        assert main(["config", "--get", key]) == 0
        assert capsys.readouterr().out.strip() == expected
    assert main(["config", "--get", "agents.auto_dispatch_tiers", "--json"]) == 0
    assert json.loads(capsys.readouterr().out.strip()) == ["T1", "T2", "T3"]
    assert main(["config", "--get", "bad.key"]) == 1
    err = capsys.readouterr().err
    assert "ERROR harness: unknown config key 'bad.key'" in err and "hint: run 'harness config --json'" in err


def test_cli_missing_and_bad_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """harness config handles missing file gracefully, exits 1 on invalid file."""
    assert main(["config", "--file", str(tmp_path / "absent.toml"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["check"]["cmd"] == "make check"

    broken = tmp_path / "broken.toml"
    broken.write_text("invalid = [1,")
    assert main(["config", "--file", str(broken), "--json"]) == 1
    assert "ERROR harness: failed to parse" in capsys.readouterr().err


@pytest.mark.invariant
def test_stdlib_only_package() -> None:
    """harness/ package must only import Python standard library modules."""
    py_files = list((ROOT / "harness").glob("*.py"))
    assert len(py_files) >= 3
    stdlib = set(sys.stdlib_module_names) | {"harness"}
    for py_file in py_files:
        for node in ast.walk(ast.parse(py_file.read_text(), filename=str(py_file))):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] in stdlib
            elif isinstance(node, ast.ImportFrom) and not (node.level and node.level > 0):
                if node.module:
                    assert node.module.split(".")[0] in stdlib


def test_scripts_harness_wrapper() -> None:
    """scripts/harness executes properly and produces valid output."""
    res = subprocess.run(
        [str(ROOT / "scripts" / "harness"), "config", "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(res.stdout)["project"]["name"] == "demo"
