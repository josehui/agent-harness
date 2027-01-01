#!/usr/bin/env python3
"""Measure a builder setup on finished tasks from this repo's own history.

Each task in evals/tasks/ has a commit from before the work was done (`base`), what a builder is told, and a check that
its original builder did not write. A run gives an agent a repo at `base` with the task in its graph and the same
start message the loop sends, in a container without the finished work or a GitHub login. Passed = the check passes
on the branch the agent pushed.

  evals/run.py verify                 the checks: must fail on `base` and pass on `solution` (no agent, no tokens)
  evals/run.py run --repeat 2         run the agent; --prompt FILE replaces the builder prompt, to compare two
  evals/run.py show RESULTS.json ...  the table again

Needs Docker and the image: docker build -t harness-eval --build-arg AGENT="<npm packages>" evals
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "evals" / "tasks"
GIT_ID = ("-c", "user.name=eval", "-c", "user.email=eval@example.com")
# ponytail: reads the token count from omp's JSON stream only. Another CLI needs its own line in `tokens_of`.
OMP = "omp -p --auto-approve --no-session --no-lsp --mode json --tools read,bash,edit,write,grep,glob --model {model} {prompt}"


def git(cwd: Path, *a: str) -> str:
    r = subprocess.run(["git", *GIT_ID, *a], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"git {' '.join(a)}: {r.stderr}")
    return r.stdout.strip()


def load(names: list[str]) -> list[dict]:
    found = [
        json.loads((d / "task.json").read_text()) | {"name": d.name} for d in sorted(TASKS.iterdir()) if d.is_dir()
    ]
    if unknown := set(names) - {t["name"] for t in found}:
        sys.exit(f"no task {', '.join(sorted(unknown))}")
    return [t for t in found if not names or t["name"] in names]


def repo_at(box: Path, commit: str) -> Path:
    """box/work, a clone of box/origin.git whose only history is `commit`'s: nothing later can be found in it."""
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(box / "origin.git")], check=True)
    git(ROOT, "push", "-q", "--no-verify", str(box / "origin.git"), f"{commit}:refs/heads/main")
    git(box, "clone", "-q", "origin.git", "work")
    git(box / "work", "remote", "set-url", "origin", "/eval/origin.git")  # its path inside the container
    for k, v in (("user.name", "eval"), ("user.email", "eval@example.com")):
        git(box / "work", "config", k, v)
    return box / "work"


def docker(box: Path, name: str, image: str, cmd: str, env: dict[str, str] | None = None) -> list[str]:
    return [
        "docker", "run", "--rm", "--init", "--name", name, "--network", "host", "--cpus", "4", "--memory", "6g",
        "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{box}:/eval", "-w", "/eval/work", "-e", "HOME=/eval/home", "-e", "USER=eval",
        *(x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")), image, "bash", "-c", cmd,
    ]  # fmt: skip


def check(box: Path, task: dict, ref: str, image: str) -> tuple[bool, str]:
    """Run the task's check on `ref` with the tests of `base`: the agent's own tests do not count, for or against it."""
    work = box / "check"
    shutil.rmtree(work, ignore_errors=True)
    git(box, "clone", "-q", "origin.git", "check")
    git(work, "checkout", "-q", "--detach", ref)
    shutil.rmtree(work / "tests")
    git(work, "checkout", "-q", task["base"], "--", "tests")
    shutil.copy(TASKS / task["name"] / "check.py", work / "tests" / "test_eval_check.py")
    cmd = "cd /eval/check && uv run -q pytest -q -p no:cacheprovider tests/test_eval_check.py"
    r = subprocess.run(docker(box, f"check-{box.name}", image, cmd), capture_output=True, text=True, timeout=900)
    return r.returncode == 0, (r.stdout + r.stderr)[-3000:]


def new_box(keep: Path, label: str) -> Path:
    box = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=keep))
    (box / "home").mkdir()
    return box


def cmd_verify(a: argparse.Namespace) -> int:
    bad = 0
    for t in load(a.task):
        box = new_box(a.keep, f"verify-{t['name']}")
        repo_at(box, t["solution"])  # contains base
        for ref, want in ((t["base"], False), (t["solution"], True)):
            ok, out = check(box, t, ref, a.image)
            bad += ok != want
            print(f"{'ok ' if ok == want else 'BAD'} {t['name']}: {'passes' if ok else 'fails'} on {ref[:7]}")
            if ok != want or a.verbose:
                print(out)
    return 1 if bad else 0


def tokens_of(event: dict) -> int:
    m = event.get("message") or {}
    if event.get("type") != "message_end" or m.get("role") != "assistant":
        return 0
    return int((m.get("usage") or {}).get("totalTokens") or 0)


class Budget:
    def __init__(self, total: int) -> None:
        self.left, self.lock = total, threading.Lock()

    def spend(self, n: int) -> bool:
        with self.lock:
            self.left -= n
            return self.left > 0


def run_one(t: dict, n: int, a: argparse.Namespace, budget: Budget) -> dict:
    res = {"task": t["name"], "run": n, "passed": False, "handed_over": False, "tokens": 0, "turns": 0, "minutes": 0.0}
    if budget.left <= 0:
        return res | {"ended": "not started: total budget used"}
    box = new_box(a.keep, f"{t['name']}-{n}")
    work = repo_at(box, t["base"])
    for f in a.home:  # the agent's settings and model login, as a copy
        dst = box / "home" / f
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(Path.home() / f, dst)
    shutil.copy(a.prompt, work / "harness/prompts/builder.md")
    if git(work, "status", "--porcelain"):
        git(work, "commit", "-qam", "chore: builder prompt")
    setup = ["scripts/harness", "add", t["title"], "--why", t["why"], "--verify", t["verify"]]
    setup += [x for c in t["acceptance"] for x in ("--accept", c)]
    cmd = f"git push -q origin main && {shlex.join(setup)} && git pull -q --ff-only"
    r = subprocess.run(docker(box, f"setup-{box.name}", a.image, cmd), capture_output=True, text=True)
    if not (m := re.search(r"added (\S+) ", r.stdout)):
        sys.exit(f"cannot add the task: {r.stdout}{r.stderr}")
    tid = m[1]
    prompt = (
        f"You are agent b-{tid} (role: builder). Your task is {tid}. Follow harness/prompts/builder.md exactly. "
        f"Claim it first with: scripts/harness start {tid}"
    )
    agent = a.agent.replace("{model}", shlex.quote(a.model)).replace("{prompt}", shlex.quote(prompt))
    began, name = time.time(), f"eval-{box.name}"
    ended = "finished"
    p = subprocess.Popen(
        docker(box, name, a.image, f"{agent} </dev/null 2>/eval/stderr.txt", {"AGENT_ID": f"b-{tid}"}),
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    timer = threading.Timer(a.minutes * 60, lambda: subprocess.run(["docker", "kill", name], capture_output=True))
    timer.start()
    with (box / "events.jsonl").open("w") as log:
        for line in p.stdout or []:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") != "message_update":  # the partial text; most of the volume
                log.write(line)
            if used := tokens_of(e):
                res["tokens"] += used
                res["turns"] += 1
                if not budget.spend(used) or res["tokens"] > a.max_tokens:
                    ended = "stopped: token limit"
                    subprocess.run(["docker", "kill", name], capture_output=True)
                    break
    rc = p.wait()
    timer.cancel()
    res["minutes"] = round((time.time() - began) / 60, 1)
    if ended == "finished" and rc:
        ended = "stopped: time limit" if res["minutes"] >= a.minutes else f"exit {rc}"
    heads = git(box / "origin.git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/t/{tid}-*").splitlines()
    graph = json.loads(git(box / "origin.git", "show", "main:work/graph.json"))
    res["handed_over"] = any(x["id"] == tid and x["status"] == "in_review" for x in graph["tasks"])
    if heads:
        res["passed"], res["check"] = check(box, t, f"origin/{heads[0]}", a.image)
    else:
        res["check"] = "no branch pushed"
    # the container has a network: say so when the agent looked up the original
    res["looked_up"] = bool(
        re.search(r"(github\.com|githubusercontent\.com)/josehui", (box / "events.jsonl").read_text())
    )
    return res | {"ended": ended, "box": str(box)}


def show(rows: list[dict]) -> None:
    print("| Task | Run | Check | Handed over | Tokens | Turns | Min | Ended |\n|---|---|---|---|---|---|---|---|")
    for r in sorted(rows, key=lambda r: (r["task"], r["run"])):
        yes = {True: "yes", False: "no"}
        print(
            f"| {r['task']} | {r['run']} | {'pass' if r['passed'] else 'FAIL'} | {yes[r['handed_over']]} "
            f"| {r['tokens'] / 1e6:.2f} M | {r['turns']} | {r['minutes']} | {r['ended']} |"
        )
    print(f"\npassed {sum(r['passed'] for r in rows)}/{len(rows)}, {sum(r['tokens'] for r in rows) / 1e6:.2f} M tokens")


def cmd_run(a: argparse.Namespace) -> int:
    budget = Budget(a.total_tokens)
    jobs = [(t, n) for n in range(1, a.repeat + 1) for t in load(a.task)]
    rows = []
    with ThreadPoolExecutor(a.jobs) as ex:
        for r in ex.map(lambda j: run_one(*j, a, budget), jobs):
            rows.append(r)
            print(
                f"{r['task']} {r['run']}: {'pass' if r['passed'] else 'FAIL'}, {r['ended']}",
                file=sys.stderr,
                flush=True,
            )
            a.out.write_text(json.dumps(rows, indent=1) + "\n")
    show(rows)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, f in (("verify", cmd_verify), ("run", cmd_run)):
        s = sub.add_parser(name)
        s.set_defaults(f=f)
        s.add_argument("--task", action="append", default=[], help="only this one (repeatable)")
        s.add_argument("--image", default="harness-eval")
        s.add_argument("--keep", type=Path, default=Path(tempfile.gettempdir()) / "harness-eval", help="work directory")
        s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--agent", default=OMP, help="command with {model} and {prompt}")
    s.add_argument("--model", required=True)
    s.add_argument("--home", action="append", default=[], help="settings file under ~ the agent needs (repeatable)")
    s.add_argument("--prompt", type=Path, default=ROOT / "harness/prompts/builder.md", help="builder prompt to measure")
    s.add_argument("--repeat", type=int, default=2)
    s.add_argument("--jobs", type=int, default=2)
    s.add_argument("--minutes", type=int, default=45, help="limit per run")
    s.add_argument("--max-tokens", type=int, default=3_000_000, help="limit per run, input and output")
    s.add_argument("--total-tokens", type=int, default=15_000_000, help="limit for all runs together")
    s.add_argument("--out", type=Path, default=Path("eval-results.json"))
    s = sub.add_parser("show")
    s.add_argument("files", nargs="+", type=Path)
    s.set_defaults(f=lambda a: show([r for f in a.files for r in json.loads(f.read_text())]) or 0)
    a = p.parse_args()
    if a.cmd != "show":
        a.keep.mkdir(parents=True, exist_ok=True)
    return a.f(a)


if __name__ == "__main__":
    sys.exit(main())
