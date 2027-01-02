"""Harness configuration loader and dataclasses (stdlib only)."""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import typing
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


class HarnessConfigError(Exception):
    """Raised when harness configuration fails to load or resolve."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        if self.hint:
            return f"{self.message} (hint: {self.hint})"
        return self.message


@dataclass
class ProjectConfig:
    name: str = ""
    task_id_regex: str = r"^t/([A-Z][A-Z0-9]*-[0-9A-Za-z]+)"
    paseo_root: str = ""
    timezone: str = "UTC"
    graph_file: str = "work/graph.json"
    main_branch: str = "main"  # core commands honour it; the loop (harness/agents) requires "main"


@dataclass
class CheckConfig:
    cmd: str = "make check"
    ci_cmd: str = ""  # default: CI=true <cmd>
    pre_push_cmd: str = ""  # default: cmd. What the fleet asks an agent to pass before it pushes to a PR
    workflow: str = "harness.yml"  # GitHub workflow file whose job `ci` decides green / red

    def __post_init__(self) -> None:
        self.ci_cmd = self.ci_cmd or f"CI=true {self.cmd}"
        self.pre_push_cmd = self.pre_push_cmd or self.cmd


@dataclass
class DemoConfig:
    cmd: str = ""


@dataclass
class AgentsConfig:
    builder_provider: str = "claude"
    reviewer_provider: str = "claude"
    planner_provider: str = "claude"
    builder_thinking: str = "medium"
    reviewer_thinking: str = "medium"
    planner_thinking: str = "medium"
    max_builders: int = 2
    max_reviewers: int = 1
    auto_dispatch_tiers: list[str] = field(default_factory=lambda: ["T2", "T3"])
    night_tiers: list[str] = field(default_factory=lambda: ["T2", "T3"])
    max_open_director_prs: int = 3
    max_open_prs: int = 5
    inbox: bool = True  # ask_director.sh: waits on the Director go to the "<project>: Director inbox" agent
    runner: str = "auto"  # local | paseo | auto (paseo when project.paseo_root is set); see harness/runner.py
    timeout_minutes: int = 240  # built-in runner: an agent still going after this is stopped; 0 = never
    commands: dict[str, str] = field(default_factory=dict)  # built-in runner: {"<agent>": "<command> {prompt}"}
    director_host: str = ""  # the inbox agent's [[agents.host]] name; "" = the local daemon


@dataclass
class PromptsConfig:
    dir: str = "agents/prompts"


@dataclass
class LoopConfig:
    interval_minutes: int = 5
    relay_retry_minutes: int = 60  # a relayed CHANGES nobody works on is relayed once more (fix_feedback.sh)
    stall_minutes: int = 120  # red main, or a green approved PR nobody merges: one "Needs you" entry after this long
    shared_files: list[str] = field(default_factory=list)  # paths or globs that never hold a task back by overlap
    overlap_wait_minutes: int = 30  # held only by overlap this long with a slot free: start it anyway; 0 = never


@dataclass
class DashboardConfig:
    bind: str = "127.0.0.1"
    port: int = 8780
    poll_seconds: int = 20


@dataclass
class PolicyConfig:
    file: str = "config/merge_policy.toml"


@dataclass
class HarnessConfig:
    project: ProjectConfig = field(default_factory=ProjectConfig)
    check: CheckConfig = field(default_factory=CheckConfig)
    demo: DemoConfig = field(default_factory=DemoConfig)
    agents: AgentsConfig = field(default_factory=AgentsConfig)
    prompts: PromptsConfig = field(default_factory=PromptsConfig)
    loop: LoopConfig = field(default_factory=LoopConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


KNOWN_SECTIONS: dict[str, type] = {
    "project": ProjectConfig,
    "check": CheckConfig,
    "demo": DemoConfig,
    "agents": AgentsConfig,
    "prompts": PromptsConfig,
    "loop": LoopConfig,
    "dashboard": DashboardConfig,
    "policy": PolicyConfig,
}


def find_repo_root(start: Path | None = None) -> Path:
    """Find repository root by walking up from start directory."""
    cur = (start or Path.cwd()).resolve()
    for parent in [cur, *cur.parents]:
        if (parent / ".harness.toml").is_file() or (parent / ".git").exists():
            return parent
    return cur


def find_config_file(start: Path | None = None) -> Path:
    """Locate .harness.toml via HARNESS_CONFIG env var or repo discovery."""
    env_path = os.environ.get("HARNESS_CONFIG")
    if env_path:
        return Path(env_path).resolve()
    return find_repo_root(start) / ".harness.toml"


def _err(key: str, expected: str, got: Any, hint: str) -> None:
    raise HarnessConfigError(f"invalid value for '{key}': expected {expected}, got {got}", hint=hint)


def _coerce_val(key: str, target_type: Any, val: Any) -> Any:
    origin = typing.get_origin(target_type)
    if target_type is int:
        if isinstance(val, bool):
            _err(key, "int", f"bool ({val!r})", f"set '{key}' to an integer, not a boolean")
        if isinstance(val, int):
            return val
        if isinstance(val, str):
            try:
                return int(val)
            except ValueError as err:
                raise HarnessConfigError(
                    f"invalid value for '{key}': expected int, got {val!r}",
                    hint=f"set '{key}' to an integer",
                ) from err
        _err(key, "int", type(val).__name__, f"set '{key}' to an integer")
    if target_type is str:
        if not isinstance(val, str):
            _err(key, "str", type(val).__name__, f"set '{key}' to a string in TOML")
        return val
    if target_type is bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, str) and val.lower() in ("true", "false"):
            return val.lower() == "true"
        _err(key, "bool", type(val).__name__, f"set '{key}' to true or false")
    if origin is dict:
        if not isinstance(val, dict) or not all(isinstance(v, str) for v in val.values()):
            _err(key, "a table of strings", type(val).__name__, f'[{key}] with lines like name = "command"')
        return val
    if origin is list or target_type is list:
        if not isinstance(val, list):
            _err(key, "list", f"{type(val).__name__} ({val!r})", f"set '{key}' to a list in TOML")
        return [str(x) for x in val]
    return val


def load_config_with_warnings(path: Path | str | None = None) -> tuple[HarnessConfig, list[str]]:
    """Load config from path or default location, returning (config, warnings)."""
    target = Path(path).resolve() if path else find_config_file()
    if not target.is_file():
        return HarnessConfig(), []

    try:
        with open(target, "rb") as f:
            raw_data = tomllib.load(f)
    except tomllib.TOMLDecodeError as err:
        raise HarnessConfigError(
            f"failed to parse {target}: {err}",
            hint=f"fix the TOML syntax in {target} (see https://toml.io), or delete the file to use defaults",
        ) from err
    except OSError as err:
        raise HarnessConfigError(
            f"cannot read config file {target}: {err}",
            hint="check permissions and path",
        ) from err

    warnings: list[str] = []
    section_instances: dict[str, Any] = {}

    for sec_name, sec_cls in KNOWN_SECTIONS.items():
        sec_raw = raw_data.get(sec_name)
        if sec_raw is None:
            section_instances[sec_name] = sec_cls()
            continue
        if not isinstance(sec_raw, dict):
            warnings.append(f"expected section '[{sec_name}]' to be a table, got {type(sec_raw).__name__}")
            section_instances[sec_name] = sec_cls()
            continue

        hints = typing.get_type_hints(sec_cls)
        kwargs: dict[str, Any] = {}
        for k, v in sec_raw.items():
            if k not in hints:
                warnings.append(f"unknown config key '{sec_name}.{k}'")
            else:
                kwargs[k] = _coerce_val(f"{sec_name}.{k}", hints[k], v)

        section_instances[sec_name] = sec_cls(**kwargs)

    for top_k in raw_data:
        if top_k not in KNOWN_SECTIONS:
            warnings.append(f"unknown config section or key '{top_k}'")

    return HarnessConfig(**section_instances), warnings


def load_config(path: Path | str | None = None, warn: bool = True) -> HarnessConfig:
    """Load configuration and optionally emit warnings to stderr."""
    config, warnings = load_config_with_warnings(path)
    if warn:
        for w in warnings:
            print(f"WARN harness: {w}", file=sys.stderr)
    return config


def load_runtime_config(root: Path) -> HarnessConfig:
    """Config used by harness commands: $HARNESS_CONFIG, else <root>/.harness.toml.

    A missing <root>/.harness.toml means defaults (e.g. a base-branch checkout that predates it).
    An explicit $HARNESS_CONFIG that doesn't exist, or any invalid file, raises HarnessConfigError.
    """
    env_path = os.environ.get("HARNESS_CONFIG")
    if env_path:
        target = Path(env_path).expanduser().resolve()
        if not target.is_file():
            raise HarnessConfigError(
                f"HARNESS_CONFIG points to missing file {target}",
                hint="fix the path or unset HARNESS_CONFIG to use <repo>/.harness.toml",
            )
        return load_config(target)
    return load_config(root / ".harness.toml")


def get_config_value(cfg: HarnessConfig, dotted_key: str) -> Any:
    """Retrieve value of a dotted key (e.g. 'project.name'). Raises HarnessConfigError on missing key."""
    cur: Any = cfg
    for part in dotted_key.split("."):
        if dataclasses.is_dataclass(cur) and hasattr(cur, part):
            cur = getattr(cur, part)
        elif isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            raise HarnessConfigError(
                f"unknown config key '{dotted_key}'",
                hint="run 'harness config --json' to see all available keys",
            )
    return cur


# --- Agent hosts ------------------------------------------------------------------
# `[[agents.host]]` in the merge policy: more than one Paseo daemon. No host block = today's single
# local daemon (the shell helpers in harness/agents/_common.sh then never call into this code).
# CLI for those helpers: python3 -m harness.config hosts --policy P --project N --graph G <cmd> ...
# A public repo keeps its machines out of git: `hosts_file = "~/.<project>/hosts.toml"` under [agents] names a file with
# the same tables as [[host]]. Where that file does not exist (CI, another machine) there is only the local daemon.
# Secrets: only `env:VAR` / `file:~/.<project>/...` (mode 0600) references live in git; the value
# reaches `paseo` as env PASEO_PASSWORD, never argv, logs or dash state.

HOST_KEYS = {
    "name", "paseo", "max_builders", "max_reviewers", "project_root",
    "local_data", "secret", "allow_unauthenticated", "ssh",
}  # fmt: skip
PROBE_TTL_S = 120  # one probe per host per loop pass (the loop runs every 5 min)
_CLEAN_ENV = ("PASEO_PASSWORD", "PASEO_HOST", "PASEO_AGENT_ID", "PASEO_AGENT_CWD", "PASEO_WORKSPACE_ID")
Run = Callable[[list[str], dict[str, str], float], subprocess.CompletedProcess]


def archive_files(graph_path: Path) -> list[Path]:
    """Archived tasks of finished milestones: <graph dir>/archive/graph-<milestone>.json."""
    return sorted((graph_path.parent / "archive").glob("graph-*.json"))


def archived_tasks(graph_path: Path) -> list[dict]:
    return [t for f in archive_files(graph_path) for t in json.loads(f.read_text()).get("tasks", [])]


def _run(argv: list[str], env: dict[str, str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)


def load_hosts(policy: Path) -> tuple[list[dict], dict]:
    """(hosts, [agents] table). Missing policy file = no hosts. Any invalid entry raises."""
    try:
        agents = tomllib.loads(policy.read_text()).get("agents", {})
    except FileNotFoundError:
        return [], {}
    except tomllib.TOMLDecodeError as err:
        raise HarnessConfigError(f"failed to parse {policy}: {err}", hint="fix the TOML syntax") from err
    raw, source = agents.get("host", []), "agents.host"
    if ref := agents.get("hosts_file"):
        if raw:
            raise HarnessConfigError("both agents.host and agents.hosts_file are set", hint="keep one")
        if not isinstance(ref, str):
            raise HarnessConfigError("agents.hosts_file must be a string", hint='e.g. "~/.<project>/hosts.toml"')
        path = Path(ref).expanduser()
        try:
            tables = tomllib.loads(path.read_text())
        except FileNotFoundError:
            tables = {}
        except (OSError, ValueError) as err:  # ValueError: bad TOML or not UTF-8
            raise HarnessConfigError(f"cannot read {path}: {err}", hint="fix it, or remove agents.hosts_file") from err
        # a misnamed table would read as "no other machines", and their agents as gone
        if unknown := sorted(set(tables) - {"host"}):
            raise HarnessConfigError(f"{path}: unknown key(s) {unknown}", hint="write each machine as [[host]]")
        raw, source = tables.get("host", []), f"{path}: host"
    if not isinstance(raw, list):
        raise HarnessConfigError(f"{source} must be an array of tables", hint="use [[...]], one per machine")
    hosts: list[dict] = []
    for i, h in enumerate(raw):
        where = f"{source}[{i}]"
        if not isinstance(h, dict):
            raise HarnessConfigError(f"{where} must be a table", hint="use [[...]], one per machine")
        if unknown := sorted(set(h) - HOST_KEYS):
            raise HarnessConfigError(f"{where}: unknown key(s) {unknown}", hint=f"use {sorted(HOST_KEYS)}")
        name = h.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name or ""):
            raise HarnessConfigError(f"{where}: name must be [A-Za-z0-9_.-]+", hint='e.g. name = "build-1"')
        if name in {x["name"] for x in hosts}:
            raise HarnessConfigError(f"{where}: duplicate host name '{name}'", hint="names must be unique")
        for k in ("max_builders", "max_reviewers"):
            if not isinstance(h.get(k), int) or isinstance(h.get(k), bool) or h[k] < 0:
                raise HarnessConfigError(f"host {name}: {k} must be an integer >= 0", hint=f"set {k}")
        if h.get("local_data", False) not in (True, False, "mirror"):
            raise HarnessConfigError(f'host {name}: local_data must be true, false or "mirror"', hint="")
        secret = h.get("secret")
        if secret is not None and not (isinstance(secret, str) and re.match(r"(env|file):.", secret)):
            # never echo the value: it may be a pasted password
            raise HarnessConfigError(
                f"host {name}: secret must be a reference 'env:VAR' or 'file:~/.<project>/<file>'",
                hint="literal secrets are not allowed here; move the value to an env var or a 0600 file",
            )
        if not isinstance(h.get("allow_unauthenticated", False), bool):
            raise HarnessConfigError(f"host {name}: allow_unauthenticated must be true or false", hint="")
        for k in ("paseo", "project_root", "ssh"):
            if not isinstance(h.get(k, ""), str):
                raise HarnessConfigError(f"host {name}: {k} must be a string", hint="")
        hosts.append(
            {"paseo": "", "project_root": "", "ssh": "", "local_data": False, "allow_unauthenticated": False} | h
        )
    if sum(not h["paseo"] for h in hosts) > 1:
        raise HarnessConfigError('more than one host with paseo = "" (the local daemon)', hint="keep one")
    return hosts, agents


# --- Runtime agent caps -------------------------------------------------------------
# ~/.<project>/state/agent-caps.json = {"<host>": {"builder": n, "reviewer": n}}; host "local" when there is
# no [[agents.host]] block. Git caps are the ceiling; a missing/bad file or entry = the git value.
CAP_ROLES = ("builder", "reviewer")


def caps_file(project: str) -> Path:
    return Path.home() / f".{project}" / "state" / "agent-caps.json"


def _caps_raw(project: str) -> dict:
    try:
        d = json.loads(caps_file(project).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _file_val(raw: dict, host: str, role: str) -> int | None:
    e = raw.get(host)
    v = e.get(role) if isinstance(e, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def cap_ceilings(policy: Path) -> dict[str, dict[str, int]]:
    """Git caps per host and role; the single `local` host from [agents] max_* when no host block."""
    hosts, agents = load_hosts(policy)
    if hosts:
        return {h["name"]: {"builder": h["max_builders"], "reviewer": h["max_reviewers"]} for h in hosts}
    return {
        "local": {
            "builder": int(agents.get("max_builders", 2)),
            "reviewer": int(agents.get("max_reviewers", 1)),
        }
    }


def _effective(ceil: dict[str, dict[str, int]], raw: dict) -> dict[str, dict[str, dict[str, int]]]:
    out: dict[str, dict[str, dict[str, int]]] = {}
    for n, c in ceil.items():
        out[n] = {}
        for r in CAP_ROLES:
            v = _file_val(raw, n, r)
            out[n][r] = {"cap": c[r] if v is None else min(v, c[r]), "ceiling": c[r]}
    return out


def agent_caps(policy: Path, project: str) -> dict[str, dict[str, dict[str, int]]]:
    """{host: {role: {"cap": effective, "ceiling": git}}}."""
    return _effective(cap_ceilings(policy), _caps_raw(project))


def caps_pause(policy: Path, project: str) -> bool:
    """The caps FILE sets builder = 0 on every host (≡ pause-dispatch). Git or env zeros never count."""
    raw = _caps_raw(project)
    return all(_file_val(raw, n, "builder") == 0 for n in cap_ceilings(policy))


def update_agent_caps(policy: Path, project: str, host: str, caps: dict[str, int]) -> tuple[dict, dict]:
    """Merge caps for one host into the file (locked read-modify-write); (before, after) effective caps."""
    ceil = cap_ceilings(policy)
    p = caps_file(project)
    p.parent.mkdir(parents=True, exist_ok=True)
    with (p.parent / ".agent-caps.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        raw = _caps_raw(project)
        before = {r: v["cap"] for r, v in _effective(ceil, raw)[host].items()}
        keep = {r: v for r in CAP_ROLES if (v := _file_val(raw, host, r)) is not None}
        raw[host] = keep | caps
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, indent=1, sort_keys=True))
        tmp.replace(p)
        after = {r: v["cap"] for r, v in _effective(ceil, raw)[host].items()}
    return before, after


# --- Runtime agent models ------------------------------------------------------------------
# ~/.<project>/state/agent-models.json = {"<role>": {"provider": "omp/router/model-d", "thinking": "high"}}.
# Set from the dashboard so switching model needs no PR. Precedence: env HARNESS_<ROLE>_* > file > git.
MODEL_ROLES = ("builder", "reviewer", "fixer")
PROVIDER_RE = re.compile(r"[a-z][a-z0-9-]*/[A-Za-z0-9._/-]+")
THINKING_RE = re.compile(r"[a-z]{0,16}")


def models_file(project: str) -> Path:
    return Path.home() / f".{project}" / "state" / "agent-models.json"


def _models_raw(project: str) -> dict:
    try:
        d = json.loads(models_file(project).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def agent_models(policy: Path, project: str) -> dict[str, dict[str, str]]:
    """{role: {"provider", "thinking", "source": "runtime"|"git"|"builder"}}. Fixer keys missing from both
    the file and git inherit the builder's effective value (source "builder" when both are inherited)."""
    _, a = load_hosts(policy)
    raw = _models_raw(project)
    out: dict[str, dict[str, str]] = {}
    for r in MODEL_ROLES:  # builder before fixer
        dflt = out["builder"] if r == "fixer" else {"provider": "claude", "thinking": "medium"}
        git = {k: str(a.get(f"{r}_{k}", dflt[k])) for k in ("provider", "thinking")}
        own = r != "fixer" or any(f"fixer_{k}" in a for k in ("provider", "thinking"))
        e = raw.get(r)
        if (
            isinstance(e, dict)
            and PROVIDER_RE.fullmatch(str(e.get("provider", "")))
            and THINKING_RE.fullmatch(str(e.get("thinking", "")))
        ):
            out[r] = {"provider": e["provider"], "thinking": e.get("thinking", ""), "source": "runtime"}
        else:
            out[r] = git | {"source": "git" if own else "builder"}
    return out


def update_agent_model(project: str, role: str, provider: str, thinking: str) -> None:
    """Set one role (provider "" = drop the runtime entry, back to git). Locked read-modify-write."""
    p = models_file(project)
    p.parent.mkdir(parents=True, exist_ok=True)
    with (p.parent / ".agent-models.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        raw = _models_raw(project)
        if provider:
            raw[role] = {"provider": provider, "thinking": thinking}
        else:
            raw.pop(role, None)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, indent=1, sort_keys=True))
        tmp.replace(p)


def host_secret(h: dict, project: str) -> str | None:
    """The daemon password for host h, or None. Raises (without the value) on a bad reference/file."""
    ref = h.get("secret")
    if not ref:
        return None
    kind, _, val = ref.partition(":")
    if kind == "env":
        if not os.environ.get(val):
            raise HarnessConfigError(f"host {h['name']}: env var {val} is not set", hint=f"export {val}")
        return os.environ[val]
    p = Path(val).expanduser().resolve()
    base = (Path.home() / f".{project}").resolve()
    if base not in p.parents:
        raise HarnessConfigError(f"host {h['name']}: secret file must be under {base}", hint="move it there")
    try:
        mode = p.stat().st_mode & 0o777
    except OSError as err:
        raise HarnessConfigError(f"host {h['name']}: cannot read secret file {p}", hint=str(err)) from err
    if mode != 0o600:
        raise HarnessConfigError(
            f"host {h['name']}: secret file {p} has mode {mode:o}, must be 600", hint=f"chmod 600 {p}"
        )
    return p.read_text().strip()


def _host_env(h: dict, project: str, creds: bool = True) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _CLEAN_ENV}
    if h["paseo"] and creds and (s := host_secret(h, project)):
        env["PASEO_PASSWORD"] = s
    return env


def _argv(h: dict, args: list[str]) -> list[str]:
    return ["paseo", "--host", h["paseo"], *args] if h["paseo"] else [*local_runner(), *args]


def local_runner() -> list[str]:
    """`paseo`, or the built-in runner that takes the same arguments."""
    from harness import runner  # late: runner imports this module

    return runner.base_argv()


def _reply(r: subprocess.CompletedProcess) -> Any:
    """The CLI's JSON reply. The real `paseo` prints errors on stderr with an empty stdout (otherwise
    AUTH_REQUIRED read as `down`, so a password-protected host never came up)."""
    for s in (r.stdout, r.stderr):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return None


def probe(h: dict, project: str, timeout: float, run: Run = _run) -> str:
    """Call a remote daemon with NO credentials: open (admits anyone) | protected | down."""
    try:
        # empty PASEO_HOME: no ~/.paseo/local-credential fallback either (checked by hand;
        # --home together with --host is rejected by the CLI as TARGET_AMBIGUOUS)
        with tempfile.TemporaryDirectory(prefix="paseo-probe-") as home:
            env = _host_env(h, project, creds=False) | {"PASEO_HOME": home}
            r = run(_argv(h, ["ls", "-g", "--json"]), env, timeout)
    except (subprocess.TimeoutExpired, OSError):
        return "down"
    out = _reply(r)
    if isinstance(out, list):
        return "open"
    code = str((out or {}).get("error", {}).get("code", "")) if isinstance(out, dict) else ""
    if code in ("AUTH_REQUIRED", "AUTH_FAILED") or "401" in (r.stdout + r.stderr):
        return "protected"
    return "down"


def _name_match(a: dict, args: list[str], project: str) -> bool:
    # ponytail: cached listings (down host) carry no labels; match labels on the agent name the
    # launchers set ("<project>: <ID> <role> [PR #N]"). Exact once paseo ls --json returns labels.
    name = a.get("name") or ""
    for k, v in (x.split("=", 1) for x in args[1::2] if "=" in x):
        if k == "task" and not name.startswith(f"{project}: {v} "):
            return False
        if k == "role" and v not in name:
            return False
        if k == "pr" and f"PR #{v}" not in name:
            return False
    return True


class Hosts:
    """Per-host listing, state, placement and leases. State: ~/.<project>/state/{hosts.json,leases/}."""

    def __init__(self, policy: Path, project: str, graph: Path | None = None, run: Run = _run) -> None:
        self.hosts, agents = load_hosts(policy)
        self.policy, self.project, self.graph, self.run = policy, project, graph, run
        self.timeout = float(agents.get("host_timeout_s", 5))
        self.grace_s = float(agents.get("host_down_grace_min", 20)) * 60
        self.state_dir = Path.home() / f".{project}" / "state"
        self.state_file = self.state_dir / "hosts.json"
        self.errors: list[str] = []

    def _load(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, st: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st, indent=1))
        tmp.replace(self.state_file)

    def poll(self, args: list[str] | None = None, now: float | None = None) -> tuple[list[dict], dict]:
        """All hosts in parallel, each with its own timeout → (merged agents tagged .host, state)."""
        args, now = list(args or []), now or time.time()
        st = self._load()

        def one(h: dict) -> tuple[dict, list[dict]]:
            rec = dict(st.get(h["name"], {}))
            rec.pop("why", None)
            try:
                env = _host_env(h, self.project)  # secret problems → refused, before any call
                if h["paseo"] and now - rec.get("probe_at", 0) > PROBE_TTL_S:
                    rec["probe"], rec["probe_at"] = probe(h, self.project, self.timeout, self.run), now
                    if rec["probe"] == "down":  # one timeout per down host, not two
                        rec["probe_at"] = 0
                        raise OSError("no answer")
                r = self.run(_argv(h, ["ls", "-g", *args, "--json"]), env, self.timeout)
                data = _reply(r)
                if not isinstance(data, list):
                    code = ((data or {}).get("error") or {}).get("code", "bad reply")
                    if str(code).startswith("AUTH_"):
                        raise HarnessConfigError(f"daemon rejected the credentials ({code})", hint="check secret")
                    raise ValueError(code)
            except HarnessConfigError as err:
                rec.update(state="refused", why=err.message)
                return rec, []
            except (subprocess.TimeoutExpired, OSError, ValueError, AttributeError) as err:
                rec["down_since"] = rec.get("down_since") or now
                rec.update(state="down", why=f"{type(err).__name__}: {err}"[:80])
                if now - rec["down_since"] < self.grace_s:  # still counted until the grace period ends
                    cached = [a for a in rec.get("agents", []) if _name_match(a, args, self.project)]
                    return rec, [a | {"host": h["name"], "host_down": True} for a in cached]
                return rec, []
            rec.update(state="up", down_since=None, last_ok=now)
            if not args:
                rec["agents"] = [{k: a.get(k) for k in ("id", "name", "status", "cwd")} for a in data]
            if h["paseo"] and rec.get("probe") == "open" and not h["allow_unauthenticated"]:
                rec.update(state="refused", why="daemon admits unauthenticated requests")
            return rec, [a | {"host": h["name"]} for a in data]

        with ThreadPoolExecutor(max_workers=max(1, len(self.hosts))) as ex:
            results = list(ex.map(one, self.hosts))
        agents: list[dict] = []
        cur = self._load()  # merge: another script may have written meanwhile
        for h, (rec, got) in zip(self.hosts, results, strict=True):
            if args and "agents" in cur.get(h["name"], {}):
                rec["agents"] = cur[h["name"]]["agents"]
            cur[h["name"]] = rec
            agents += got
        self._save(cur)
        return agents, cur

    def workspaces(self) -> list[dict]:
        """`workspace ls` on every host that is up (last poll), in parallel, tagged .host."""
        st = self._load()

        def one(h: dict) -> list[dict]:
            if st.get(h["name"], {}).get("state") != "up":
                return []
            try:
                r = self.run(_argv(h, ["workspace", "ls", "--json"]), _host_env(h, self.project), self.timeout)
                return [w | {"host": h["name"]} for w in json.loads(r.stdout or "[]")]
            except (subprocess.TimeoutExpired, OSError, ValueError, TypeError, HarnessConfigError):
                return []

        with ThreadPoolExecutor(max_workers=max(1, len(self.hosts))) as ex:
            return [w for ws in ex.map(one, self.hosts) for w in ws]

    def task_field(self, task: str, key: str) -> Any:
        gp = self.graph or Path("work/graph.json")
        try:
            ts = json.loads(gp.read_text()).get("tasks", []) + archived_tasks(gp)
        except (OSError, ValueError):
            return None
        return next((t.get(key) for t in ts if t.get("id") == task), None)

    def lease(self, task: str) -> dict | None:
        try:
            return json.loads((self.state_dir / "leases" / f"{task}.json").read_text())
        except (OSError, ValueError):
            return None

    def write_lease(self, task: str, agent: str, host: str, tip: str) -> dict:
        """Record who owns <task> now, BEFORE the resume starts. Stale = the task's agents on other hosts."""
        st = self._load()
        stale = [
            {"host": n, "id": a.get("id")}
            for n, rec in st.items()
            if n != host
            for a in rec.get("agents", [])
            if (a.get("name") or "").startswith(f"{self.project}: {task} ") and a.get("status") != "closed"
        ]
        lease = {"task": task, "agent": agent, "host": host, "tip": tip, "ts": time.time(), "stale": stale}
        d = self.state_dir / "leases"
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{task}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(lease))
        tmp.replace(d / f"{task}.json")
        return lease

    def stale_agents(self) -> list[tuple[str, str, str]]:
        """(host, agent id, task) of agents fenced off by a lease (archive them when the host is back)."""
        d = self.state_dir / "leases"
        out = []
        for p in sorted(d.glob("*.json")) if d.is_dir() else []:
            lease = json.loads(p.read_text())
            out += [(s["host"], s["id"], lease["task"]) for s in lease.get("stale", []) if s.get("id")]
        return out

    def pick(self, role: str, task: str = "", launched: list[str] | None = None) -> tuple[str | None, str]:
        """Host for a new <role> agent (most free slots), or (None, why). Never exceeds a host cap."""
        launched = launched or []
        caps = _effective(cap_ceilings(self.policy), _caps_raw(self.project))  # runtime file, read each call
        running, st = self.poll(["--label", f"role={role}"])
        running = own_agents(running, self.project)
        need = self.task_field(task, "needs_local_data") if task else None
        ok_data = {True: (True,), "read": (True, "mirror")}.get(need, (True, False, "mirror"))
        prefer = ""
        if task and role != "builder":
            lease = self.lease(task)
            if lease:
                prefer = lease["host"]
            else:
                b, _ = self.poll(["--label", "role=builder", "--label", f"task={task}"])
                prefer = next((a["host"] for a in own_agents(b, self.project) if a.get("status") != "closed"), "")
        free: dict[str, float] = {}
        why = []
        for h in self.hosts:
            n, s = h["name"], st.get(h["name"], {}).get("state")
            if s != "up":
                why.append(f"{n} {s}")
                continue
            if h["local_data"] not in ok_data:
                why.append(f"{n} local_data={h['local_data']}")
                continue
            used = sum(a["host"] == n and a.get("status") == "running" for a in running) + launched.count(n)
            free[n] = caps[n][role]["cap"] - used if role in CAP_ROLES else float("inf")  # fixers uncapped
            if free[n] <= 0:
                why.append(f"{n} full")
        if prefer in free and free[prefer] > 0:
            return prefer, ""
        best = max((n for n in free if free[n] > 0), key=lambda n: free[n], default=None)
        return best, "" if best else (", ".join(why) or "no hosts")

    def view(self, agents: list[dict], st: dict) -> list[dict]:
        """Dash rows: no secret, no endpoint: name, state, running per role."""
        rows = []
        caps = agent_caps(self.policy, self.project)
        for h in self.hosts:
            mine = [
                a
                for a in own_agents(agents, self.project)
                if a.get("host") == h["name"] and a.get("status") == "running"
            ]
            state = st.get(h["name"], {}).get("state", "down")
            rows.append({"name": h["name"], "state": state, "running": _roles(mine), "caps": caps[h["name"]]})
        return rows


def own_agents(agents: list[dict], project: str) -> list[dict]:
    """Like paseo_ls_all in _common.sh: projects that share a Paseo do not count against each other's slots."""
    return [a for a in agents if (a.get("name") or "").startswith(f"{project}: ")]


def _roles(running: list[dict]) -> dict[str, int]:
    names = [a.get("name") or "" for a in running]
    return {r: sum(f" {r}" in n for n in names) for r in ("builder", "reviewer", "fixer")}


def list_agents(policy: Path, project: str, runner: Callable[[list[str]], str]) -> tuple[list[dict], list[dict]]:
    """(agents tagged .host, host rows) for `harness dash`. No host block: the one local `paseo ls`."""
    hosts = Hosts(policy, project)
    if not hosts.hosts:
        agents = [a | {"host": "local"} for a in json.loads(runner([*local_runner(), "ls", "-g", "--json"]))]
        running = [a for a in own_agents(agents, project) if a.get("status") == "running"]
        caps = agent_caps(policy, project)["local"]
        return agents, [{"name": "local", "state": "up", "running": _roles(running), "caps": caps}]
    agents, st = hosts.poll()
    return agents, hosts.view(agents, st)


def hosts_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="harness.config hosts")
    ap.add_argument("--policy", type=Path, required=True)
    ap.add_argument("--project", required=True)
    ap.add_argument("--graph", type=Path)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    sub.add_parser("state")
    p = sub.add_parser("ls")
    p.add_argument("args", nargs="*")
    p = sub.add_parser("pick")
    p.add_argument("--role", required=True)
    p.add_argument("--task", default="")
    p.add_argument("--launched", default="")
    p = sub.add_parser("lease-write")
    p.add_argument("task")
    p.add_argument("--agent", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--tip", required=True)
    sub.add_parser("stale")
    sub.add_parser("ws")
    sub.add_parser("known")
    p = sub.add_parser("exec")
    p.add_argument("host")
    p.add_argument("args", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    try:
        hs = Hosts(a.policy, a.project, a.graph)
        if a.cmd == "check":
            for h in hs.hosts:
                host_secret(h, a.project)
            print(f"hosts: {len(hs.hosts)} ok")
        elif a.cmd == "state":
            _, st = hs.poll()
            for h in hs.hosts:
                rec = st.get(h["name"], {})
                print(f"{h['name']}\t{rec.get('state')}\t{rec.get('why', '')}")
        elif a.cmd == "ls":
            print(json.dumps(hs.poll(a.args)[0]))
        elif a.cmd == "pick":
            host, why = hs.pick(a.role, a.task, a.launched.split())
            print(host or why)
            return 0 if host else 3
        elif a.cmd == "lease-write":
            try:
                hs.write_lease(a.task, a.agent, a.host, a.tip)
            except OSError as err:
                print(f"ERROR hosts: lease for {a.task} not written: {err}", file=sys.stderr)
                return 1
        elif a.cmd == "known":  # last full listing per host, down hosts too: host id status cwd name
            for n, rec in hs._load().items():
                for ag in rec.get("agents", []):
                    print("\t".join([n, *(str(ag.get(k) or "") for k in ("id", "status", "cwd", "name"))]))
        elif a.cmd == "ws":
            print(json.dumps(hs.workspaces()))
        elif a.cmd == "stale":
            for row in hs.stale_agents():
                print("\t".join(row))
        elif a.cmd == "exec":
            h = next((h for h in hs.hosts if h["name"] == a.host), None)
            if h is None:
                raise HarnessConfigError(f"unknown host '{a.host}'", hint="see [[agents.host]]")
            args = a.args[1:] if a.args[:1] == ["--"] else a.args
            argv = _argv(h, args)
            os.execvpe(argv[0], argv, _host_env(h, a.project, creds=True))
    except HarnessConfigError as err:
        print(f"ERROR hosts: {err.message}", file=sys.stderr)
        if err.hint:
            print(f"  hint: {err.hint}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["hosts"]:
        sys.exit(hosts_main(sys.argv[2:]))
    sys.exit(f"usage: python3 -m harness.config hosts ...  (got {sys.argv[1:]})")
