"""`harness init` (new or existing repo), `harness upgrade`, `harness prompt`, `harness install-skill`."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from harness import __version__
from harness.config import HarnessConfigError, load_runtime_config

HARNESS_DIR = Path(__file__).resolve().parent
TEMPLATES = HARNESS_DIR / "templates"
CORE, FLEET = TEMPLATES / "repo", TEMPLATES / "fleet"
FLEET_ONLY = ("agents", "dash", "perf_nightly.py")  # package parts only the Paseo fleet needs
SHIMS = "scripts"  # harness-owned files under scripts/ in the templates: `upgrade` refreshes these too
OWN_SCRIPTS = ("scripts/check.sh", "scripts/init.sh")  # ... except these, which belong to the project
SKILL_DIRS = ("~/.claude/skills", "~/.agents/skills", "~/.config/opencode/skills")
BEGIN, END = "<!-- harness:begin -->", "<!-- harness:end -->"


def render(text: str, values: dict[str, str]) -> str:
    # Only known keys: workflow files contain GitHub's own ${{ ... }} expressions.
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def _git(target: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(target), *args], capture_output=True, text=True)


def main_branch(target: Path) -> str:
    """origin's default branch, else a local main/master, else the current branch."""
    r = _git(target, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r.returncode == 0:
        return r.stdout.strip().removeprefix("origin/")
    for b in ("main", "master"):
        if _git(target, "rev-parse", "-q", "--verify", f"refs/heads/{b}").returncode == 0:
            return b
    return _git(target, "branch", "--show-current").stdout.strip() or "main"


def detect(target: Path) -> tuple[str, str, str]:
    """(existing one-command gate or "", test command for a new check.sh or "", dependency install command or "")."""
    gate = test = setup = ""
    mk = target / "Makefile"
    if mk.is_file() and re.search(r"^check\s*:", mk.read_text(), re.M):
        gate = "make check"
    elif (target / "scripts/check.sh").is_file():
        gate = "bash scripts/check.sh"
    pkg = target / "package.json"
    if pkg.is_file():
        locks = {"pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "bun.lock": "bun", "bun.lockb": "bun"}
        pm = next((v for k, v in locks.items() if (target / k).exists()), "npm")
        ci = {"npm": "npm ci" if (target / "package-lock.json").exists() else "npm install"}
        setup = ci.get(pm, f"{pm} install --frozen-lockfile")
        try:
            scripts = json.loads(pkg.read_text()).get("scripts", {})
        except ValueError:
            scripts = {}
        name = next((n for n in ("check", "test") if n in scripts), None)
        if name == "check" and not gate:
            gate = f"{pm} run check"
        elif name:
            test = f"{pm} run {name}"
    elif (target / "pyproject.toml").is_file():
        uv = (target / "uv.lock").exists()
        test = "uv run pytest -q" if uv else "python3 -m pytest -q"
        setup = "uv sync --all-groups" if uv else "python3 -m pip install -q -e ."
    elif (target / "Cargo.toml").is_file():
        test = "cargo test -q"
    elif (target / "go.mod").is_file():
        test = "go test ./..."
    return gate, test, setup


def gate_files(target: Path, check_cmd: str) -> list[str]:
    """Files that define the gate, besides scripts/check.sh: whoever edits them edits what passing means."""
    words = [os.path.normpath(w) if w.startswith("./") else w for w in check_cmd.split()]  # rules match repo paths
    out = [w for w in words if (target / w).is_file() and w != "scripts/check.sh"]
    if words[:1] == ["make"]:
        out += [f for f in ("Makefile", "makefile", "GNUmakefile") if (target / f).is_file()]
    if words[:1] in (["npm"], ["pnpm"], ["yarn"], ["bun"]):
        out.append("package.json")
    return out


def has_fleet(target: Path) -> bool:
    return (target / "harness" / "agents").is_dir()


def copy_package(target: Path, fleet: bool) -> None:
    """Replace target/harness with this version. The copy is pinned: a repo changes harness only by `upgrade`."""
    skip = ["__pycache__", "templates", "skill", *(() if fleet else FLEET_ONLY)]
    dst = target / "harness"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(HARNESS_DIR, dst, ignore=shutil.ignore_patterns(*skip))


def template_files(fleet: bool) -> list[tuple[Path, Path]]:
    """[(template file, repo-relative destination)]"""
    roots = [CORE, FLEET] if fleet else [CORE]
    return sorted(((p, p.relative_to(r)) for r in roots for p in r.rglob("*") if p.is_file()), key=lambda x: x[1])


def write(src: Path, dst: Path, values: dict[str, str]) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(render(src.read_text(), values))
    dst.chmod(src.stat().st_mode)


def init(
    target: Path, name: str, prefix: str = "M", fleet: bool = False, check_cmd: str = ""
) -> tuple[list[str], list[str]]:
    """Add the harness to `target`, never overwriting a file. Returns (written, kept as they were)."""
    if (target / "harness").exists():
        if (target / ".harness.toml").exists():
            raise HarnessConfigError(f"{target} already has the harness", hint="harness upgrade [--fleet]")
        raise HarnessConfigError(f"{target}/harness exists and is not this tool", hint="rename that directory first")
    main = main_branch(target)
    if fleet and main != "main":
        raise HarnessConfigError(f"--fleet needs the main branch to be called 'main', not '{main}'")
    gate, test, setup = detect(target)
    check_cmd = check_cmd or gate or "bash scripts/check.sh"
    values = {
        "project": name,
        "prefix": prefix,
        "main": main,
        "check_cmd": check_cmd,
        "demo_cmd": "",
        "test_step": f'"tests|{test}"' if test else '# "tests|<your test command>"   <- nothing tests this project yet',
        "gate_files": "".join(f', "{f}"' for f in gate_files(target, check_cmd)),
        "setup": setup or ": # nothing to install yet",
    }
    copy_package(target, fleet)
    written, kept = ["harness/"], []
    for src, rel in template_files(fleet):
        if str(rel) == "scripts/check.sh" and check_cmd != "bash scripts/check.sh":
            continue  # the project's own gate is used
        if (target / rel).exists():
            kept.append(str(rel))
            continue
        write(src, target / rel, values)
        written.append(str(rel))
    if fleet:
        add_fleet_config(target)

    agents = target / "AGENTS.md"
    body = agents.read_text() if agents.exists() else f"# {name}\n\n<One paragraph: what this is and who uses it.>\n"
    if BEGIN not in body:
        agents.write_text(body.rstrip("\n") + "\n\n" + render((TEMPLATES / "AGENTS.section.md").read_text(), values))
        written.append("AGENTS.md")
    gi = target / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    if new := [x for x in (".harness/", ".logs/", "__pycache__/") if x not in lines]:
        gi.write_text("\n".join([*lines, *new]) + "\n")
        written.append(".gitignore")
    return written, kept


def add_fleet_config(target: Path) -> None:
    pol = target / "config" / "merge_policy.toml"
    if not re.search(r"^\[agents\]", pol.read_text(), re.M):
        pol.write_text(pol.read_text().rstrip("\n") + "\n\n" + (TEMPLATES / "fleet_policy.toml").read_text())


def upgrade(target: Path, fleet: bool = False) -> list[str]:
    """Refresh the harness-owned files. Returns templates that differ from the project's copy (left alone)."""
    if not (target / ".harness.toml").is_file():
        raise HarnessConfigError(f"{target} has no .harness.toml", hint="harness init")
    if (target / "harness").resolve() == HARNESS_DIR:
        raise HarnessConfigError("this is the repo's own copy", hint="run the installed `harness upgrade` instead")
    # --ignored: harness/ is replaced as a whole, so a file git ignores there would vanish without a trace
    dirty = _git(
        target, "status", "--porcelain", "--ignored", "--untracked-files=all", "--", "harness", "scripts", "AGENTS.md"
    )
    mine = [
        x[3:] for x in dirty.stdout.splitlines() if "__pycache__" not in x and not (x[:2] == "!!" and "scripts/" in x)
    ]
    if mine:
        raise HarnessConfigError(f"not committed: {', '.join(mine[:5])}", hint="commit, stash or move them first")
    fleet = fleet or has_fleet(target)
    cfg = load_runtime_config(target)
    if fleet and cfg.project.main_branch != "main":
        raise HarnessConfigError("--fleet needs the main branch to be called 'main'")
    copy_package(target, fleet)
    values = {"project": cfg.project.name, "check_cmd": cfg.check.cmd, "main": cfg.project.main_branch, "demo_cmd": ""}
    missing = []
    for src, rel in template_files(fleet):
        dst = target / rel
        if rel.parts[0] == SHIMS and str(rel) not in OWN_SCRIPTS:
            write(src, dst, values)
        elif not dst.exists() and str(rel) != "scripts/check.sh":
            missing.append(str(rel))
    if fleet:
        add_fleet_config(target)
    agents = target / "AGENTS.md"
    text = agents.read_text() if agents.exists() else ""
    if BEGIN in text and END in text:  # the marked section is harness-owned
        head, rest = text.split(BEGIN, 1)
        section = render((TEMPLATES / "AGENTS.section.md").read_text(), values).rstrip("\n")
        agents.write_text(head + section + rest.split(END, 1)[1])
    return missing


def effective_prompt(role: str, root: Path | None = None) -> str:
    """Project override (prompts.dir/<role>.md) else harness/prompts/<role>.md, placeholders filled."""
    root = root or HARNESS_DIR.parent
    cfg = load_runtime_config(root)
    override, generic = root / cfg.prompts.dir / f"{role}.md", HARNESS_DIR / "prompts" / f"{role}.md"
    src = override if override.is_file() else generic
    if not src.is_file():
        roles = ", ".join(sorted(p.stem for p in (HARNESS_DIR / "prompts").glob("*.md")))
        raise HarnessConfigError(f"no prompt for role '{role}'", hint=f"one of {roles}, or add {override}")
    main = cfg.project.main_branch
    remote = _git(root, "remote", "get-url", "origin").returncode == 0
    values = {
        "project": cfg.project.name,
        "check_cmd": cfg.check.cmd,
        "demo_cmd": cfg.demo.cmd,
        "main": main,
        "main_ref": f"origin/{main}" if remote else main,
    }
    return render(src.read_text(), values)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="harness init",
        description="Add the harness to a repo. A path that does not exist becomes a new git repo with a first commit; "
        "in an existing repo nothing is overwritten or committed.",
    )
    p.add_argument("path", type=Path, nargs="?", default=Path("."))
    p.add_argument("--name", help="project name (default: directory name)")
    p.add_argument("--prefix", default="M", help="milestone prefix; task ids look like <prefix>0-01 (default M)")
    p.add_argument(
        "--check-cmd", default="", help="the one command that must pass (default: detected, else scripts/check.sh)"
    )
    p.add_argument("--fleet", action="store_true", help="also install the Paseo loop and dashboard")
    a = p.parse_args(argv)
    target = a.path.resolve()
    name = a.name or target.name
    try:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):  # used in paths, cron tags and TOML
            raise HarnessConfigError(f"bad project name '{name}'", hint="letters, digits, . _ - (use --name)")
        if not re.fullmatch(r"[A-Z][A-Z0-9]*", a.prefix):
            raise HarnessConfigError(f"bad prefix '{a.prefix}'", hint="capital letters, e.g. M or API")
        if '"' in a.check_cmd or "\\" in a.check_cmd:
            raise HarnessConfigError("--check-cmd cannot contain quotes or backslashes", hint="put it in a script")
        new = not target.exists() or (target.is_dir() and not any(target.iterdir()))
        if new:
            if subprocess.run(["git", "var", "GIT_AUTHOR_IDENT"], capture_output=True).returncode:
                raise HarnessConfigError(
                    "git does not know who you are", hint="git config --global user.name / user.email"
                )
            target.mkdir(parents=True, exist_ok=True)
            _git(target, "init", "-q", "-b", "main")
        elif not (target / ".git").exists():
            raise HarnessConfigError(f"{target} is not the root of a git repo", hint=f"git -C {target} init")
        written, kept = init(target, name, a.prefix, a.fleet, a.check_cmd)
        if new:
            _git(target, "add", "-A")
            c = _git(target, "commit", "-q", "-m", "chore: add agent harness")
            if c.returncode:
                raise HarnessConfigError(
                    f"files written, first commit failed: {c.stderr.strip()}", hint="commit by hand"
                )
    except HarnessConfigError as err:
        print(f"ERROR harness-init: {err}", file=sys.stderr)
        return 1
    print(
        f"harness {__version__} added to {target}: {len(written)} paths written"
        + (", first commit made" if new else "")
    )
    if kept:
        print(f"kept yours (compare with the harness templates if you like): {', '.join(kept)}")
    if not new:
        print("review `git status`, then commit this to the main branch; `start` needs it there")
    print("next: scripts/harness doctor, then give an agent: scripts/harness prompt initializer")
    return 0


def upgrade_main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="harness upgrade", description="Refresh a repo's pinned harness to this version")
    p.add_argument("path", type=Path, nargs="?", default=Path("."))
    p.add_argument("--fleet", action="store_true", help="add the Paseo loop and dashboard")
    a = p.parse_args(argv)
    try:
        missing = upgrade(a.path.resolve(), a.fleet)
    except HarnessConfigError as err:
        print(f"ERROR harness-upgrade: {err}", file=sys.stderr)
        return 1
    print(f"harness upgraded to {__version__}; your config, prompts and workflow were not touched. Review `git diff`.")
    wf = load_runtime_config(a.path.resolve()).check.workflow
    if not (a.path / ".github" / "workflows" / wf).is_file():
        print(f"WARN no .github/workflows/{wf}: set check.workflow in .harness.toml, or CI on main reads as unknown")
    if missing:
        print(f"templates you do not have: {', '.join(missing)}")
    return 0


def prompt_main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="harness prompt", description="Print the effective role prompt")
    p.add_argument("role")
    a = p.parse_args(argv)
    try:
        print(effective_prompt(a.role), end="")
    except HarnessConfigError as err:
        print(f"ERROR harness-prompt: {err}", file=sys.stderr)
        return 1
    return 0


def skill_main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="harness install-skill", description="Install the `harness` skill for your agents")
    p.add_argument("--dir", action="append", help=f"skills directory (repeatable; default {', '.join(SKILL_DIRS)})")
    a = p.parse_args(argv)
    for d in a.dir or SKILL_DIRS:
        dst = Path(d).expanduser() / "harness"
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy(HARNESS_DIR / "skill" / "SKILL.md", dst / "SKILL.md")
        print(f"installed {dst}")
    return 0
