"""Whitelisted dashboard actions: thin shell-outs to the existing harness commands + audit log.

No business logic lives here: lanes/CI/review come from `dash._prs` (policy.classify, ci_status,
_review); merging, reviewing and fixing are the existing scripts and `gh` commands.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from harness import config, graph, policy

Runner = Callable[[list[str]], str]
DO_NOT_MERGE = "do-not-merge"  # PR label
PR_ACTIONS = {"start_review", "relay_fix", "fast_lane", "merge"}
# Task actions. set_status moves a task between states on origin/main (graph.py status);
# start_task force-starts a builder (dispatch.sh --task); stop_task stops the task's live agents
# and puts it back to todo (its branch/PR are kept).
TASK_ACTIONS = {"set_status", "start_task", "stop_task"}
TASK_STATES = {"todo", "blocked", "needs-human", "in_review"}  # never `done` (merge does that) or `claimed`
# set_director_tiers: write the runtime switch (extra tiers on top of the git floor; never removes any).
# set_agent_caps: runtime builder/reviewer caps per host, 0..git ceiling; never stops running agents.
# set_agent_model: runtime provider/model + thinking per role; applies to agents started after it.
# set_director_relax: time-boxed (≤ policy.MAX_RELAX_HOURS) switch that lowers scoped director rules to agent;
# {"hours": 0} restores the floor now. policy.NEVER_RELAX rules are refused.
# clear_relaxed: remove the label merged-relaxed from the PRs the page listed (one merged since then keeps it).
ACTIONS = PR_ACTIONS | TASK_ACTIONS | {
    "run_loop", "freeze", "unfreeze", "set_director_tiers", "set_agent_caps", "set_agent_model",
    "set_director_relax", "clear_relaxed",
}  # fmt: skip


class Refused(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code, self.reason = code, reason


def run(argv: list[str]) -> str:
    """argv list only (never shell=True); cwd = repo root."""
    return subprocess.run(argv, cwd=graph.ROOT, capture_output=True, text=True, check=True, timeout=300).stdout


def log_path(project: str) -> Path:
    return Path.home() / f".{project}" / "logs" / "dash_actions.log"


def audit(action: str, args: dict, result: str, path: Path) -> str | None:
    """Append one JSON line; returns an error string instead of raising (never masks the action)."""
    line = {"ts": datetime.now(UTC).isoformat(), "action": action, "args": args, "result": result}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(line) + "\n")
    except OSError as err:
        return f"{type(err).__name__}: {err}"
    return None


def parse_args(name: str, body: Any) -> dict:
    """Validate the untrusted POST body. PR actions need {"pr": <int > 0>}."""
    if not isinstance(body, dict):
        raise Refused(400, "body must be a JSON object")
    if name in TASK_ACTIONS:
        return _task_args(name, body)
    if name == "set_director_tiers":
        tiers = body.get("tiers")
        if not isinstance(tiers, list) or not all(t in {"T0", "T1", "T2", "T3"} for t in tiers):
            raise Refused(400, "tiers must be a list drawn from T0..T3")
        return {"tiers": sorted(set(tiers))}
    if name == "set_agent_caps":
        return _caps_args(body)
    if name == "set_agent_model":
        return _model_args(body)
    if name == "set_director_relax":
        return _relax_args(body)
    if name == "clear_relaxed":
        prs = body.get("prs")
        if not isinstance(prs, list) or not prs or not all(type(n) is int and n > 0 for n in prs):
            raise Refused(400, "prs must be a non-empty list of positive integers")
        return {"prs": prs}
    if name not in PR_ACTIONS:
        return {}
    pr = body.get("pr")
    if type(pr) is not int or pr <= 0:
        raise Refused(400, "pr must be a positive integer")
    return {"pr": pr}


def _project() -> str:
    return config.load_runtime_config(graph.ROOT).project.name


def _caps_args(body: dict) -> dict:
    ceil = config.cap_ceilings(policy.POLICY)
    host, caps = body.get("host"), body.get("caps")
    if not isinstance(host, str) or host not in ceil:
        raise Refused(400, f"host must be one of {sorted(ceil)}")
    if not isinstance(caps, dict) or not caps:
        raise Refused(400, 'caps must be a non-empty object like {"builder": 2}')
    for role, v in caps.items():
        if role not in config.CAP_ROLES:
            raise Refused(400, f"unknown role {role!r}; use {list(config.CAP_ROLES)}")
        if type(v) is not int or not 0 <= v <= ceil[host][role]:
            raise Refused(400, f"{role} must be an integer 0..{ceil[host][role]} (ceiling from git)")
    return {"host": host, "caps": dict(caps)}


def _model_args(body: dict) -> dict:
    """provider "" resets the role to git. Format-checked only: the model list is advisory (UI dropdown)."""
    role, prov, think = body.get("role"), body.get("provider"), body.get("thinking", "")
    if role not in config.MODEL_ROLES:
        raise Refused(400, f"role must be one of {list(config.MODEL_ROLES)}")
    if not isinstance(prov, str) or (prov and not config.PROVIDER_RE.fullmatch(prov)):
        raise Refused(400, 'provider must look like "omp/router/model-d" (or "" to reset to git)')
    if not isinstance(think, str) or not config.THINKING_RE.fullmatch(think):
        raise Refused(400, "thinking must be a short lowercase id like high (or empty)")
    return {"role": role, "provider": prov, "thinking": think}


def _set_agent_model(role: str, provider: str, thinking: str) -> tuple[int, dict]:
    before = config.agent_models(policy.POLICY, _project())[role]
    config.update_agent_model(_project(), role, provider, thinking)
    return 200, {
        "role": role,
        "before": before,
        "after": config.agent_models(policy.POLICY, _project())[role],
    }


def _set_agent_caps(host: str, caps: dict[str, int]) -> tuple[int, dict]:
    before, after = config.update_agent_caps(policy.POLICY, _project(), host, caps)
    return 200, {"host": host, "before": before, "after": after}


def _task_args(name: str, body: dict) -> dict:
    tid = body.get("task")
    if not isinstance(tid, str) or not re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9A-Za-z]+", tid):
        raise Refused(400, "task must be a task id like M1-13")
    if tid not in graph.tasks_by_id(graph.load()):
        raise Refused(400, f"unknown task {tid}")
    out: dict = {"task": tid}
    if name == "set_status":
        st = body.get("status")
        if st not in TASK_STATES:
            raise Refused(400, f"status must be one of {sorted(TASK_STATES)}")
        out["status"] = st
        reason = body.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 200:
            raise Refused(400, "reason must be a string ≤ 200 chars")
        if reason:
            out["reason"] = reason
    return out


def _stop_task(tid: str, runner: Runner) -> tuple[int, dict]:
    """Stop every non-closed agent labelled task=<tid>, then set the task back to todo."""
    agents = json.loads(runner([*config.local_runner(), "ls", "-g", "--label", f"task={tid}", "--json"]) or "[]")
    agents = config.own_agents(agents, graph._cfg.project.name)  # another project can have a task with this id
    live = [a["id"] for a in agents if a.get("status") not in ("closed", "error")]
    for aid in live:
        runner([*config.local_runner(), "archive", "--force", aid])
    runner(["python3", "scripts/graph.py", "status", tid, "todo", "--reason", "stopped from dashboard"])
    return 200, {"stopped": len(live), "status": "todo"}


def _set_director_tiers(tiers: list[str], path: Path | None = None) -> tuple[int, dict]:
    """Write the switch; report the floor (git) and the effective set. Floor tiers can't be removed."""
    p = path or policy.director_tiers_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    floor = policy.load_policy(switch=Path("/nonexistent")).get("guards", {}).get("task_tier_director", [])
    extra = sorted(set(tiers) - set(floor))
    if extra:
        p.write_text(" ".join(extra) + "\n")
    else:
        p.unlink(missing_ok=True)
    return 200, {"floor": floor, "extra": extra, "effective": sorted(set(floor) | set(extra))}


def _relax_args(body: dict) -> dict:
    hours, scope = body.get("hours"), body.get("scope", [])
    if type(hours) is not int or not 0 <= hours <= policy.MAX_RELAX_HOURS:
        raise Refused(400, f"hours must be an integer 0..{policy.MAX_RELAX_HOURS} (0 = restore now)")
    if not isinstance(scope, list) or not all(isinstance(s, str) for s in scope):
        raise Refused(400, "scope must be a list of rule names")
    if hours and not scope:
        raise Refused(400, "scope is empty: tick at least one rule")
    floor = policy.load_policy(switch=Path("/nonexistent"), relax=Path("/nonexistent"))
    ok = {s["name"] for s in policy.relax_scopes(floor) if not s["locked"]}
    if bad := sorted(set(scope) - ok):
        raise Refused(400, f"cannot relax {bad}; relaxable: {sorted(ok)} ({', '.join(policy.NEVER_RELAX)} never)")
    return {"hours": hours, "scope": sorted(set(scope)) if hours else []}


def _set_director_relax(hours: int, scope: list[str], now: datetime, path: Path | None = None) -> tuple[int, dict]:
    """Write (or with hours=0 remove) ~/.<project>/state/director-relax.json. The loop logs it next run."""
    p = path or policy.director_relax_file()
    if not hours:
        p.unlink(missing_ok=True)
        return 200, {"relax": None}
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    d = {"until": (now + timedelta(hours=hours)).strftime(stamp), "scope": scope}
    d |= {"set_at": now.strftime(stamp), "set_by": "dashboard"}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d) + "\n")
    tmp.replace(p)  # atomic: the loop never reads half a file
    return 200, {"relax": d}


def merge_block(pr: dict) -> str | None:
    """Why the Director may not merge this PR row (from dash._prs), or None. Same text for 409 and UI."""
    if pr.get("draft"):
        return "draft PR"
    if DO_NOT_MERGE in pr.get("labels", []):
        return DO_NOT_MERGE
    if pr.get("lane") not in ("agent", "director"):
        return f"lane {pr.get('lane')}: merges itself, not via dashboard"
    if pr.get("ci") != "green":
        return f"CI {pr.get('ci')}"
    if not str(pr.get("review", "")).startswith("APPROVE"):
        return f"review {pr.get('review')}: needs APPROVE after last commit"
    if pr.get("mergeable") != "MERGEABLE":
        return f"mergeable={pr.get('mergeable')}"
    return None


def _err(e: BaseException) -> str:
    out = getattr(e, "stderr", None) or getattr(e, "stdout", None) or str(e)
    return f"{type(e).__name__}: {str(out).strip()}"[:300]


def _merge(n: int, runner: Runner) -> tuple[int, dict]:
    from harness import dash  # lazy: dash imports this module

    raw = json.loads(runner(["gh", "pr", "view", str(n), "--json", dash.PR_FIELDS + ",headRefOid"]))
    approved = Path.home() / f".{_project()}" / "state" / "approved"
    row = dash._prs([raw], policy.load_policy(), graph.GRAPH, approved)[0]
    if why := merge_block(row):
        raise Refused(409, why)
    # --match-head-commit: a push after the gate makes gh refuse, so unreviewed code can't land.
    runner(["gh", "pr", "merge", str(n), "--squash", "--delete-branch", "--match-head-commit", raw["headRefOid"]])
    if not row["task"]:
        return 200, {"merged": True, "graph_done": "skipped: branch has no task id"}
    try:
        runner(["python3", "scripts/graph.py", "done", row["task"], "--pr", str(n)])
    except (subprocess.SubprocessError, OSError) as e:
        return 502, {"merged": True, "graph_done": f"failed: {_err(e)}"}
    return 200, {"merged": True, "graph_done": "ok", "task": row["task"]}


def flip_freeze(text: str, value: bool) -> str:
    """Set `freeze = <value>` inside [global] only; Refused(409) if absent or already there."""
    out, section, done = [], "", False
    want = "true" if value else "false"
    for line in text.splitlines(keepends=True):
        if m := re.match(r"\s*\[+([^\]]+)\]", line):
            section = m.group(1).strip()
        elif section == "global" and (fm := re.match(r"(\s*freeze\s*=\s*)(true|false)\b(.*)", line, re.S)):
            if fm.group(2) == want:
                raise Refused(409, f"already {'frozen' if value else 'unfrozen'}")
            line, done = fm.group(1) + want + fm.group(3), True
        out.append(line)
    if not done:
        raise Refused(409, "freeze line not found in [global]")
    return "".join(out)


def _freeze(value: bool, runner: Runner, now: Callable[[], datetime]) -> tuple[int, dict]:
    """Open a policy/freeze-<ts> PR off fresh origin/main in a temp worktree; never touch main."""
    branch = f"policy/freeze-{now().strftime('%Y%m%d%H%M%S')}"
    rel = policy.POLICY.relative_to(policy.HARNESS_ROOT)
    tmp = tempfile.mkdtemp(prefix="dash-freeze-")
    res: dict = {}
    try:
        runner(["git", "fetch", "origin", "main"])
        runner(["git", "worktree", "add", "-b", branch, tmp, "origin/main"])
        f = Path(tmp) / rel
        f.write_text(flip_freeze(f.read_text(), value))
        word = "freeze" if value else "unfreeze"
        runner(["git", "-C", tmp, "commit", "-qam", f"chore(policy): {word} merges (dashboard)"])
        runner(["git", "-C", tmp, "push", "-q", "-u", "origin", branch])
        url = runner(
            ["gh", "pr", "create", "--head", branch, "--base", "main", "--label", "director-approved"]
            + ["--title", f"chore(policy): {word} merges", "--body", f"dashboard: {word} by Director"]
        ).strip()
        res = {"url": url, "branch": branch}
        return 200, res
    finally:
        for cmd in (["git", "worktree", "remove", tmp], ["git", "branch", "-D", branch]):
            try:
                runner(cmd)
            except (subprocess.SubprocessError, OSError) as e:
                res.setdefault("cleanup_error", []).append(_err(e))


def _execute(name: str, args: dict, runner: Runner, now: Callable[[], datetime]) -> tuple[int, dict]:
    n = args.get("pr")
    if name == "run_loop":
        return 200, {"output": runner(["bash", "scripts/agents/merge_loop.sh"])[-2000:]}
    if name == "start_review":
        return 200, {"output": runner(["bash", "scripts/agents/review.sh", str(n)])[-2000:]}
    if name == "relay_fix":
        return 200, {"output": runner(["bash", "scripts/agents/fix_feedback.sh", str(n)])[-2000:]}
    if name == "fast_lane":
        runner(["gh", "pr", "edit", str(n), "--add-label", "fast-lane"])
        return 200, {"labelled": "fast-lane"}
    if name == "merge":
        return _merge(args["pr"], runner)
    if name == "set_director_tiers":
        return _set_director_tiers(args["tiers"])
    if name == "set_agent_caps":
        return _set_agent_caps(args["host"], args["caps"])
    if name == "set_agent_model":
        return _set_agent_model(args["role"], args["provider"], args["thinking"])
    if name == "set_director_relax":
        return _set_director_relax(args["hours"], args["scope"], now())
    if name == "clear_relaxed":
        for pr in args["prs"]:
            runner(["gh", "pr", "edit", str(pr), "--remove-label", "merged-relaxed"])
        return 200, {"output": f"cleared {len(args['prs'])} PR(s)"}
    if name == "set_status":
        cmd = ["python3", "scripts/graph.py", "status", args["task"], args["status"]]
        return 200, {"output": runner(cmd + (["--reason", args["reason"]] if "reason" in args else [])).strip()}
    if name == "start_task":
        return 200, {"output": runner(["bash", "scripts/agents/dispatch.sh", "--task", args["task"]])[-2000:]}
    if name == "stop_task":
        return _stop_task(args["task"], runner)
    return _freeze(name == "freeze", runner, now)


def run_action(
    name: str,
    args: dict,
    runner: Runner = run,
    path: Path | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[int, dict]:
    """Run a validated action; returns (http status, result). Always audits; comments on the PR if it ran."""
    try:
        code, res = _execute(name, args, runner, now)
        summary = f"{'ok' if code < 400 else 'partial'}: {json.dumps(res)[:300]}"
    except Refused as r:
        code, res, summary = r.code, {"error": r.reason}, f"refused: {r.reason}"
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        code, res, summary = 502, {"error": _err(e)}, f"failed: {_err(e)}"
    if "pr" in args and code != 409:
        try:
            runner(["gh", "pr", "comment", str(args["pr"]), "--body", f"dashboard: {name} by Director"])
        except (subprocess.SubprocessError, OSError) as e:
            res["comment_error"] = _err(e)
            summary += f" (comment failed: {_err(e)})"
    if path is not None and (aerr := audit(name, args, summary, path)):
        res["audit_error"] = aerr
    return code, res
