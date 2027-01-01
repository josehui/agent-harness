"""ask_director.sh: the dashboard's "Needs you" waits, one batch at a time, to the Director inbox agent.

    python3 -m harness.dash.asks plan [inbox-id] [its lastUserMessageAt]
                                     print the next batch ("" = nothing new, or a batch still open)
    python3 -m harness.dash.asks sent <inbox-id|new>
                                     the planned batch went out: it is open until answered
    python3 -m harness.dash.asks failed
                                     exit 0 when this send failure starts a streak (log it once), else 1
    python3 -m harness.dash.asks answered
                                     the inbox applied the Director's reply (role prompt `inbox`)

One outstanding batch: nothing more is sent until the Director replied (a user message in the inbox newer than
the batch) or the inbox ran `answered`; new waits accumulate meanwhile. An item (key = kind + ref) is asked
once per version (new PR head, new task note, new question); no reminders (the open batch and the dashboard
are the reminder). A new inbox agent (the old one archived) gets the open batch again.
State: ~/.<project>/state/director-asks.json {inbox, open: {at, ts, keys} (null once answered),
items: {key: {v, sent}}, pending: {key: v}, last_send, failing_since}.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from harness import dash, graph
from harness.config import load_runtime_config

GRACE_S = 24 * 3600  # an item gone from "Needs you" this long (not a gh hiccup) is forgotten: asked again if back
UNTESTED_MIN = 60  # main-untested younger than this, or with a ci run queued / running, is the loop's concern
REPLY_GAP_S = 30  # the batch itself is a user message in the inbox (sent just before `sent`); a reply comes after
WHY_MAX = 200
STATUS_NOTE = re.compile(r"^(todo|claimed|in_review|done|blocked|needs-human): ")
RUNNING = {"queued", "in_progress", "waiting", "requested", "pending"}


def state_path() -> Path:
    return Path.home() / f".{load_runtime_config(graph.ROOT).project.name}" / "state" / "director-asks.json"


def _opts(*o: str) -> str:
    return " ".join(f"{i}) {x}" for i, x in enumerate(o, 1))


def _why(text: str) -> str:
    """The last note segment (graph.py appends ` | <status>: <reason>`), one line, <= WHY_MAX chars."""
    seg = " ".join(STATUS_NOTE.sub("", text.split(" | ")[-1].strip()).split())
    return seg if len(seg) <= WHY_MAX else seg[: WHY_MAX - 1] + "…"


def decided(notes: str) -> bool:
    """A Director decision ("Director 20yy-…") with no status change after it: parked, not re-asked."""
    segs = notes.split(" | ")
    hit = [i for i, x in enumerate(segs) if "Director 20" in x]
    return bool(hit) and not any(STATUS_NOTE.match(x) for x in segs[hit[-1] + 1 :])


def _title(n: int, s: dict) -> str:
    p = next((p for p in s["prs"] if p["number"] == n), {})
    if p.get("title"):
        return p["title"]
    try:  # not an open PR (merged, closed): ask gh
        return dash.run(["gh", "pr", "view", str(n), "--json", "title", "-q", ".title"]).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _ci_running(sha: str) -> bool:
    try:
        runs = json.loads(
            dash.run(["gh", "run", "list", "--branch", "main", "--commit", sha, "--json", "status"]) or "[]"
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return True  # unknown: not the Director's to chase
    return any((r.get("status") or "").lower() in RUNNING for r in runs)


def item(n: dict, s: dict) -> tuple[str, str, str] | None:
    """(key, version, one message line) for one needs_you entry of dash.collect state `s`; None = skip."""
    repo, kind, why = s.get("repo_url", ""), n["kind"], _why(n["why"])
    link, ver = n.get("url") or "", ""
    if n.get("pr"):
        p = next((p for p in s["prs"] if p["number"] == n["pr"]), {})
        ref, link, ver = f"#{n['pr']}", f"{repo}/pull/{n['pr']}", p.get("head", "")
        what = f'PR #{n["pr"]} "{_title(n["pr"], s)}"'
        opts: tuple[str, ...] = ("close it", "leave it to me", "say what the agents should do")
        if kind == "merge":  # director lane: asked only once it can merge (or only lacks the label)
            if not str(p.get("review", "")).startswith("APPROVE") or p.get("mergeable") == "CONFLICTING":
                return None
            if p.get("ci") == "green":
                why, opts = (
                    "reviewer APPROVE, CI green",
                    ("merge it", "request changes (say what)", "close it"),
                )
            elif p.get("ci_sans_guards") == "green" and "director-approved" not in p.get("labels", []):
                why = "reviewer APPROVE, CI green except pr-guards: needs your director-approved label"
                opts = ("add director-approved (then it merges)", "request changes (say what)", "close it")
            else:
                return None
            ver += f":{p.get('ci')}"
    elif n.get("task"):
        t = next((t for t in s["tasks"] if t["id"] == n["task"]), {})
        if kind != "contract" and decided(n["why"]):
            return None
        ref, ver = n["task"], n["why"]  # status + its reason (graph notes): a new reason asks again
        link = f"{repo}/pull/{t['pr']}" if t.get("pr") else ""
        what = f'task {ref} "{t.get("title", "")}" ({kind})'
        opts = (
            ("approve (DIRECTOR APPROVED)", "request changes (say what)")
            if kind == "contract"
            else ("back to todo", "leave it", "say what to do")
        )
    elif kind == "request":
        ref, link = f"#{n['issue']}", f"{repo}/issues/{n['issue']}"
        what = f"request #{n['issue']}"
        if "question" in n:  # labelled needs-director by triage: its question (<= 600 chars) carries the options
            why = n["question"] or why
            ver, opts = why, ()  # reply "#n <its option number>"
        else:
            opts = ("leave it to the next triage batch", "close it", "say what to do")
    else:  # perf-nightly, main-untested, launch, stall: facts to act on, no repo object to decide
        if kind == "main-untested":
            mu = s.get("main_untested") or {}
            if mu.get("minutes", 0) <= UNTESTED_MIN or _ci_running(mu.get("sha", "")):
                return None
        ref = {"perf-nightly": "perf", "main-untested": "main"}.get(kind) or n.get("agent") or n.get("ref") or kind
        what, opts = kind, ("I'll look (ack)", "say what to do")
        ver = link if kind == "main-untested" else ""
        if kind == "perf-nightly":
            ver = ",".join((s.get("perf_nightly") or {}).get("failed") or [])
    opt = f" Options: {_opts(*opts)}." if opts else ""
    line = f'{what}: {why}.{opt} {link} — reply "{ref} <option>[: note]"'
    return f"{kind}:{n.get('cause') or ref}", ver, " ".join(line.split())


def relaxed(prs: list[int], repo: str) -> tuple[str, str, str]:
    """Every PR merged while relaxed as ONE item."""
    refs = ", ".join(f"#{n}" for n in prs)
    line = (
        f"{len(prs)} PRs merged while relaxed ({refs}): review when back. Options: "
        f"{_opts('all fine', 'list the ones to revert')}. {repo}/pulls?q=is%3Apr+label%3Amerged-relaxed"
        ' — reply "relaxed <option>[: PR numbers]"'
    )
    return "merged-relaxed", ",".join(map(str, prs)), line


def plan(s: dict, st: dict, now: float, inbox: str, replied: str = "") -> str:
    """The next batch ("" if none, or one is still unanswered); updates st (pending, pruned items, open).

    inbox: the live inbox agent id ("" = none: the open batch went with the old one). replied: its
    lastUserMessageAt (the Director's reply is a newer user message than the batch)."""
    if "inbox" not in st:  # state from before the inbox: those went to another agent; ask the inbox afresh
        st["items"], st["open"] = {}, None
    items = st.setdefault("items", {})
    op = st.get("open")
    if not inbox and st.get("inbox") == "new" and op and now - op["ts"] < 600:
        return ""  # just started: not listed yet (never start a second inbox)
    if not inbox or st.get("inbox") not in (inbox, "new", None):  # a new inbox never saw the open batch
        for k in (op or {}).get("keys", []):
            items.pop(k, None)
        op = st["open"] = None
    if inbox:
        st["inbox"] = inbox
    # our own send is a user message too (just before op ts): only a later one is a reply
    reply = datetime.fromisoformat(replied).timestamp() - REPLY_GAP_S if replied else 0
    if op and reply <= op["ts"]:
        st["pending"] = {}
        return ""
    st["open"] = None
    needs = s["needs_you"]
    rows = [r for n in needs if n["kind"] != "merged-relaxed" and (r := item(n, s))]
    if rel := sorted(n["pr"] for n in needs if n["kind"] == "merged-relaxed"):
        rows.append(relaxed(rel, s.get("repo_url", "")))
    lines, pending = [], {}
    for key, ver, text in rows:
        if key in pending or (items.get(key) or {}).get("v") == ver:
            continue
        pending[key] = ver
        lines.append(text)
    live = {k for k, _, _ in rows}  # absent < GRACE_S (a gh hiccup, a label flapping): kept, so not re-asked
    st["items"] = {k: v for k, v in items.items() if k in live or now - v["sent"] < GRACE_S}
    st["pending"] = pending
    if not lines:
        return ""
    body = "\n".join(f"{i}. {x}" for i, x in enumerate(lines, 1))
    return (
        f"{s['project']} loop: waiting on you ({len(lines)}):\n{body}\n"
        'Answer each as its reply shows, e.g. "#61 1". Nothing more comes until you reply.'
    )


def _iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    cmd, arg, replied = (args + ["", "", ""])[:3]
    p = state_path()
    try:
        st = json.loads(p.read_text())
    except (OSError, ValueError):
        st = {}
    now = time.time()
    rc = 0
    if cmd == "plan":
        print(plan(dash.collect(), st, now, arg, replied))
    elif cmd == "sent" and arg:
        keys = st.pop("pending", {})
        st["items"] = st.get("items", {}) | {k: {"v": v, "sent": now} for k, v in keys.items()}
        st["open"] = {"at": _iso(), "ts": now, "keys": list(keys)}
        st["inbox"], st["last_send"], st["failing_since"] = arg, _iso(), None
    elif cmd == "failed":
        rc = 1 if st.get("failing_since") else 0
        st["failing_since"] = st.get("failing_since") or _iso()
    elif cmd == "answered":
        st["open"] = None  # no timestamp to compare: the wall clock can step back between `sent` and here
    else:
        print(
            "usage: python3 -m harness.dash.asks plan [inbox] [replied] | sent <inbox> | failed | answered",
            file=sys.stderr,
        )
        return 2
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st))
    return rc


if __name__ == "__main__":
    sys.exit(main())
