"""The built-in agent runner: starts any agent CLI in its own git worktree, in the background. Needs no daemon.

It answers the part of the `paseo` command line the loop uses (run, ls, send, archive, workspace), so the loop does not
care which of the two is behind it. `[agents] runner` in .harness.toml picks one: "local", "paseo", or "auto"
(Paseo when project.paseo_root is set, else local).

State is in ~/.<project>/agents/: <id>.json (what was started), <id>.log (its output), worktrees/. An agent is running
exactly as long as its supervisor process holds a lock on <id>.lock, so a crash or reboot cannot leave a ghost.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from harness.config import HarnessConfig, HarnessConfigError, load_runtime_config

SHIM = Path(__file__).resolve().parent.parent / "scripts" / "harness"
# How each CLI runs one prompt to the end with nobody there to approve anything. {model} and {effort} may be empty:
# then the word and the flag before it are left out. Add or replace one with [agents.commands] in .harness.toml.
COMMANDS = {
    "claude": "claude -p --permission-mode bypassPermissions --model {model} --effort {effort} {prompt}",
    "codex": "codex exec --dangerously-bypass-approvals-and-sandbox --model {model} --effort {effort} {prompt}",
    "opencode": "opencode run --auto --model {model} {prompt}",
    "omp": "omp -p --auto-approve --model {model} --thinking {effort} {prompt}",
}
EARLY_EXIT_S = 5.0  # an agent that fails this soon never started: not logged in, unknown model, bad flag


def kind(cfg: HarnessConfig) -> str:
    want = cfg.agents.runner
    if want == "auto":
        return "paseo" if os.environ.get("HARNESS_PASEO_PROJECT_ROOT") or cfg.project.paseo_root else "local"
    if want not in ("local", "paseo"):
        raise HarnessConfigError(f"agents.runner is '{want}'", hint='use "auto", "local" or "paseo"')
    return want


def base_argv(cfg: HarnessConfig | None = None) -> list[str]:
    """What the loop calls instead of `paseo` on this machine."""
    cfg = cfg or load_runtime_config(SHIM.parent.parent)
    return ["paseo"] if kind(cfg) == "paseo" else [str(SHIM), "runner"]


def agent_argv(cfg: HarnessConfig, provider: str, effort: str, prompt: str) -> list[str]:
    """provider: "<agent>" or "<agent>/<model>"."""
    agent, _, model = provider.partition("/")
    template = (COMMANDS | cfg.agents.commands).get(agent)
    if template is None:
        known = ", ".join(sorted(COMMANDS | cfg.agents.commands))
        raise HarnessConfigError(f"unknown agent '{agent}'", hint=f"known: {known}; add it to [agents.commands]")
    if "{prompt}" not in template:
        raise HarnessConfigError(f"agents.commands.{agent} has no {{prompt}}", hint='e.g. "mycli --yes {prompt}"')
    out: list[str] = []
    for word in shlex.split(template):
        if any(k in word and not v for k, v in (("{model}", model), ("{effort}", effort))):
            if word in ("{model}", "{effort}") and out and out[-1].startswith("-"):
                out.pop()
            continue
        # prompt last: its text may itself contain "{model}"
        out.append(word.replace("{model}", model).replace("{effort}", effort).replace("{prompt}", prompt))
    return out


# --- state ----------------------------------------------------------------------------------------


def home(cfg: HarnessConfig) -> Path:
    d = Path.home() / f".{cfg.project.name}" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save(d: Path, rec: dict) -> None:
    tmp = d / f".{rec['id']}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(rec, indent=1))
    tmp.replace(d / f"{rec['id']}.json")


def load(d: Path, aid: str) -> dict:
    if not re.fullmatch(r"[0-9a-f]+", aid) or not (d / f"{aid}.json").is_file():
        raise HarnessConfigError(f"no agent '{aid}'", hint="harness loop status lists them")
    return json.loads((d / f"{aid}.json").read_text())


def is_running(d: Path, aid: str) -> bool:
    try:
        with (d / f"{aid}.lock").open() as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def records(d: Path) -> list[dict]:
    out = [json.loads(p.read_text()) for p in d.glob("*.json")]
    for r in out:
        r["status"] = "running" if is_running(d, r["id"]) else "closed"
    return sorted(out, key=lambda r: r["createdAt"])


def last_line(log: Path) -> str:
    try:
        text = log.read_text(errors="replace")[-4000:]
    except OSError:
        return ""
    lines = [re.sub(r"\x1b\[[0-9;]*m", "", x).strip() for x in text.splitlines()]
    return next((x for x in reversed(lines) if x), "")


# --- worktrees ------------------------------------------------------------------------------------


def git(cwd: Path | str, *a: str) -> str:
    r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise HarnessConfigError(f"git {' '.join(a[:3])} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def worktree_of(repo: Path, branch: str) -> str:
    path = ""
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line.removeprefix("worktree ")
        elif line == f"branch refs/heads/{branch}":
            return path
    return ""


def ref_exists(repo: Path, ref: str) -> bool:
    return not subprocess.run(["git", "rev-parse", "-q", "--verify", ref], cwd=repo, capture_output=True).returncode


def contained(repo: Path, a: str, b: str) -> bool:
    return not subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=repo, capture_output=True).returncode


def add_worktree(d: Path, aid: str, a: argparse.Namespace) -> tuple[str, bool]:
    """(directory, created). An existing branch gets its real name only when that loses nothing: if another worktree
    has it, or it holds commits that are not on origin, the agent works on a detached HEAD at origin's tip instead."""
    repo = Path(a.cwd).resolve()
    if a.worktree_mode == "branch-off":
        name, start = a.new_branch, a.base
        if ref_exists(repo, f"refs/heads/{name}") and not contained(repo, name, start):
            raise HarnessConfigError(f"branch {name} already exists with other commits", hint="push or delete it")
    else:
        name = a.branch
        if a.worktree_mode == "checkout-pr":
            r = subprocess.run(
                ["gh", "pr", "view", a.pr_number, "--json", "headRefName", "-q", ".headRefName"],
                cwd=repo, capture_output=True, text=True,
            )  # fmt: skip
            name = r.stdout.strip()
            if r.returncode or not name:
                raise HarnessConfigError(f"cannot read PR #{a.pr_number}: {r.stderr.strip()[:200]}")
        git(repo, "fetch", "-q", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}")
        start = f"origin/{name}"
    git(repo, "worktree", "prune")
    held = worktree_of(repo, name)
    ours = held and Path(held).parent == (d / "worktrees").resolve()
    if ours and not any(r["cwd"] == held and r["status"] == "running" for r in records(d)):
        # The previous agent on this branch is gone and left nothing behind: go on in its worktree.
        if not git(held, "status", "--porcelain") and contained(repo, name, start):
            git(held, "merge", "-q", "--ff-only", start)
            return held, False
    path = d / "worktrees" / f"{re.sub(r'[^A-Za-z0-9._-]+', '-', name)[:50]}-{aid[:6]}"
    path.parent.mkdir(exist_ok=True)
    if held or (ref_exists(repo, f"refs/heads/{name}") and not contained(repo, name, start)):
        git(repo, "worktree", "add", "-q", "--detach", str(path), start)
    else:
        track = "--no-track" if a.worktree_mode == "branch-off" else "--track"
        git(repo, "worktree", "add", "-q", track, "-B", name, str(path), start)
    return str(path.resolve()), True


def drop_worktree(repo: str, path: str) -> None:
    """The branch goes too when every commit on it is on origin."""
    if Path(path).is_dir():
        branch = git(path, "branch", "--show-current")
        git(repo, "worktree", "remove", "--force", path)
        if branch and git(repo, "branch", "-r", "--contains", f"refs/heads/{branch}"):
            git(repo, "branch", "-q", "-D", branch)
    else:
        git(repo, "worktree", "prune")


# --- commands -------------------------------------------------------------------------------------


def cmd_run(cfg: HarnessConfig, a: argparse.Namespace) -> int:
    d, aid = home(cfg), uuid.uuid4().hex[:12]
    argv = agent_argv(cfg, a.provider, a.thinking, a.prompt)
    if not shutil.which(argv[0]):
        raise HarnessConfigError(f"'{argv[0]}' is not on PATH", hint="harness setup")
    cwd, created = add_worktree(d, aid, a) if a.new_workspace == "worktree" else (str(Path(a.cwd).resolve()), False)
    rec = {
        "id": aid,
        "name": a.title,
        "provider": a.provider,
        "cwd": cwd,
        "repo": str(Path(a.cwd).resolve()),
        "worktree": a.new_workspace == "worktree",
        "labels": dict(x.split("=", 1) for x in a.label),
        "env": dict(x.split("=", 1) for x in a.env),
        "argv": argv,
        "timeout_s": cfg.agents.timeout_minutes * 60,
        "createdAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "exit": None,
    }
    save(d, rec)
    # The supervisor inherits nothing: not the terminal, and not the loop's own lock (close_fds).
    p = subprocess.Popen(
        [sys.executable, "-m", "harness.runner", "_supervise", str(d), aid],
        env=os.environ | {"PYTHONPATH": str(SHIM.parent.parent)},
        cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )  # fmt: skip
    try:
        failed = p.wait(EARLY_EXIT_S) != 0
    except subprocess.TimeoutExpired:
        failed = False
    if failed:
        why = last_line(d / f"{aid}.log") or "no output"
        (d / f"{aid}.json").unlink()
        if created:
            drop_worktree(rec["repo"], cwd)
        print(f"Error: {argv[0]} stopped at once: {why[:300]} (log {d / aid}.log)")
        return 1
    print(f"{aid} running {a.title}")
    return 0


def supervise(d: Path, aid: str) -> int:
    rec = load(d, aid)
    with (d / f"{aid}.lock").open("w") as lock, (d / f"{aid}.log").open("ab") as log:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A branch checked out from origin is pushed back to where it came from, whatever git's global default is.
        n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        push = {
            "GIT_CONFIG_COUNT": str(n + 1),
            f"GIT_CONFIG_KEY_{n}": "push.default",
            f"GIT_CONFIG_VALUE_{n}": "upstream",
        }
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"} | push | rec["env"]
        try:
            p = subprocess.Popen(rec["argv"], cwd=rec["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            rc = p.wait(rec["timeout_s"] or None)
        except OSError as err:
            log.write(f"cannot start: {err}\n".encode())
            rc = 127
        except subprocess.TimeoutExpired:
            log.write(f"\nstopped after {rec['timeout_s'] // 60} minutes (agents.timeout_minutes)\n".encode())
            rc = 124
        if (d / f"{aid}.json").is_file():  # archived while running: do not bring it back
            save(d, rec | {"exit": rc, "endedAt": datetime.now(UTC).isoformat(timespec="seconds")})
        lock.write(str(rc))
        if rc == 124:
            os.killpg(0, signal.SIGKILL)  # the agent and everything it started share this session
    return rc


def cmd_ls(cfg: HarnessConfig, a: argparse.Namespace) -> int:
    want = dict(x.split("=", 1) for x in a.label)
    out = []
    for r in records(home(cfg)):
        if all(r["labels"].get(k) == v for k, v in want.items()):
            out.append({k: r[k] for k in ("id", "name", "provider", "status", "cwd", "labels", "createdAt", "exit")})
    print(json.dumps(out))
    return 0


def cmd_archive(cfg: HarnessConfig, a: argparse.Namespace) -> int:
    d = home(cfg)
    load(d, a.id)
    if is_running(d, a.id):
        if not a.force:
            raise HarnessConfigError(f"{a.id} is running", hint="--force stops it")
        r = subprocess.run(
            ["pgrep", "-f", f"harness.runner _supervise {re.escape(str(d))} {a.id}$"], capture_output=True
        )
        for pid in map(int, r.stdout.split()):
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGTERM)
                    for _ in range(50):
                        if not is_running(d, a.id):
                            break
                        time.sleep(0.1)
                    os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    # The worktree stays until the loop has checked that nothing in it would be lost (reap.sh).
    old = d / "archived"
    old.mkdir(exist_ok=True)
    (d / f"{a.id}.json").replace(old / f"{a.id}.json")
    (d / f"{a.id}.lock").unlink(missing_ok=True)
    print(f"archived {a.id}")
    return 0


def workspaces(cfg: HarnessConfig) -> list[dict]:
    d = home(cfg)
    seen: dict[str, dict] = {}
    for p in [*d.glob("archived/*.json"), *d.glob("*.json")]:
        r = json.loads(p.read_text())
        if r["worktree"] and Path(r["cwd"]).is_dir():
            ws = {"workspaceId": Path(r["cwd"]).name, "project": cfg.project.name, "isolation": "worktree"}
            seen[r["cwd"]] = ws | {"cwd": r["cwd"], "name": r["name"], "repo": r["repo"]}
    return list(seen.values())


def cmd_workspace(cfg: HarnessConfig, a: argparse.Namespace) -> int:
    ws = workspaces(cfg)
    if a.what == "ls":
        print(json.dumps(ws))
    elif a.what == "archive":
        w = next((w for w in ws if w["workspaceId"] == a.id), None)
        if w is None:
            raise HarnessConfigError(f"no workspace '{a.id}'")
        if any(r["cwd"] == w["cwd"] for r in records(home(cfg))):
            raise HarnessConfigError(f"an agent still uses {a.id}", hint="archive the agent first")
        drop_worktree(w["repo"], w["cwd"])
        print(f"archived {a.id}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_supervise"]:
        return supervise(Path(argv[1]), argv[2])
    p = argparse.ArgumentParser(prog="harness runner", description="Built-in agent runner (what the loop calls)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("run", help="start an agent in the background")
    s.add_argument("prompt")
    s.add_argument("--title", default="agent")
    s.add_argument("--provider", required=True, help="<agent> or <agent>/<model>")
    s.add_argument("--thinking", default="")
    s.add_argument("--cwd", default=".")
    s.add_argument("--new-workspace", choices=["worktree"])
    s.add_argument("--worktree-mode", choices=["branch-off", "checkout-branch", "checkout-pr"], default="branch-off")
    s.add_argument("--new-branch")
    s.add_argument("--base", default="origin/main")
    s.add_argument("--branch")
    s.add_argument("--pr-number")
    s.add_argument("--label", action="append", default=[])
    s.add_argument("--env", action="append", default=[])
    s.add_argument("--no-wait", action="store_true", help="always so; accepted for the shared command line")
    s.set_defaults(f=cmd_run)
    s = sub.add_parser("ls", help="agents that are not archived, as JSON")
    s.add_argument("-g", action="store_true")
    s.add_argument("--json", action="store_true")
    s.add_argument("--label", action="append", default=[])
    s.set_defaults(f=cmd_ls)
    s = sub.add_parser("archive", help="forget an agent; --force stops it first")
    s.add_argument("id")
    s.add_argument("--force", action="store_true")
    s.set_defaults(f=cmd_archive)
    s = sub.add_parser("workspace", help="worktrees: ls | archive <id>")
    s.add_argument("what", choices=["ls", "archive"])
    s.add_argument("id", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(f=cmd_workspace)
    if argv[:1] == ["send"]:  # a finished run has no session to talk to; the loop starts a new agent instead
        print("Error: agents of the built-in runner take no messages", file=sys.stderr)
        return 1
    a = p.parse_args(argv)
    try:
        return a.f(load_runtime_config(SHIM.parent.parent), a)
    except HarnessConfigError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
