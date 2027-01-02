"""`harness dash`: live dashboard + whitelisted actions (stdlib only; see actions.py, server.py).

A background thread collects state every dashboard.poll_seconds while a page is open (an /api/events
connection, SSE), else every IDLE_POLL_S, and caches it; HTTP handlers only read the cache, so /api/state
never blocks on gh/paseo. A page that opens gets the cached state, then a `changed` event seconds later.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from harness import ci_status, graph, perf_nightly, policy
from harness.config import HarnessConfig, HarnessConfigError, list_agents, load_runtime_config, local_runner
from harness.config import agent_models as config_agent_models
from harness.dash import actions, looplog

INDEX = Path(__file__).with_name("index.html")
# Task fields /api/state sends (list, DAG); the side panel fetches the rest from /api/task/<id>.
TASK_LIST_FIELDS = ("id", "milestone", "title", "tier", "deps", "status", "pr", "claimed_by")
IDLE_POLL_S = 300  # no page open: a poll starts 2 paseo and 3 gh processes (~0.5 s CPU), 4,300 times a day at 20 s
NEEDS_DIRECTOR = "needs-director"  # PR label automerge.sh keeps on PRs waiting for the Director
DO_NOT_MERGE = actions.DO_NOT_MERGE
PR_FIELDS = (
    "number,title,url,headRefName,headRefOid,baseRefName,labels,mergeable,isDraft,files,commits,comments,"
    "statusCheckRollup,author,isCrossRepository"
)
ROLES = {"build": "builder", "review": "reviewer", "fix": "fixer", "plan": "planner", "init": "init"}

# The list leaves `commits` out: gh asks for every commit of every PR with its authors, which cost 30 of GitHub's 5,000
# GraphQL points an hour per poll. Only the date of the last one is needed: 1 point.
LIST_FIELDS = PR_FIELDS.replace("commits,", "")
LAST_COMMITS = (
    "query($owner:String!,$repo:String!){repository(owner:$owner,name:$repo){"
    "pullRequests(states:OPEN,first:100,orderBy:{field:CREATED_AT,direction:DESC}){"
    "nodes{number commits(last:1){nodes{commit{committedDate}}}}}}}"
)
Runner = Callable[[list[str]], str]


def loop_log(project: str) -> Path:
    """Written by the merge_loop.sh cron line."""
    return Path.home() / f".{project}" / "logs" / "merge_loop.log"


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, cwd=graph.ROOT, capture_output=True, text=True, check=True, timeout=60).stdout


def https_url(remote: str) -> str:
    """git@/ssh:///https:// GitHub remote -> https://github.com/owner/repo; "" if not GitHub."""
    m = re.search(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", remote.strip())
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else ""


_REPO_URL: list[str] = []  # ponytail: once per process; a renamed repo needs a dash restart.


def repo_url(runner: Runner, remote: bool) -> str:
    if not _REPO_URL:
        url = ""
        if remote:
            try:
                url = runner(["gh", "repo", "view", "--json", "url", "-q", ".url"]).strip()
            except Exception:  # noqa: BLE001 - fall back to the git remote
                url = ""
        url = url or https_url(runner(["git", "remote", "get-url", "origin"]))
        if not url or not remote:
            return url
        _REPO_URL.append(url)
    return _REPO_URL[0]


MODEL_PROVIDERS = ("opencode", "omp")  # agent CLIs offered in the dashboard model picker
_CATALOG: dict[str, Any] = {}  # ponytail: 10-min in-process cache; a new models.yml shows within 10 min.


def model_catalog(runner: Runner, now: float | None = None) -> dict[str, list[dict]]:
    """{"omp": [{"id": "omp/router/model-d", "thinking": [...]}, ...]} from the local daemon; a failing
    provider is just absent (the picker still shows the current value)."""
    t = time.time() if now is None else now
    if _CATALOG and t - _CATALOG["at"] < 600:
        return _CATALOG["data"]
    out: dict[str, list[dict]] = {}
    for p in MODEL_PROVIDERS if local_runner() == ["paseo"] else ():  # the built-in runner has no model list
        try:
            ms = json.loads(runner(["paseo", "provider", "models", p, "--json"]))
        except (subprocess.SubprocessError, OSError, ValueError):
            continue
        out[p] = [{"id": f"{p}/{m['id']}", "thinking": m.get("thinkingOptionIds") or []} for m in ms]
    _CATALOG.update(at=t, data=out)
    return out


def in_hours(hours: str, tz: str, now: datetime | None = None) -> bool:
    if not hours:
        return True
    now = now or datetime.now(ZoneInfo(tz))
    start, end = (h.strip() for h in hours.split("-"))
    return start <= now.astimezone(ZoneInfo(tz)).strftime("%H:%M") < end


def _review(pr: dict, approved: Path | None = None) -> tuple[str, int]:
    """(latest APPROVE/CHANGES verdict that holds for the head or 'none', number of CHANGES rounds). It holds when it is
    newer than the last commit, or when automerge.sh recorded that verdict for this head in `approved`/<PR> (a rebase
    or merge of main that left the PR's own changes alone)."""
    last_commit = (pr.get("commits") or [{}])[-1].get("committedDate", "")
    # Like own_comments in _common.sh: anyone can comment on a public repo. A PR from this repo is by someone who can push.
    author = (pr.get("author") or {}).get("login")
    own = [
        c
        for c in pr.get("comments", [])
        if author and not pr.get("isCrossRepository") and (c.get("author") or {}).get("login") == author
    ]
    bodies = [c.get("body", "") for c in own]
    last = next((c for c in reversed(own) if re.match(r"^(APPROVE|CHANGES:)", c.get("body", ""))), None)
    rounds = sum(b.startswith("CHANGES:") for b in bodies)
    if not last:
        return "none", rounds
    at = last.get("createdAt", "")
    holds = at > last_commit
    if not holds and approved and (f := approved / str(pr["number"])).exists():
        holds = f.read_text().split() == [pr.get("headRefOid"), at]
    return (last["body"].split("\n")[0][:40] if holds else "none"), rounds


def open_prs(runner: Runner) -> list[dict]:
    """The open PRs as `gh pr list` gives them, `commits` holding only the last one."""
    prs = json.loads(runner(["gh", "pr", "list", "--state", "open", "--json", LIST_FIELDS]))
    if prs:
        got = runner(
            ["gh", "api", "graphql", "-F", "owner={owner}", "-F", "repo={repo}", "-f", f"query={LAST_COMMITS}"]
        )
        nodes = json.loads(got)["data"]["repository"]["pullRequests"]["nodes"]
        last = {n["number"]: [c["commit"] for c in n["commits"]["nodes"]] for n in nodes}
        # a PR opened between the two calls is complete on the next poll
        prs = [p | {"commits": last[p["number"]]} for p in prs if p["number"] in last]
    return prs


def _prs(raw: list[dict], pol: dict, graph_path: Path, approved: Path) -> list[dict]:
    out = []
    for p in raw:
        files = [policy.FileStat(f["path"], f["additions"], f["deletions"]) for f in p.get("files", [])]
        labels = [lb["name"] for lb in p.get("labels", [])]
        verdict, rounds = _review(p, approved)
        plan = policy.plan_graphs(labels, pol, f"origin/{p.get('baseRefName', 'main')}", p.get("headRefOid", ""))
        res = policy.classify(files, labels, p.get("headRefName", ""), pol, graph_path=graph_path, plan=plan)
        m = re.match(graph.TASK_ID_REGEX, p.get("headRefName", ""))
        out.append(
            {
                "number": p["number"],
                "title": p["title"],
                "url": p.get("url", ""),
                "task": m.group(1) if m else None,
                "head": p.get("headRefOid", ""),
                "lane": policy.effective_lane(res),
                "ci": ci_status.verdict(p.get("statusCheckRollup") or []),
                # asks.py: a director-lane PR whose only red is pr-guards (no director-approved label yet)
                "ci_sans_guards": ci_status.verdict(
                    [c for c in p.get("statusCheckRollup") or [] if c.get("name") != "pr-guards"]
                ),
                "review": verdict,
                "round": rounds,
                "mergeable": p.get("mergeable"),
                "draft": p.get("isDraft", False),
                "labels": labels,
                "files": [f.path for f in files],
                "relaxed": res.relaxed,
            }
        )
        out[-1]["merge_block"] = actions.merge_block(out[-1])
    return out


def merge_ask(p: dict) -> tuple[str, str] | None:
    """(what the Director has to do, why) for a PR labelled needs-director; None while it cannot merge anyway."""
    if not p["review"].startswith("APPROVE") or p["mergeable"] == "CONFLICTING":
        return None
    guards = p["ci_sans_guards"] == "green" and "director-approved" not in p["labels"]
    if p["ci"] != "green" and not guards:
        return None
    if DO_NOT_MERGE in p["labels"]:
        return "Release or close", f"{DO_NOT_MERGE} is set: remove the label when it may merge"
    if p["ci"] == "green":
        return "Merge", "reviewer APPROVE, CI green"
    return "Add director-approved to", "reviewer APPROVE, CI green except pr-guards: needs your label"


def task_ask(notes: str) -> tuple[str, str]:
    """(what the Director has to do, why) from the newest note. `Director: <steps>` in it = steps to run, put first."""
    note = graph.newest_note(notes)
    before, mark, steps = note.partition("Director: ")
    if not mark:
        return "Answer", note
    return "Do", f"{steps.strip()} ({before.strip()})" if before.strip() else steps.strip()


def _ready(g: dict) -> list[dict]:
    try:
        return graph.ready(g)
    except KeyError:  # graph failed to load / dangling dep: the graph source error says why
        return []


def throughput(g: dict, prs: list[dict], tiers: list[str] | None) -> dict[str, int | str]:
    """What limits throughput now: would more agents help? Same overlap rule as dispatch.sh."""
    ready = [t for t in _ready(g) if not tiers or t["tier"] in tiers]
    _, held = graph.pick(g, ready, 0, {p["number"]: p["files"] for p in prs})
    approved = [p for p in prs if p["ci"] == "green" and p["review"].startswith("APPROVE")]
    return {
        "ready": len(ready) - len(held),
        "held": graph.held_line(held),
        "ci_pending": sum(p["ci"] == "pending" for p in prs),
        "on_review": sum(
            p["ci"] == "green" and p["lane"] != "auto" and not p["review"].startswith("APPROVE") for p in prs
        ),
        "on_director": sum(p["lane"] == "director" for p in approved),
    }


def _agents(raw: list[dict], project: str) -> list[dict]:
    out = []
    for a in raw:
        name = a.get("name") or ""
        if project and not name.startswith(f"{project}:"):
            continue
        labels = a.get("labels") or {}
        task = labels.get("task") or next(iter(re.findall(r"\b[A-Z][A-Z0-9]*-[0-9A-Za-z]+\b", name)), None)
        role = labels.get("role") or next((r for k, r in ROLES.items() if re.search(rf"\b{k}", name)), "")
        out.append(
            {"id": a.get("shortId") or a.get("id"), "name": name, "status": a.get("status"), "role": role}
            | {
                "task": task,
                "provider": a.get("provider"),
                "created": a.get("created"),
                "host": a.get("host"),
            }
        )
    return out


MAIN_RED = "main is red"  # automerge.sh's blocked_reason


def stall_needs(d: Path, minutes: int, now: float, log: Callable[[], list[str]], repo: str) -> list[dict]:
    """What no other rule reports: main not green, or green approved PRs unmerged, for `minutes`. One entry per cause.

    d/main-red = "<epoch> <red|infra>" (main_ci_state); d/waiting-prs.json = {PR: {since, cause, note}} (automerge.sh).
    """
    mark, wp = d / "main-red", d / "waiting-prs.json"
    waiting = json.loads(wp.read_text()) if wp.exists() else {}
    out: list[dict] = []
    red = mark.read_text().split() if mark.exists() else []
    if red and now - int(red[0]) >= minutes * 60:
        said = [m[1] for ln in log() if (m := re.search(r"\] ((?:red-main|main fixer): .*)", ln))]
        held = ", ".join(f"#{n}" for n, w in waiting.items() if w["cause"] == MAIN_RED)
        why = f"main CI is {red[1]} for {int(now - int(red[0])) // 60} min" + (f", holding {held}" if held else "")
        why += f". Loop log: {said[-1]}" if said else ""
        out.append(
            {
                "kind": "stall",
                "do": "Look at",
                "cause": MAIN_RED,
                "ref": "main-red",
                "url": f"{repo}/actions",
                "why": why,
            }
        )
        waiting = {n: w for n, w in waiting.items() if w["cause"] != MAIN_RED}
    groups: dict[str, list[str]] = {}
    for n, w in waiting.items():
        if now - w["since"] >= minutes * 60:
            groups.setdefault(w["cause"] or f"#{n}: {w['note']}", []).append(n)
    for cause, prs in groups.items():
        w = waiting[prs[0]]
        out.append(
            {
                "kind": "stall",
                "do": "Look at",
                "cause": cause,
                "ref": f"#{prs[0]}",
                "url": f"{repo}/pull/{prs[0]}",
                "why": f"{', '.join(f'#{n}' for n in prs)} green and approved, not merged for "
                f"{int(now - w['since']) // 60} min. Loop log: {w['note']}",
            }
        )
    return out


def collect(
    runner: Runner = run,
    log_path: Path | None = None,
    graph_path: Path | None = None,
    remote: bool = True,
    perf_path: Path | None = None,
    untested_path: Path | None = None,
    launch_path: Path | None = None,
    requests_path: Path | None = None,
    stall_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble dashboard state. Each source failing lands in state['errors'][source]."""
    errors: dict[str, str] = {}

    def source(name: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as err:  # noqa: BLE001 - any source failure must not break the page
            stderr = getattr(err, "stderr", "") or ""
            if isinstance(stderr, bytes):  # TimeoutExpired.stderr is bytes even with text=True
                stderr = stderr.decode(errors="replace")
            detail = str(stderr).strip().splitlines()
            why = f" — {detail[-1]}" if detail else ""  # e.g. gh's "HTTP 502" instead of only "exit 1"
            errors[name] = f"{type(err).__name__}: {err}{why}"[:400]
            return default

    cfg = source("config", lambda: load_runtime_config(graph.ROOT), HarnessConfig())
    state: dict[str, Any] = {
        "project": cfg.project.name,
        "collected_at": datetime.now().astimezone().isoformat(),
    }
    log_path = log_path or loop_log(cfg.project.name)
    sd = stall_dir or Path.home() / f".{cfg.project.name}" / "state"
    perf_path = perf_path or perf_nightly.state_file(cfg.project.name)
    state["repo_url"] = source("repo_url", lambda: repo_url(runner, remote), "")

    g = source("graph", lambda: graph.load_all(graph_path), {"milestones": [], "tasks": []})
    # notes: for needs_you and parked only
    tasks = [{k: t.get(k) for k in (*TASK_LIST_FIELDS, "notes")} for t in g.get("tasks", [])]
    state["tasks"] = [{k: t[k] for k in TASK_LIST_FIELDS} for t in tasks]
    state["milestones"] = [
        {"id": m, "total": len(ts), "done": sum(t["status"] == "done" for t in ts)}
        | {s: sum(t["status"] == s for t in ts) for s in graph.STATES - {"done"}}
        for m in g.get("milestones", [])
        for ts in [[t for t in tasks if t["milestone"] == m]]
    ]

    pol = source("policy", policy.load_policy, {})
    gl = pol.get("global", {})
    state["policy"] = {
        "freeze": gl.get("freeze", False),
        "paused": sorted(
            p.name
            for p in (Path.home() / f".{cfg.project.name}" / "state").glob("pause-*")
            if p.name != "pause-on-red"  # a mode, not a pause: shown as red_main_mode
        ),
        "red_main_mode": "stop all (pause-on-red)"
        if (Path.home() / f".{cfg.project.name}" / "state" / "pause-on-red").exists()
        else "keep building",
        "automerge_enabled": gl.get("automerge_enabled", True),
        "automerge_hours": gl.get("automerge_hours", ""),
        "timezone": gl.get("timezone", "UTC"),
        "in_hours": source(
            "in_hours", lambda: in_hours(gl.get("automerge_hours", ""), gl.get("timezone", "UTC")), None
        ),
        "budgets": pol.get("agents", {}),
        "director_tiers": pol.get("guards", {}).get("task_tier_director", []),
        "director_tiers_switch": pol.get("guards", {}).get("director_tiers_switch", []),
        "director_relax": pol.get("director_relax"),  # in force only; expired/absent = None
        "relax_scopes": policy.relax_scopes(pol),
        "max_relax_hours": policy.MAX_RELAX_HOURS,
        "max_rounds": pol.get("review", {}).get("max_rounds", 3),
    }
    state["perf_nightly"] = perf_nightly.load(perf_path) or None  # written by merge_loop.sh
    state["loop_log"] = source("loop_log", lambda: looplog.tail(log_path, 16384)[0][-30:], [])
    state["waste"] = source("waste", lambda: looplog.waste_from_log(log_path), [])

    prs: list[dict] = []
    if remote:
        prs = source(
            "prs",
            lambda: _prs(
                open_prs(runner),
                pol,
                graph_path or graph.GRAPH,
                sd / "approved",
            ),
            [],
        )
        # per-host listing; without [[agents.host]] it is the one local `paseo ls -g --json`
        raw, state["hosts"] = source("agents", lambda: list_agents(policy.POLICY, cfg.project.name, runner), ([], []))
        state["agents"] = _agents(raw, cfg.project.name)
        state["model_catalog"] = source("model_catalog", lambda: model_catalog(runner), {})
        runs = source(
            "main_ci",
            lambda: json.loads(
                runner(
                    [
                        "gh",
                        "run",
                        "list",
                        "--branch",
                        "main",
                        "--workflow",
                        cfg.check.workflow,
                        "--limit",
                        "1",
                        "--json",
                        "conclusion,status,url",
                    ]
                )
            ),
            [],
        )
        state["main_ci"] = runs[0] if runs else None
        # merged under the relax switch and not yet reviewed (the Director removes the label when done)
        state["relaxed_merged"] = source(
            "merged_relaxed",
            lambda: json.loads(
                runner(
                    ["gh", "pr", "list", "--state", "merged", "--label", "merged-relaxed"]
                    + ["--limit", "200", "--json", "number,title,url,mergedAt"]
                )  # fmt: skip
            ),
            [],
        )
    else:
        state["agents"], state["main_ci"], state["hosts"] = [], None, []
        state["model_catalog"] = {}
        state["relaxed_merged"] = []
    state["agent_models"] = source("agent_models", lambda: config_agent_models(policy.POLICY, cfg.project.name), {})
    state["prs"] = prs
    state["throughput"] = throughput(g, prs, pol.get("agents", {}).get("auto_dispatch_tiers"))

    max_rounds = state["policy"]["max_rounds"]
    # Same rule as GitHub: automerge.sh labels a PR needs-director while it waits on the Director.
    needs = [
        {"kind": "merge", "pr": p["number"], "do": ask[0], "why": ask[1]}
        for p in prs
        if NEEDS_DIRECTOR in p["labels"] and (ask := merge_ask(p))
    ]
    stuck = [t | {"notes": t.get("notes") or t["status"]} for t in tasks if t["status"] in ("blocked", "needs-human")]
    state["parked"] = [{"task": t["id"], "why": why} for t in stuck if (why := graph.parked(t["notes"])) is not None]
    parked = {t["task"] for t in state["parked"]}
    done = {t["id"] for t in tasks if t["status"] == "done"}
    needs += [
        {"kind": t["status"], "task": t["id"], "do": ask[0], "why": ask[1], "notes": t["notes"]}
        for t in stuck
        # a needs-human task waiting on open deps is a reminder for later, not an ask today
        if t["id"] not in parked and (t["status"] == "blocked" or set(t["deps"] or []) <= done)
        for ask in [task_ask(t["notes"])]
    ]
    needs += [
        {
            "kind": "rounds",
            "pr": p["number"],
            "do": "Say how to go on with",
            "why": f"{p['round']} CHANGES rounds (max {max_rounds})",
        }
        for p in prs
        if p["review"].startswith("CHANGES") and p["round"] >= max_rounds and p["task"] not in parked
    ]
    # ci_fix.sh / fix_feedback.sh label a PR needs-human when its CI fixes or review rounds ran out
    # (its task, when it has one, is needs-human too and listed above: one ask, not two)
    listed = {n["task"] for n in needs if "task" in n} | parked
    needs += [
        {
            "kind": "needs-human",
            "pr": p["number"],
            "do": "Say how to go on with",
            "why": "labelled needs-human: CI fixes or review rounds ran out, or a relay led nowhere",
        }
        for p in prs
        if "needs-human" in p["labels"]
        and p["task"] not in listed
        and not (p["review"].startswith("CHANGES") and p["round"] >= max_rounds)
    ]
    auto = pol.get("agents", {}).get("auto_dispatch_tiers", ["T2", "T3"])  # the default in _common.sh
    needs += [
        {
            "kind": "start",
            "task": t["id"],
            "do": "Start",
            "why": f"{t['tier']}: all its deps are done, and the loop never starts this tier by itself",
        }
        for t in _ready(g)
        if pol and t["tier"] not in auto and not graph.newest_note(t.get("notes") or "").startswith("parked:")
    ]
    pn = state["perf_nightly"] or {}
    if pn.get("status") == "red" and pn.get("streak", 0) >= 2:
        why = f"red {pn['streak']} nights: {', '.join(pn.get('failed') or []) or 'see run'}"
        needs.append(
            {"kind": "perf-nightly", "do": "Look at", "issue": pn.get("issue"), "url": pn.get("url"), "why": why}
        )
    # written by main_untested_check (merge loop): "<sha> <minutes>"
    up = untested_path or Path.home() / f".{cfg.project.name}" / "state" / "main-untested"
    untested = source("main_untested", lambda: up.read_text().split() if up.exists() else [], [])
    if len(untested) >= 2:
        state["main_untested"] = {"sha": untested[0], "minutes": int(untested[1])}
        why = f"main {untested[0][:7]} has no completed ci run after {untested[1]} min"
        url = f"{state['repo_url']}/commit/{untested[0]}"
        needs.append({"kind": "main-untested", "do": "Look at", "url": url, "why": why})
    # paseo_launch (_common.sh) counts failed launches per agent title; a success removes the title.
    lp = launch_path or Path.home() / f".{cfg.project.name}" / "state" / "launch-failures.json"

    def launch_needs() -> list[dict]:
        fails = json.loads(lp.read_text()) if lp.exists() else {}
        return [
            {
                "kind": "launch",
                "do": "Fix",
                "agent": t,
                "at": f["last"],
                "why": f"launch failing x{f['count']}: {t} - {f['reason']}",
            }
            for t, f in sorted(fails.items())
            if f["count"] >= 2
        ]

    needs += source("launch_failures", launch_needs, [])
    needs += source(
        "stalls",
        lambda: stall_needs(
            sd, cfg.loop.stall_minutes, time.time(), lambda: looplog.tail(log_path, 65536)[0], state["repo_url"]
        ),
        [],
    )
    # requests.sh: `<project>-request` issues the triage agent left untriaged, or labelled needs-director
    rp = requests_path or Path.home() / f".{cfg.project.name}" / "state" / "requests.json"
    req = source("requests", lambda: json.loads(rp.read_text()) if rp.exists() else {}, {})
    needs += [
        {"kind": "request", "do": "Answer", "issue": n, "why": "untriaged after a triage agent"}
        for n in req.get("stale", [])
    ]
    opts, questions = req.get("options", {}), req.get("questions", {})
    needs += [
        {
            "kind": "request",
            "do": "Answer",
            "issue": n,
            "why": f"needs a Director decision: {opts.get(str(n), '(no question found)')}"
            " — reply `/decide <n>: note` on the issue",
            "question": questions.get(str(n)),  # whole triage comment, one line (ask_director.sh)
        }
        for n in req.get("director", [])
    ]
    # ask_director.sh (harness/dash/asks.py): the Director inbox agent and its open (unanswered) batch
    ap = Path.home() / f".{cfg.project.name}" / "state" / "director-asks.json"
    asks = source("asks", lambda: json.loads(ap.read_text()) if ap.exists() else {}, {})
    ob = asks.get("open") or {}
    state["asks"] = {
        "on": cfg.agents.inbox,
        "agent": asks.get("inbox"),
        "host": cfg.agents.director_host,
        "open_since": ob.get("at"),
        "items": len(ob.get("keys", [])),
        "failing_since": asks.get("failing_since"),
    }
    needs += contract_needs(tasks, _contract_text)
    state["needs_you"] = needs
    state["errors"] = errors
    return state


def _contract_text(task_id: str) -> str:
    """Contract file for a task from its pushed branch (origin/t/<ID>-…); '' if none."""
    import subprocess

    refs = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)", f"refs/remotes/origin/t/{task_id}-*"],
        capture_output=True,
        text=True,
    ).stdout.split()
    if not refs:
        return ""
    out = subprocess.run(["git", "show", f"{refs[0]}:work/contracts/{task_id}.md"], capture_output=True, text=True)
    return out.stdout if out.returncode == 0 else ""


def contract_needs(tasks: list[dict], read: Callable[[str], str]) -> list[dict]:
    """T0 contracts the reviewer approved that still lack the Director's sign-off."""
    out = []
    for t in tasks:
        if t.get("status") != "claimed" or t.get("tier") != "T0":
            continue
        verdict, signed = graph.contract_state(read(t["id"]))
        if verdict == "APPROVED" and not signed:
            out.append(
                {
                    "kind": "contract",
                    "do": "Sign",
                    "task": t["id"],
                    "why": "T0 contract approved by reviewer: add 'DIRECTOR APPROVED' under ## Review",
                }
            )
    return out


def state_hash(state: dict) -> str:
    body = {k: v for k, v in state.items() if k != "collected_at"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Cache:
    def __init__(self, state: dict | None = None) -> None:
        self.cond = threading.Condition()
        self.state: dict = state or {}
        self.hash = state_hash(self.state)
        self.viewers = 0  # open /api/events connections
        self.opened = threading.Event()  # a page connected since the last collection

    def wait_poll(self, seconds: float, idle: float) -> None:
        """Until the next collection: `seconds` with a page open, else `idle` or until one opens."""
        self.opened.wait(seconds if self.viewers else max(seconds, idle))
        self.opened.clear()

    def update(self, state: dict) -> bool:
        """Store state; notify listeners only when it differs. Returns True if changed."""
        h = state_hash(state)
        with self.cond:
            self.state, changed = state, h != self.hash
            if changed:
                self.hash = h
                self.cond.notify_all()
        return changed


def sse_events(cache: Cache, heartbeat: float = 15) -> Iterator[str]:
    """Yield SSE frames: `changed` when the cache hash moves, a heartbeat after `heartbeat` s idle. Counts as
    a viewer until closed; the first one wakes the poller."""
    with cache.cond:
        last = cache.hash
        cache.viewers += 1
        if cache.viewers == 1:
            cache.opened.set()
    try:
        while True:
            with cache.cond:
                moved = cache.cond.wait_for(lambda last=last: cache.hash != last, timeout=heartbeat)
                last = cache.hash
            yield (f"event: changed\ndata: {last}\n\n" if moved else f"event: heartbeat\ndata: {int(time.time())}\n\n")
    finally:
        with cache.cond:
            cache.viewers -= 1


def poll_forever(
    cache: Cache, seconds: float, collector: Callable[[], dict] = collect, idle: float = IDLE_POLL_S
) -> None:
    while True:
        try:
            cache.update(collector())
        except Exception as err:  # noqa: BLE001 - keep serving the last good state
            cache.update(cache.state | {"errors": {"collector": f"{type(err).__name__}: {err}"}})
        cache.wait_poll(seconds, idle)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        cfg = load_runtime_config(graph.ROOT)
    except HarnessConfigError as err:
        print(f"ERROR harness-config: {err}")
        return 2
    d = cfg.dashboard
    p = argparse.ArgumentParser(prog="harness dash", description="Live read-only dashboard")
    p.add_argument("--bind", default=d.bind)
    p.add_argument("--port", type=int, default=d.port)
    p.add_argument("--poll", type=int, default=d.poll_seconds, help="seconds between collections (page open)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="install + start the systemd --user service")
    mode.add_argument("--uninstall", action="store_true", help="stop + remove the systemd --user service")
    p.add_argument("--dry-run", action="store_true", help="with --install/--uninstall: print, change nothing")
    p.add_argument("--tailscale", action="store_true", help="also run the printed `tailscale serve` command")
    a = p.parse_args(argv)
    if a.install or a.uninstall:
        from harness.dash import install as inst

        try:
            lines = (
                inst.install(cfg, graph.ROOT, dry_run=a.dry_run, tailscale=a.tailscale)
                if a.install
                else inst.uninstall(cfg, dry_run=a.dry_run, tailscale=a.tailscale)
            )
        except (subprocess.CalledProcessError, FileNotFoundError, OSError) as err:
            print(f"ERROR harness-dash: {err}")
            return 1
        print("\n".join(lines))
        return 0
    from harness.dash import server as srv

    if a.bind not in srv.LOOPBACK:
        print(f"ERROR harness-dash: --bind {a.bind!r} refused; actions need 127.0.0.1 or localhost")
        return 2
    cache = Cache(collect(remote=False))  # local sources now, so the first request has tasks
    threading.Thread(target=poll_forever, args=(cache, a.poll), daemon=True).start()
    server = ThreadingHTTPServer(
        (a.bind, a.port),
        srv.make_handler(
            cache,
            srv.Gate(a.port, tailnet_hosts=srv.tailnet_hosts(run)),
            log=actions.log_path(cfg.project.name),
        ),
    )
    server.daemon_threads = True
    print(f"harness dash: http://{a.bind}:{a.port}/ (poll {a.poll}s)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
