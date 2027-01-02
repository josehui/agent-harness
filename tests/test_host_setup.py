"""harness/agents/host_setup.sh: an extra agent host. The Mac is fake (uname, brew, launchctl); its bash 3.2 is not:
HOST_SETUP_BASH=<a bash 3.2> runs the script with it."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
URL = "https://box.example.ts.net"
LOCAL = "baseUrl: http://127.0.0.1:8000/v1\nmcp: http://127.0.0.1:9000\n"
FAKES = {
    "uname": "echo ${OS:-Darwin}",
    "brew": 'case "$1" in --prefix) echo "$HOME/brew";; list) grep -qx "$3" "$HOME/formulae" 2>/dev/null;;\n'
    '  install) shift 2; printf "%s\\n" "$@" >>"$HOME/formulae";; esac',
    "launchctl": 'case "$1" in print) [ -e "$HOME/loaded-${2##*/}" ];;\n'
    '  bootout) rm -f "$HOME/loaded-${2##*/}";;\n'
    '  bootstrap) f=${3##*/}; echo "${f%.plist}" >>"$HOME/started"; touch "$HOME/loaded-${f%.plist}";; esac',
    "tailscale": "echo 100.64.0.9",
    "crontab": '[ "$1" = - ] && cat >"$HOME/cron" || cat "$HOME/cron"',
    **dict.fromkeys(("npm", "node", "gh", "jq", "flock", "perl", "paseo", "omp"), ""),
}


class Machine:
    def __init__(self, tmp: Path) -> None:
        self.tmp, self.home, self.bin = tmp, tmp / "home", tmp / "bin"
        self.models = self.home / ".omp/agent/models.yml"
        self.models.parent.mkdir(parents=True)
        self.models.write_text(LOCAL)
        self.bin.mkdir()
        for name, body in FAKES.items():
            if body or not shutil.which(name):
                (self.bin / name).write_text(f"#!/bin/sh\n{body or 'exit 0'}\n")
                (self.bin / name).chmod(0o755)
        for name in ("gh", "omp", "paseo"):  # never the real ones
            (self.bin / name).write_text("#!/bin/sh\nexit 0\n")
            (self.bin / name).chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{self.bin}:{os.environ['PATH']}"}

    def repo(self, name: str, agents: str = "") -> Path:
        repo = self.tmp / f"my {name}"
        shutil.copytree(ROOT / "harness", repo / "harness", ignore=shutil.ignore_patterns("__pycache__"))
        (repo / "scripts").mkdir()
        (repo / "config").mkdir()
        shutil.copy(ROOT / "scripts/harness", repo / "scripts")
        (repo / ".harness.toml").write_text(f'[project]\nname = "{name}"\n')
        keys = "".join(f'{r}_provider = "omp/m"\n' for r in ("builder", "reviewer", "planner"))
        (repo / "config/merge_policy.toml").write_text(f"version = 1\n[agents]\n{keys}{agents}")
        return repo

    def setup(self, repo: Path, *args: str, rc: int = 0, **env: str) -> str:
        cmd = [os.environ.get("HOST_SETUP_BASH", "bash"), "harness/agents/host_setup.sh", "--name", "h1", *args]
        r = subprocess.run(cmd, cwd=repo, env=self.env | env, capture_output=True, text=True)
        assert r.returncode == rc, r.stdout + r.stderr
        return r.stdout + r.stderr

    def started(self) -> list[str]:
        return (self.home / "started").read_text().split()

    def password_works(self, out: str) -> bool:
        """The stored value is a bcrypt hash (Paseo refuses anything else), and of the printed password."""
        pw = re.search(r"<<<'(.+)'", out)
        stored = json.loads((self.home / ".paseo/config.json").read_text())["daemon"]["auth"]["password"]
        assert pw and re.fullmatch(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}", stored)
        if sys.platform == "darwin":  # its crypt() knows no bcrypt
            (self.tmp / "htpasswd").write_text(f"x:{stored}\n")
            return not subprocess.run(["htpasswd", "-vb", self.tmp / "htpasswd", "x", pw[1]]).returncode
        perl = ["perl", "-e", "print crypt($ARGV[0], $ARGV[1])", "--", pw[1], stored]
        return subprocess.run(perl, capture_output=True, text=True).stdout == stored


@pytest.fixture
def m(tmp_path: Path) -> Machine:
    if not shutil.which("jq"):
        pytest.skip("needs jq")
    return Machine(tmp_path)


def test_a_mac_serves_two_projects_and_a_rerun_changes_nothing(m: Machine) -> None:
    one, two = m.repo("one"), m.repo("two", "hosts_file = '~/.two/hosts.toml'\n")
    settings = (one / "config/merge_policy.toml").read_text(), (one / ".harness.toml").read_text()
    out = m.setup(one, "--model-url", URL + "/")
    assert "WARN" not in out and "~/.one/secrets/paseo-h1 <<<" in out
    assert '[[agents.host]]\n    name = "h1"\n    paseo = "100.64.0.9:6767"' in out
    assert settings == ((one / "config/merge_policy.toml").read_text(), (one / ".harness.toml").read_text())
    assert m.models.read_text() == LOCAL.replace("http://127.0.0.1:8000", URL)  # and not the other service
    config = m.home / ".paseo/config.json"
    assert config.stat().st_mode & 0o777 == 0o600 and not (m.home / "cron").exists()
    assert m.password_works(out) and not (m.home / ".paseo/harness-new-password").exists()

    before = config.read_text()
    m.setup(one)
    out = m.setup(two)
    assert config.read_text() == before and "<<<" not in out
    assert "~/.two/hosts.toml:\n    [[host]]" in out
    # once each: loading the daemon again would end its agents
    assert m.started() == ["harness.paseo", "harness.reap.one", "harness.reap.two"]
    assert (m.home / ".zprofile").read_text().count("# harness-host") == 1

    job = plistlib.loads((m.home / "Library/LaunchAgents/harness.reap.one.plist").read_bytes())
    (one / "harness/agents/reap.sh").write_text('echo "$REAP_LOCAL_ONLY $PATH"')
    got = subprocess.run(job["ProgramArguments"], env=m.env, capture_output=True, text=True).stdout
    assert got.startswith("1 ") and got.index("/coreutils/libexec/gnubin") < got.index(":/usr/bin:")

    moved = one.rename(m.tmp / "moved")
    m.setup(moved)
    assert m.started()[3:] == ["harness.reap.one"]
    assert str(moved) in (m.home / "Library/LaunchAgents/harness.reap.one.plist").read_text()


def test_only_agents_get_the_gnu_tools(m: Machine) -> None:
    for name in (".profile", ".bash_login"):
        (m.home / name).write_text("")
    m.setup(m.repo("one"))
    assert not (m.home / ".bash_profile").exists()  # it would hide the one bash reads now
    for agent in (True, False):
        env = m.env | ({"HARNESS_AGENT_HOST": "1"} if agent else {})
        out = subprocess.run(["bash", "-lc", "echo $PATH"], env=env, capture_output=True, text=True).stdout
        assert (f"{m.home}/brew/opt/coreutils/libexec/gnubin" in out) is agent  # PATH may hold the real ones


def test_it_says_why_the_loop_could_not_use_the_host(m: Machine) -> None:
    (m.home / ".paseo").mkdir()
    (m.home / ".paseo/config.json").write_text('{"daemon": {"listen": "127.0.0.1:6767"}}')
    (m.home / ".paseo/paseo.pid").write_text(f'{{"pid": {os.getpid()}}}')
    out = m.setup(m.repo("one"), "--listen", "10.0.0.5:6767")
    for why in ("expects a model endpoint", "daemon.listen", "no password", "a Paseo daemon runs", "--listen 10.0.0.5"):
        assert why in out
    assert m.started() == ["harness.reap.one"]


def test_linux_uses_cron_and_keeps_other_lines(m: Machine) -> None:
    (m.home / "cron").write_text("0 1 * * * mine\n")
    (m.bin / "tailscale").write_text("#!/bin/sh\nexit 1\n")
    repo = m.repo("one")
    assert "pass --listen" in m.setup(repo, rc=1, OS="Linux")
    cron_fake = (m.bin / "crontab").read_text()
    (m.bin / "crontab").write_text("#!/bin/sh\nexit 1\n")
    m.setup(repo, "--listen", "10.0.0.5:6767", rc=1, OS="Linux")
    (m.bin / "crontab").write_text(cron_fake)
    out = m.setup(repo, OS="Linux")
    assert m.password_works(out)  # the run that made it failed before printing it
    assert "10.0.0.5:6767" in out and "paseo daemon start" in out
    assert "WARN" not in m.setup(repo, "--listen", "10.0.0.5:6767", "--model-url", URL, OS="Linux")
    cron = (m.home / "cron").read_text()
    assert cron.startswith("0 1 * * * mine\n") and cron.count("reap.sh") == 1
    assert not (m.home / "formulae").exists() and not (m.home / "Library").exists()

    (repo / "harness/agents/reap.sh").write_text("type -P paseo node")
    job = cron.splitlines()[1].removeprefix("*/10 * * * * ")
    subprocess.run(["sh", "-c", job], env={"HOME": str(m.home), "PATH": "/usr/bin:/bin"}, check=True)
    found = (m.home / ".one/logs/reap.log").read_text().splitlines()
    assert found[0] == f"{m.bin}/paseo" and len(found) == 2
