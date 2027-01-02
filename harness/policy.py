"""Classify a PR into a merge lane (auto | agent | director) from its real diff.

Usage:
  merge_policy.py classify --base origin/main [--head HEAD] [--labels a,b] [--branch t/M0-03-x] [--json]
  merge_policy.py classify --pr N [--json]          # uses gh for diff stats, labels and branch
  merge_policy.py explain                           # print the rules table

Output: one summary line `lane=<lane> ...` + `REASON ...` lines (or JSON with --json).
Exit: 0 for classify (the lane is the result), 1 with --enforce on an unapproved director lane, 2 on usage/config error.
Stdlib only (Python 3.11+ for tomllib).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from harness.config import HarnessConfig, HarnessConfigError, archived_tasks, load_runtime_config
from harness.graph import PROTECTED, main_ref, task_of_branch


def _repo_root() -> Path:
    """The git repo we're run in: the diff being classified lives there (CI runs the BASE
    branch's classifier from inside the PR checkout)."""
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(out.stdout.strip()) if out.returncode == 0 else Path(__file__).resolve().parent.parent


ROOT = _repo_root()
# Config and policy come from the repo this harness lives in (in CI: the BASE checkout), so a
# PR cannot loosen its own lane by editing its .harness.toml.
HARNESS_ROOT = Path(__file__).resolve().parent.parent

# Invalid config is fatal for the CLI (main() exits 2); only a missing file means defaults.
CONFIG_ERROR: HarnessConfigError | None = None
try:
    _cfg = load_runtime_config(HARNESS_ROOT)
except HarnessConfigError as _err:
    CONFIG_ERROR, _cfg = _err, HarnessConfig()

POLICY = HARNESS_ROOT / _cfg.policy.file
GRAPH = ROOT / _cfg.project.graph_file
TASK_ID_REGEX = _cfg.project.task_id_regex
LANES = ["auto", "agent", "director"]  # strictness order
# Runtime "relax Director lane" switch (dashboard): these rules never relax, whatever the file says, so an
# agent (same Unix user, same gh login as the Director) can never relax its own guardrails or the money path.
NEVER_RELAX = ("money-path", "irreversible", "harness-guards")
RELAXABLE_LABELS = ("plan",)  # tier:T0 / needs-human / do-not-merge never relax
MAX_RELAX_HOURS = 72
APPROVED_LABEL = "director-approved"
MANUAL_RULES = ("money-path", "irreversible")  # like T0: the label approves, a person still merges
STOP_LABELS = ("do-not-merge", "needs-human")  # no approval overrides these
TEST_PATHS = ["tests/**", "test/**", "**/tests/**", "**/__tests__/**", "*.test.*", "*.spec.*", "*_test.*"]


@dataclass
class FileStat:
    path: str
    added: int
    deleted: int


@dataclass
class Result:
    lane: str = "auto"
    reasons: list[str] = field(default_factory=list)
    rules_hit: set[str] = field(default_factory=set)
    size: int = 0
    skip_review: bool = False
    relaxed: list[str] = field(default_factory=list)  # director reasons lowered to agent by the relax switch
    by_hand: list[str] = field(default_factory=list)  # why the loop never merges it, whatever the Director's label says

    def bump(self, lane: str, reason: str) -> None:
        if LANES.index(lane) > LANES.index(self.lane):
            self.lane = lane
        self.reasons.append(f"{lane}: {reason}")


def director_tiers_file(project: str | None = None) -> Path:
    """Runtime switch (per machine, like pause-*): extra tiers that need the Director, e.g. `T1`."""
    return Path.home() / f".{project or _cfg.project.name}" / "state" / "director-tiers"


def extra_director_tiers(path: Path | None = None) -> list[str]:
    """Tiers listed in the switch file (comma/space/newline separated). Unknown tokens are ignored."""
    p = path or director_tiers_file()
    try:
        words = p.read_text().replace(",", " ").split()
    except OSError:
        return []
    return sorted({w for w in words if w in {"T0", "T1", "T2", "T3"}})


def director_relax_file(project: str | None = None) -> Path:
    """Runtime switch: {until, scope, set_at, set_by}; scoped director rules act as `agent` until `until`."""
    return Path.home() / f".{project or _cfg.project.name}" / "state" / "director-relax.json"


def read_relax(path: Path | None = None) -> dict | None:
    """The raw switch file, or None if absent/unreadable."""
    try:
        d = json.loads((path or director_relax_file()).read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def director_relax(path: Path | None = None, now: datetime | None = None) -> dict | None:
    """The relax switch if in force: now < until <= now + MAX_RELAX_HOURS (a longer `until` written by hand
    is ignored, not clipped). NEVER_RELAX names are dropped from the scope. Malformed = None (the floor)."""
    d = read_relax(path)
    if d is None:
        return None
    try:
        until = datetime.fromisoformat(str(d["until"]).replace("Z", "+00:00"))
        now = now or datetime.now(UTC)
        if not now < until <= now + timedelta(hours=MAX_RELAX_HOURS):
            return None
        scope = sorted({s for s in d["scope"] if isinstance(s, str) and s not in NEVER_RELAX})
    except (TypeError, KeyError, ValueError):  # missing keys, non-list scope, bad date, naive datetime
        return None
    return {**d, "until": until.strftime("%Y-%m-%dT%H:%M:%SZ"), "scope": scope} if scope else None


def relax_tick(path: Path | None = None, now: datetime | None = None) -> str:
    """Loop hook: drop an expired/invalid switch and say so; log a new or restored switch once. "" = none."""
    p = path or director_relax_file()
    seen = p.with_name(p.name + ".seen")
    rx = director_relax(p, now)
    if p.exists() and rx is None:
        raw = read_relax(p) or {}
        p.unlink(missing_ok=True)
        seen.unlink(missing_ok=True)
        until = raw.get("until", "?")
        return f"director relax: expired or invalid (until {until}), {p} removed; back to the floor"
    if rx:
        key = f"{rx['until']} {','.join(rx['scope'])}"
        if not seen.exists() or seen.read_text() != key:
            seen.write_text(key)
            by = f"set {rx.get('set_at', '?')} by {rx.get('set_by', '?')}"
            return f"director relax: ON until {rx['until']} for {', '.join(rx['scope'])} ({by})"
        return ""
    if seen.exists():
        seen.unlink()
        return "director relax: restored (switch removed); Director lane back to the floor"
    return ""


def relax_scopes(pol: dict) -> list[dict]:
    """What the relax switch can name: director rules (NEVER_RELAX ones locked), the plan label, size."""
    out = [
        {"name": r["name"], "why": r.get("why", ""), "locked": r["name"] in NEVER_RELAX}
        for r in pol.get("rule", [])
        if r["lane"] == "director"
    ]
    labels = pol.get("guards", {}).get("force_director_labels", [])
    out += [{"name": lb, "why": f"PRs labelled '{lb}'", "locked": False} for lb in RELAXABLE_LABELS if lb in labels]
    if pol.get("size", {}).get("agent_max_lines"):
        out.append({"name": "size", "why": "PRs over agent_max_lines", "locked": False})
    return out


def load_policy(path: Path | None = None, switch: Path | None = None, relax: Path | None = None) -> dict:
    """The policy from git, plus the Director's runtime switches. The tier switch can only ADD tiers
    to `task_tier_director` (and their `tier:Tn` force labels). The relax switch (`director_relax`) lowers
    scoped director reasons to `agent` for at most MAX_RELAX_HOURS; NEVER_RELAX rules, T0 tasks and the other
    guards stay director. CI (no switch file) applies the floor."""
    p = path or POLICY
    pol = tomllib.loads(p.read_text())
    extra = extra_director_tiers(switch)
    if extra:
        g = pol.setdefault("guards", {})
        g["task_tier_director"] = sorted(set(g.get("task_tier_director", [])) | set(extra))
        g["force_director_labels"] = sorted(set(g.get("force_director_labels", [])) | {f"tier:{t}" for t in extra})
        g["director_tiers_switch"] = extra
    if rx := director_relax(relax):
        pol["director_relax"] = rx
    return pol


def match(path: str, globs: list[str]) -> bool:
    for g in globs:
        # "**" spans dirs; fnmatch's "*" already matches "/" so "src/**" works.
        # "*.md" must also match nested files like docs/x.md.
        if fnmatch.fnmatch(path, g) or ("/" not in g and fnmatch.fnmatch(Path(path).name, g)):
            return True
        if g.endswith("/**") and path.startswith(g[:-3] + "/"):
            return True
    return False


def _rule_lane(r: dict, now: datetime | None = None) -> str:
    """A rule's lane right now. `relaxed_lane` + `relaxed_until` (ISO 8601 UTC) is a temporary Director
    exception: the rule uses `relaxed_lane` until the deadline, then its normal `lane` again by itself
    (nothing to remember to undo). The exception can only be added through this protected file."""
    until = r.get("relaxed_until")
    if until and r.get("relaxed_lane"):
        if (now or datetime.now(UTC)) < datetime.fromisoformat(str(until).replace("Z", "+00:00")):
            return r["relaxed_lane"]
    return r["lane"]


def rule_for(path: str, policy: dict, now: datetime | None = None, relax: bool = True) -> tuple[str, str]:
    """Strictest matching rule for one file -> (lane, rule name). relax=False ignores the relax switch."""
    scope = set(policy.get("director_relax", {}).get("scope", [])) - set(NEVER_RELAX) if relax else set()
    best: tuple[str, str] | None = None
    for r in policy.get("rule", []):
        if match(path, r["paths"]):
            lane = _rule_lane(r, now)
            if lane == "director" and r["name"] in scope:
                lane = "agent"
            if best is None or LANES.index(lane) > LANES.index(best[0]):
                best = (lane, r["name"])
    return best or (policy["default"]["lane"], "default")


def task_tier(
    branch: str,
    graph_path: Path | None = None,
    task_id_regex: str | None = None,
) -> tuple[str | None, str | None]:
    gp = graph_path or GRAPH
    if task_id_regex:
        m = re.match(task_id_regex, branch or "")
        tid = m.group(1) if m else None
    else:
        tid = task_of_branch(branch)
    if not tid or not gp.exists():
        return tid, None
    for t in json.loads(gp.read_text()).get("tasks", []) + archived_tasks(gp):
        if t["id"] == tid:
            return tid, t.get("tier")
    return tid, None


def plan_graphs(
    labels: list[str], policy: dict, base: str, head: str, cwd: Path | None = None
) -> tuple[dict, dict] | None:
    """For a `plan` PR (when guards.plan_agent_tiers is set): tasks by id in the graph at
    merge-base(base, head) and at head (what the PR changed); fetches an unknown head sha.
    None = not a plan PR, or git can't tell (the caller keeps such a PR director lane)."""
    if "plan" not in labels or not policy.get("guards", {}).get("plan_agent_tiers"):
        return None

    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=cwd or ROOT, capture_output=True, text=True, check=True).stdout

    def tasks(ref: str) -> dict:
        return {t["id"]: t for t in json.loads(git("show", f"{ref}:{_cfg.project.graph_file}"))["tasks"]}

    try:
        try:
            git("cat-file", "-e", f"{head}^{{commit}}")
        except subprocess.CalledProcessError:
            git("fetch", "-q", "origin", head)
        return tasks(git("merge-base", base, head).strip()), tasks(head)
    except (subprocess.CalledProcessError, ValueError, KeyError):
        return None


def plan_blockers(old: dict, new: dict, policy: dict) -> list[str]:
    """Why a `plan` PR still needs the Director ([] = agent lane). Agent lane needs: >= 1 added task,
    every added task in guards.plan_agent_tiers (minus task_tier_director) touching no director-lane path,
    no existing task deleted or with a protected field changed. An archive move looks like a deletion."""
    g = policy.get("guards", {})
    ok = set(g.get("plan_agent_tiers", [])) - set(g.get("task_tier_director", []))
    out = [f"task {tid} deleted" for tid in old if tid not in new]
    out += [
        f"task {tid}: protected field '{k}' changed"
        for tid, t in old.items()
        if tid in new
        for k in PROTECTED
        if t.get(k) != new[tid].get(k)
    ]
    added = [t for tid, t in new.items() if tid not in old]
    if not added:
        out.append("adds no task")
    rules = [r for r in policy.get("rule", []) if _rule_lane(r) == "director"]
    for t in added:
        if t.get("tier") not in ok:
            out.append(f"new task {t['id']} is tier {t.get('tier')}")
        for p in t.get("touches", []):
            # a directory touch ("src/app/", "harness") counts if any director glob lies under it
            pre = p.rstrip("/") + "/"
            hit = next(
                (r["name"] for r in rules if match(p, r["paths"]) or any(x.startswith(pre) for x in r["paths"])),
                None,
            )
            if hit:
                out.append(f"new task {t['id']} touches {p} (rule '{hit}')")
    return out


def classify(
    files: list[FileStat],
    labels: list[str],
    branch: str,
    policy: dict,
    graph_path: Path | None = None,
    task_id_regex: str | None = None,
    plan: tuple[dict, dict] | None = None,
) -> Result:
    """`plan`: (tasks at merge-base, tasks at head) from plan_graphs for a `plan` PR; None = not read."""
    res = Result()
    if not files:
        res.reasons.append("auto: empty diff")
        return res

    scope = set(policy.get("director_relax", {}).get("scope", []))
    ignore = policy.get("size", {}).get("ignore_for_size", [])
    for f in files:
        lane, name = rule_for(f.path, policy)
        res.rules_hit.add(name)
        if lane != "auto":
            res.bump(lane, f"{f.path} matches rule '{name}'")
        if scope and lane != "director" and (floor := rule_for(f.path, policy, relax=False))[0] == "director":
            res.relaxed.append(floor[1])
        if not match(f.path, ignore):
            res.size += f.added + f.deleted

    size = policy.get("size", {})
    agent_max = size.get("agent_max_lines")
    if agent_max and res.size > agent_max:
        why = f"{res.size} changed lines > agent_max_lines={agent_max} (split the PR)"
        if "size" in scope:
            res.relaxed.append("size")
            res.bump("agent", why)
        else:
            res.bump("director", why)
    elif size.get("auto_max_lines") and res.size > size["auto_max_lines"]:
        res.bump("agent", f"{res.size} changed lines > auto_max_lines={size['auto_max_lines']}")

    g = policy.get("guards", {})
    test_paths = g.get("test_paths", TEST_PATHS)
    test_del = sum(f.deleted - f.added for f in files if match(f.path, test_paths))
    if test_del > g.get("test_deletion_threshold_lines", 10):
        res.bump(g.get("test_deletion_bumps_to", "director"), f"net {test_del} test lines deleted")
    for lb in labels:
        if lb not in g.get("force_director_labels", []):
            continue
        why = ""
        if lb == "plan" and (ok_tiers := g.get("plan_agent_tiers")):
            blockers = plan_blockers(*plan, policy) if plan else ["graph diff not read"]
            if not blockers:
                res.bump("agent", f"label 'plan': adds only {'/'.join(ok_tiers)} tasks, no protected edits")
                continue
            why = f" ({'; '.join(blockers[:5])})"
        if lb in scope and lb in RELAXABLE_LABELS:
            res.relaxed.append(f"label {lb}")
            res.bump("agent", f"label '{lb}'{why}")
        else:
            res.bump("director", f"label '{lb}'{why}")
    tid, tier = task_tier(branch, graph_path=graph_path, task_id_regex=task_id_regex)
    if tier in g.get("task_tier_director", []):
        res.bump("director", f"task {tid} is tier {tier}")
    elif tier in g.get("task_tier_agent", []):
        res.bump("agent", f"task {tid} is tier {tier}")
    if branch and tier is None and (floor := g.get("no_task_lane")):
        res.bump(floor, f"branch '{branch}' belongs to no known task")

    # every rule that matches, not rules_hit: that holds only the one that decided each file's lane
    manual = [r for r in policy.get("rule", []) if r["name"] in MANUAL_RULES]
    res.by_hand = sorted({r["name"] for r in manual if any(match(f.path, r["paths"]) for f in files)})
    res.by_hand += [x for x in labels if x in ("tier:T0", *STOP_LABELS)] + ["T0"] * (tier == "T0")
    if res.lane == "director":
        res.relaxed = []  # another reason still needs the Director: nothing was relaxed
    elif res.relaxed:
        res.relaxed = sorted(set(res.relaxed))
        until = policy["director_relax"]["until"]
        res.reasons.append(f"director→agent: {', '.join(res.relaxed)} (Director lane relaxed until {until})")

    # The Director's skip-review label only ever downgrades `agent` -> `auto`. It cannot touch
    # `director` lane, so guarded paths and T0 tasks are never unlocked by it. Nor a relaxed PR: it needs
    # a real reviewer APPROVE.
    ov = policy.get("overrides", {})
    if res.lane == "agent" and not res.relaxed and ov.get("skip_review_label") in labels:
        res.skip_review = True
        res.reasons.append(f"agent→auto: label '{ov['skip_review_label']}' (Director skip-review)")

    if res.lane == "auto" and not res.reasons:
        res.reasons.append(f"auto: only low-risk paths, {res.size} lines")
    return res


def effective_lane(res: Result) -> str:
    return "auto" if res.skip_review else res.lane


def git_numstat(base: str, head: str, cwd: Path | None = None) -> list[FileStat]:
    """Per-file line counts. Renames count as delete + add (moving a guarded file away is a change to it), and
    -z keeps unusual names unquoted, so every path meets the rules as it is."""
    out = subprocess.run(
        ["git", "diff", "--numstat", "--no-renames", "-z", f"{base}...{head}"],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    stats = []
    for rec in out.split("\0"):
        if rec:
            a, d, p = rec.split("\t", 2)
            stats.append(FileStat(p, int(a) if a != "-" else 0, int(d) if d != "-" else 0))
    return stats


def pr_numstat(base: str, head: str) -> list[FileStat] | None:
    """The PR's files from git: GitHub's list hides the old path of a rename and stops at 100 files.
    None = the commits cannot be read here (then GitHub's list is used)."""
    try:
        if subprocess.run(["git", "cat-file", "-e", f"{head}^{{commit}}"], cwd=ROOT, capture_output=True).returncode:
            subprocess.run(["git", "fetch", "-q", "origin", head], cwd=ROOT, capture_output=True, check=True)
        return git_numstat(base, head)
    except subprocess.CalledProcessError:
        return None


def gh_pr(pr: int, cwd: Path | None = None) -> tuple[list[FileStat], list[str], str, str, str]:
    """(files, labels, head branch, head sha, base branch)."""
    raw = subprocess.run(
        ["gh", "pr", "view", str(pr), "--json", "files,labels,headRefName,headRefOid,baseRefName"],
        cwd=cwd or ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    d = json.loads(raw)
    files = [FileStat(f["path"], f["additions"], f["deletions"]) for f in d["files"]]
    return files, [lb["name"] for lb in d["labels"]], d["headRefName"], d["headRefOid"], d["baseRefName"]


def cmd_classify(a: argparse.Namespace) -> int:
    policy = load_policy(Path(a.policy))
    if a.pr:
        files, labels, branch, head, base_ref = gh_pr(a.pr)
        base = f"origin/{base_ref}"
        files = pr_numstat(base, head) or files
    else:
        files = git_numstat(a.base, a.head)
        labels = [x for x in (a.labels or "").split(",") if x]
        branch, head, base = a.branch or "", a.head, a.base
    graph_path = Path(a.graph) if getattr(a, "graph", None) else GRAPH
    plan = plan_graphs(labels, policy, base, head)
    res = classify(files, labels, branch, policy, graph_path=graph_path, plan=plan)
    lane = effective_lane(res)
    glob = policy.get("global", {})
    automerge = glob.get("automerge_enabled", False) and not glob.get("freeze", False)
    if a.json:
        print(
            json.dumps(
                {
                    "lane": lane,
                    "base_lane": res.lane,
                    "skip_review": res.skip_review,
                    "size": res.size,
                    "rules": sorted(res.rules_hit),
                    "relaxed": res.relaxed,
                    "by_hand": res.by_hand,
                    "reasons": res.reasons,
                    "automerge_allowed": automerge and lane in ("auto", "agent"),
                    "needs_reviewer": lane in ("agent", "director"),
                }
            )
        )
    else:
        print(f"lane={lane} size={res.size} rules={','.join(sorted(res.rules_hit))} automerge={automerge}")
        for r in res.reasons:
            print(f"REASON {r}")
    if a.enforce and (stop := [x for x in STOP_LABELS if x in labels]):
        print(f"ERROR lane: label {', '.join(stop)}")
        return 1
    if a.enforce and res.lane == "director" and APPROVED_LABEL not in labels:
        print(f"ERROR lane: this needs the Director, who adds the label '{APPROVED_LABEL}'")
        return 1
    return 0


def cmd_explain(a: argparse.Namespace) -> int:
    policy = load_policy(Path(a.policy))
    for r in sorted(policy.get("rule", []), key=lambda r: -LANES.index(r["lane"])):
        print(f"{r['lane']:<9} {r['name']:<28} {', '.join(r['paths'])}")
    print(f"{policy['default']['lane']:<9} {'default':<28} (anything else)")
    return 0


def cmd_relax_tick(a: argparse.Namespace) -> int:
    if line := relax_tick():
        print(line)
    return 0


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog or "merge_policy.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--policy", default=str(POLICY))
    p.add_argument("--graph", default=str(GRAPH))
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("classify")
    c.add_argument("--pr", type=int)
    c.add_argument("--base", default=main_ref())
    c.add_argument("--head", default="HEAD")
    c.add_argument("--labels")
    c.add_argument("--branch")
    c.add_argument("--policy", default=argparse.SUPPRESS)
    c.add_argument("--graph", default=argparse.SUPPRESS)
    c.add_argument("--json", action="store_true")
    c.add_argument(
        "--enforce", action="store_true", help=f"exit 1 on lane director without label {APPROVED_LABEL} (CI)"
    )
    c.set_defaults(f=cmd_classify)
    e = sub.add_parser("explain")
    e.add_argument("--policy", default=argparse.SUPPRESS)
    e.set_defaults(f=cmd_explain)
    sub.add_parser("relax-tick", help="loop hook: log/remove the director-relax switch").set_defaults(f=cmd_relax_tick)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    a = parser.parse_args(argv)
    if CONFIG_ERROR is not None:
        print(f"ERROR harness-config: {CONFIG_ERROR}")
        return 2
    try:
        return a.f(a)
    except (FileNotFoundError, KeyError, tomllib.TOMLDecodeError) as exc:
        print(f"ERROR merge-policy: {exc}")
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"ERROR merge-policy: `{' '.join(exc.cmd)}` failed: {(exc.stderr or '').strip()}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
