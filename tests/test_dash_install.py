"""harness dash --install/--uninstall: unit, systemctl calls, tailscale serve (no funnel), relative URLs."""

import re
from pathlib import Path

import pytest

from harness.config import DashboardConfig, HarnessConfig, ProjectConfig
from harness.dash import INDEX
from harness.dash import install as inst


def cfg(tmp_path: Path) -> HarnessConfig:
    return HarnessConfig(
        project=ProjectConfig(name="demo", paseo_root=str(tmp_path / "loop")),
        dashboard=DashboardConfig(port=9999),
    )


@pytest.mark.invariant
def test_install_writes_unit_enables_and_serves(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    c = cfg(tmp_path)
    out = inst.install(c, tmp_path, dry_run=False, tailscale=True, runner=calls.append, home=tmp_path)
    unit = (tmp_path / ".config/systemd/user/demo-dash.service").read_text()
    assert "Restart=on-failure" in unit
    assert f"WorkingDirectory={tmp_path}/loop" in unit and f"ExecStart={tmp_path}/loop/scripts/harness dash" in unit
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "demo-dash.service"],
        ["tailscale", "serve", "--bg", "--set-path=/demo", "http://127.0.0.1:9999"],
    ]
    assert not any("funnel" in x for x in out + [" ".join(cl) for cl in calls])


def test_install_dry_run_changes_nothing_but_prints_serve(tmp_path: Path) -> None:
    calls: list[list[str]] = []
    out = inst.install(cfg(tmp_path), tmp_path, dry_run=True, tailscale=True, runner=calls.append, home=tmp_path)
    assert calls == [] and not (tmp_path / ".config").exists()
    assert "tailnet: tailscale serve --bg --set-path=/demo http://127.0.0.1:9999" in out


def test_page_urls_are_relative() -> None:
    html = INDEX.read_text()
    assert not re.search(r"""(fetch|EventSource)\(\s*["'`]/""", html)
    assert 'BASE + "api/state"' in html and 'BASE + "api/events"' in html


def test_unit_prefers_merge_loop_clone(tmp_path: Path) -> None:
    """The loop clone tracks origin/main every run; a working copy may sit on a branch."""
    loop = tmp_path / ".demo" / "loop" / "demo"
    (loop / ".git").mkdir(parents=True)
    inst.install(cfg(tmp_path), tmp_path, dry_run=False, tailscale=False, runner=lambda _: None, home=tmp_path)
    unit = (tmp_path / ".config/systemd/user/demo-dash.service").read_text()
    assert f"WorkingDirectory={loop}" in unit
