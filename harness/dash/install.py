"""`harness dash --install|--uninstall`: systemd --user unit + tailnet-only `tailscale serve` path."""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

from harness.config import HarnessConfig

Runner = Callable[[list[str]], object]


def _run(cmd: list[str]) -> object:
    return subprocess.run(cmd, check=True)


def unit_name(cfg: HarnessConfig) -> str:
    return f"{cfg.project.name}-dash.service"


def unit_path(cfg: HarnessConfig, home: Path | None = None) -> Path:
    return (home or Path.home()) / ".config" / "systemd" / "user" / unit_name(cfg)


def clone(cfg: HarnessConfig, fallback: Path, home: Path | None = None) -> Path:
    """Run from the merge loop's clone (fast-forwarded to origin/main every loop run), so the
    page shows main's graph, not whatever branch a working copy has checked out."""
    loop = (home or Path.home()) / f".{cfg.project.name}" / "loop" / cfg.project.name
    if (loop / ".git").is_dir():
        return loop
    return Path(cfg.project.paseo_root).expanduser() if cfg.project.paseo_root else fallback


def unit_text(cfg: HarnessConfig, root: Path) -> str:
    # PATH captured at install time so gh/paseo resolve the same way as in the installing shell.
    return f"""[Unit]
Description={cfg.project.name} harness dashboard
After=network-online.target

[Service]
WorkingDirectory={root}
ExecStart={root}/scripts/harness dash
Environment=PATH={os.environ.get("PATH", "/usr/bin:/bin")}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def serve_cmd(cfg: HarnessConfig, off: bool = False) -> list[str]:
    """Path-based, tailnet-only. Never `tailscale funnel` (that would publish to the internet)."""
    mount = f"--set-path=/{cfg.project.name}"
    if off:
        return ["tailscale", "serve", mount, "off"]
    return ["tailscale", "serve", "--bg", mount, f"http://127.0.0.1:{cfg.dashboard.port}"]


def install(
    cfg: HarnessConfig,
    root: Path,
    *,
    dry_run: bool,
    tailscale: bool,
    runner: Runner = _run,
    home: Path | None = None,
) -> list[str]:
    path, name = unit_path(cfg, home), unit_name(cfg)
    cmds = [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", "--now", name]]
    out = [f"write {path}", *unit_text(cfg, clone(cfg, root, home)).splitlines()]
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(unit_text(cfg, clone(cfg, root, home)))
    return out + _exec(cmds, serve_cmd(cfg), dry_run=dry_run, tailscale=tailscale, runner=runner)


def uninstall(
    cfg: HarnessConfig, *, dry_run: bool, tailscale: bool, runner: Runner = _run, home: Path | None = None
) -> list[str]:
    path, name = unit_path(cfg, home), unit_name(cfg)
    out = [f"remove {path}"]
    if not dry_run:
        try:
            runner(["systemctl", "--user", "disable", "--now", name])
        except (subprocess.CalledProcessError, FileNotFoundError) as err:
            out.append(f"warn: disable failed: {err}")  # unit may already be gone; still remove the file
        path.unlink(missing_ok=True)
    else:
        out.append(f"run: systemctl --user disable --now {name}")
    return out + _exec(
        [["systemctl", "--user", "daemon-reload"]],
        serve_cmd(cfg, off=True),
        dry_run=dry_run,
        tailscale=tailscale,
        runner=runner,
    )


def _exec(cmds: list[list[str]], ts: list[str], *, dry_run: bool, tailscale: bool, runner: Runner) -> list[str]:
    out = []
    for c in cmds:
        out.append(f"run: {shlex.join(c)}")
        if not dry_run:
            runner(c)
    if tailscale and not dry_run:
        out.append(f"run: {shlex.join(ts)}")
        runner(ts)
    else:
        out.append(f"tailnet: {shlex.join(ts)}")
    return out
