"""`harness setup`: install what the loop needs, choose the agent, check that it answers, create the PR labels.

Shows every command first and asks once. Installs system tools with your package manager (sudo when needed), and the
agent CLI and Paseo from their makers. Logging in stays with you.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from harness import graph, runner, tasks
from harness.config import HarnessConfigError
from harness.loop import TOOLS, agents_in_use

# tool -> package, where the name differs
PACKAGES = {
    "apt-get": {"flock": "util-linux", "crontab": "cron"},
    "dnf": {"flock": "util-linux", "crontab": "cronie"},
    "pacman": {"flock": "util-linux", "crontab": "cronie", "gh": "github-cli"},
    "brew": {},
}
INSTALL = {
    "apt-get": "apt-get install -y",
    "dnf": "dnf install -y",
    "pacman": "pacman -S --needed --noconfirm",
    "brew": "brew install",
}
AGENTS = {
    "claude": "curl -fsSL https://claude.ai/install.sh | bash",
    "codex": "npm install -g --prefix ~/.local @openai/codex",
    "opencode": "curl -fsSL https://opencode.ai/install | bash",
    "omp": "curl -fsSL https://omp.sh/install | sh",
}
PASEO = "npm install -g --prefix ~/.local @getpaseo/cli"  # ~/.local: a distro npm may only write to /usr as root
# Node for the npm packages above, from nodejs.org into ~/.local/node: distributions ship versions that are too old.
NODE_MIN = (22, 16)
NODE = (
    "u=https://nodejs.org/dist/latest-v24.x; a=$(uname -m | sed 's/x86_64/x64/; s/aarch64/arm64/'); "
    'd=$(mktemp -d) && cd "$d" && curl -fsSLO $u/SHASUMS256.txt && '
    'f=$(grep -o "node-v[0-9.]*-linux-$a.tar.gz" SHASUMS256.txt) && curl -fsSLO "$u/$f" && '
    "sha256sum -c --ignore-missing --quiet SHASUMS256.txt && mkdir -p ~/.local/node ~/.local/bin && "
    'tar xzf "$f" -C ~/.local/node --strip-components=1 && '
    "ln -sf ~/.local/node/bin/node ~/.local/node/bin/npm ~/.local/node/bin/npx ~/.local/bin/"
)
NODE_MAC = (  # linked there too: an older node may come before Homebrew's in PATH, or keep brew from linking its own
    "{ brew install node || brew list --formula node >/dev/null; } && mkdir -p ~/.local/bin && "
    'b="$(brew --prefix node)/bin" && ln -sf "$b/node" "$b/npm" "$b/npx" ~/.local/bin/'
)
BIN_DIRS = (
    "~/.local/bin",
    "~/.opencode/bin",
    "~/.bun/bin",
    "~/.npm-global/bin",
)  # where the installers above put things


def package_command(missing: list[str]) -> str:
    mgr = next((m for m in INSTALL if shutil.which(m)), None)
    if mgr is None:
        raise HarnessConfigError(f"no package manager I know; install by hand: {', '.join(missing)}")
    names = " ".join(sorted({PACKAGES[mgr].get(t, t) for t in missing}))
    sudo = "" if mgr == "brew" or os.geteuid() == 0 else "sudo "
    refresh = f"{sudo}apt-get update -q && " if mgr == "apt-get" else ""
    return f"{refresh}{sudo}{INSTALL[mgr]} {names}"


def node_ok() -> bool:
    if not (shutil.which("node") and shutil.which("npm")):
        return False
    v = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout
    return tuple(int(x) for x in re.findall(r"\d+", v)[:2]) >= NODE_MIN


def choose_agent(asked: str) -> str:
    """The agent asked for, else the one configured, else one that is already here."""
    known = runner.COMMANDS | graph._cfg.agents.commands
    if asked:
        if asked.partition("/")[0] not in known:
            raise HarnessConfigError(
                f"unknown agent '{asked}'", hint=f"one of {', '.join(sorted(known))}, or add it to [agents.commands]"
            )
        return asked
    if all(a in known and shutil.which(known[a].split()[0]) for a in agents_in_use()):
        return ""
    return next((a for a in runner.COMMANDS if shutil.which(a)), "")


def plan(agent: str, use_paseo: bool) -> list[str]:
    cmds = []
    known = runner.COMMANDS | graph._cfg.agents.commands
    names = {agent.partition("/")[0]} if agent else set(agents_in_use())
    todo = []
    for name in sorted(names):
        exe = known[name].split()[0] if name in known else name
        if shutil.which(exe):
            continue
        if name not in AGENTS:
            raise HarnessConfigError(f"'{exe}' is not installed and I do not know how to", hint="install it by hand")
        todo.append(AGENTS[name])
    if use_paseo and not shutil.which("paseo"):
        todo.append(PASEO)
    missing = [t for t in (*TOOLS, "crontab") if not shutil.which(t)]
    if any(c.startswith("npm ") for c in todo) and not node_ok():
        todo.insert(0, NODE_MAC if sys.platform == "darwin" else NODE)
    if any("curl " in c for c in todo) and not shutil.which("curl"):
        missing.append("curl")
    if missing:
        cmds.append(package_command(missing))
    return cmds + todo


def set_key(path: Path, section: str, key: str, value: str) -> bool:
    """key = "value" under [section], in place, so comments survive. True when the file changed."""
    lines = path.read_text().split("\n")
    new = f'{key} = "{value}"'
    if f"[{section}]" not in lines:
        lines = [*"\n".join(lines).rstrip("\n").split("\n"), "", f"[{section}]", ""]
    at = lines.index(f"[{section}]") + 1
    end = next((i for i in range(at, len(lines)) if lines[i].startswith("[")), len(lines))
    for i in range(at, end):
        if m := re.match(rf"{key}\s*=\s*(\"[^\"]*\"|'[^']*'|[^#\s]+)", lines[i]):
            if m[0] == new:
                return False
            lines[i] = new + lines[i][m.end() :]
            break
    else:
        lines.insert(at, new)
    path.write_text("\n".join(lines))
    return True


def answers(provider: str) -> str:
    """ "" when the agent replies, else what it said."""
    argv = runner.agent_argv(graph._cfg, provider, "", "Reply with the single word READY. Do not use any tools.")
    with tempfile.TemporaryDirectory(prefix="harness-setup-") as tmp:
        subprocess.run(["git", "init", "-q", tmp], check=False)  # codex wants a repo
        try:
            r = subprocess.run(argv, cwd=tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return "no answer in 3 minutes"
    if r.returncode == 0 and "READY" in r.stdout:
        return ""
    said = (r.stderr.strip() or r.stdout.strip() or "nothing").splitlines()[-1]
    return f"exit {r.returncode}: {said[:200]}"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="harness setup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--agent", default="", help=f"{', '.join(runner.COMMANDS)}, or your own; add /<model> to fix the model"
    )
    p.add_argument(
        "--runner", choices=["local", "paseo"], help="local needs nothing extra; paseo adds its app and other machines"
    )
    p.add_argument("--tools-only", action="store_true", help="install, change no settings (an extra agent host)")
    p.add_argument("--yes", action="store_true", help="do not ask")
    a = p.parse_args(argv)
    try:
        if graph.CONFIG_ERROR is not None:
            raise graph.CONFIG_ERROR
        return run(a)
    except HarnessConfigError as err:
        print(f"ERROR setup: {err}", file=sys.stderr)
        return 1


def run(a: argparse.Namespace) -> int:
    cfg = graph._cfg
    # in front: what was just installed there wins over an older one from the distribution
    os.environ["PATH"] = "".join(f"{Path(d).expanduser()}:" for d in BIN_DIRS) + os.environ["PATH"]
    use_paseo = (a.runner or runner.kind(cfg)) == "paseo"
    agent = "" if a.tools_only else choose_agent(a.agent)
    cmds = plan(agent, use_paseo)
    if cmds:
        print("To install:")
        for c in cmds:
            print(f"  {c}")
        if not a.yes:
            if not sys.stdin.isatty():
                raise HarnessConfigError("nothing installed", hint="harness setup --yes, or run the commands yourself")
            if input("Run these? [y/N] ").strip().lower() not in ("y", "yes"):
                raise HarnessConfigError("nothing installed")
        for c in cmds:
            print(f"+ {c}", flush=True)
            if subprocess.run(["bash", "-o", "pipefail", "-c", c]).returncode:
                raise HarnessConfigError(f"this failed: {c}", hint="fix it, then run harness setup again")
        if left := plan(agent, use_paseo):
            raise HarnessConfigError(
                f"still missing after installing: {'; '.join(left)}",
                hint="open a new shell and run harness setup again",
            )
    else:
        print("ok      every tool is installed")
    if a.tools_only:
        return 0

    changed = []
    policy, toml = graph.ROOT / cfg.policy.file, graph.ROOT / ".harness.toml"
    if agent:
        if any([set_key(policy, "agents", f"{r}_provider", agent) for r in ("builder", "reviewer", "planner")]):
            changed.append(cfg.policy.file)
    if a.runner and set_key(toml, "agents", "runner", a.runner):
        changed.append(".harness.toml")
    if use_paseo and not cfg.project.paseo_root and set_key(toml, "project", "paseo_root", str(graph.ROOT)):
        changed.append(".harness.toml")
    if changed:
        print(f"changed {', '.join(sorted(set(changed)))}: commit and push it")

    todo = []
    if subprocess.run(["gh", "auth", "status"], capture_output=True).returncode:
        todo.append("gh auth login")
    if use_paseo:
        print("ok      runner: paseo (start its daemon with `paseo daemon start`; it checks agent logins itself)")
    else:
        for name in [agent] if agent else sorted({m for m in providers()}):
            why = answers(name)
            print(f"ok      {name} answers" if not why else f"failed  {name}: {why}")
            if why:
                todo.append(f"log in: run `{name.partition('/')[0]}` once in a terminal")
    if todo:
        print("Left for you, then run harness setup again:")
        for t in todo:
            print(f"  {t}")
        return 1
    if tasks.on_github():
        tasks.create_labels()
    else:
        print("later   the PR labels: created by `harness loop start`, or by harness setup once the repo is on GitHub")
    print("next    harness doctor, then harness loop start")
    return 0


def providers() -> list[str]:
    from harness.config import agent_models

    return [m["provider"] for m in agent_models(graph.ROOT / graph._cfg.policy.file, graph._cfg.project.name).values()]
