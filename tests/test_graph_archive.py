"""`graph.py archive`: refuses unless the milestone is done; moves its files and tasks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from harness import dash, graph, policy
from harness.config import Hosts
from harness.graph import main

pytestmark = pytest.mark.invariant


def _task(tid: str, milestone: str, status: str) -> dict:
    return {
        "id": tid,
        "milestone": milestone,
        "title": tid,
        "tier": "T3",
        "deps": [],
        "status": status,
        "acceptance": ["a"],
        "verify": ["true"],
        "touches": [],
    }


def _setup(tmp_path: Path, m0_status: str) -> Path:
    work = tmp_path / "work"
    for kind in ("contracts", "reviews", "progress"):
        (work / kind).mkdir(parents=True)
    g = {"milestones": ["M0", "M1"], "tasks": [_task("M0-1", "M0", m0_status), _task("M1-1", "M1", "todo")]}
    (work / "graph.json").write_text(json.dumps(g))
    for rel in (
        "contracts/M0-1.md",
        "contracts/M0-10.md",
        "contracts/M1-1.md",
        "contracts/_TEMPLATE.md",
        "reviews/M0-1.md",
        "reviews/pr2.md",
        "progress/2026-01-01-M0-1-b-M0-1-1.md",
        "progress/2026-01-01-M0-10-b-M0-10-1.md",
    ):
        (work / rel).write_text("x")
    return work


def test_archive_refuses_when_task_not_done(tmp_path: Path, capsys) -> None:
    work = _setup(tmp_path, "in_review")
    assert main(["--graph", str(work / "graph.json"), "archive", "M0", "--apply"]) == 3
    assert "M0-1" in capsys.readouterr().out
    assert (work / "contracts/M0-1.md").exists()
    assert not (work / "archive").exists()


def test_archive_dry_run_then_apply_moves_only_matching(tmp_path: Path) -> None:
    work = _setup(tmp_path, "done")
    gp = str(work / "graph.json")
    assert main(["--graph", gp, "archive", "M0"]) == 0
    assert not (work / "archive").exists()  # dry-run by default
    assert main(["--graph", gp, "archive", "M0", "--apply"]) == 0
    moved = sorted(p.relative_to(work / "archive/M0").as_posix() for p in (work / "archive/M0").rglob("*.md"))
    assert moved == ["contracts/M0-1.md", "progress/2026-01-01-M0-1-b-M0-1-1.md", "reviews/M0-1.md"]
    for left in ("contracts/M0-10.md", "contracts/M1-1.md", "contracts/_TEMPLATE.md", "reviews/pr2.md"):
        assert (work / left).exists()
    assert (work / "progress/2026-01-01-M0-10-b-M0-10-1.md").exists()
    (work / "contracts/M0-1.md").write_text("new")  # re-archiving must not overwrite
    assert main(["--graph", gp, "archive", "M0", "--apply"]) == 4
    assert (work / "contracts/M0-1.md").exists()


# --- tasks move to work/archive/graph-<M>.json and stay resolvable -------------------------
ROOT = Path(__file__).resolve().parents[1]
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _t(tid: str, m: str, status: str, deps: list[str] | None = None, tier: str = "T2", touches=None) -> dict:
    return {
        "status": status,
        "claimed_by": None,
        "pr": None,
        "milestone": m,
        "id": tid,
        "tier": tier,
        "deps": deps or [],
        "title": f"{tid} title",
        "acceptance": [f"{tid} works"],
        "verify": ["true"],
        "touches": touches or [f"src/{tid}/"],
        "notes": "n",
    }


FIX = {
    "milestones": ["A", "B"],
    "tasks": [
        _t("A-01", "A", "done", tier="T0", touches=["src/a/"]),
        _t("A-02", "A", "done", ["A-01"]),
        _t("B-01", "B", "todo", ["A-01", "A-02"]),
        _t("B-02", "B", "claimed", ["A-02"], tier="T1", touches=["src/b/"]),
        _t("B-03", "B", "todo", ["B-02"]),
        _t("B-04", "B", "todo", [], touches=["src/b/x"]),
    ],
}


def _pair(tmp_path: Path) -> tuple[Path, Path]:
    """Same fixture twice: `plain` (nothing archived) and `arch` (milestone A archived via the CLI)."""
    out = []
    for name in ("plain", "arch"):
        w = tmp_path / name / "work"
        w.mkdir(parents=True)
        (w / "graph.json").write_text(json.dumps(FIX, indent=2) + "\n")
        out.append(w / "graph.json")
    assert main(["--graph", str(out[1]), "archive", "A", "--apply"]) == 0
    return out[0], out[1]


def _quiet_pair(tmp_path: Path, capsys) -> tuple[Path, Path]:
    pair = _pair(tmp_path)
    capsys.readouterr()
    return pair


def _cli(gp: Path, *a: str, capsys) -> tuple[int, str]:
    rc = main(["--graph", str(gp), *a])
    return rc, capsys.readouterr().out


def test_archive_apply_moves_tasks_byte_identical(tmp_path: Path, capsys) -> None:
    w = tmp_path / "work"
    w.mkdir()
    gp = w / "graph.json"
    gp.write_text(json.dumps(FIX, indent=2) + "\n")
    rc, out = _cli(gp, "archive", "A", capsys=capsys)
    before = json.dumps(FIX, indent=2)
    rest = json.dumps({**FIX, "tasks": FIX["tasks"][2:]}, indent=2)
    assert rc == 0 and f"would move 2 tasks ({len(before) - len(rest)} bytes) to archive/graph-A.json" in out, out
    assert not (w / "archive").exists() and json.loads(gp.read_text()) == FIX  # dry run writes nothing
    assert _cli(gp, "archive", "A", "--apply", capsys=capsys)[0] == 0
    arch = json.loads((w / "archive" / "graph-A.json").read_text())
    assert arch == {"milestone": "A", "tasks": FIX["tasks"][:2]}  # same objects, same field order
    for old, new in zip(FIX["tasks"][:2], arch["tasks"], strict=True):
        assert json.dumps(old) == json.dumps(new)
    assert [t["id"] for t in json.loads(gp.read_text())["tasks"]] == ["B-01", "B-02", "B-03", "B-04"]
    rc, out = _cli(gp, "archive", "A", "--apply", capsys=capsys)
    assert rc == 4 and "already archived" in out  # never overwrites an archive
    rc, out = _cli(gp, "archive", "B", capsys=capsys)
    assert rc == 3 and "not done" in out


def test_archive_refused_when_on_main(tmp_path: Path, monkeypatch, capsys) -> None:
    """graph-M.json already on origin/main (another PR archived M) but not here: still refused."""
    w = tmp_path / "work"
    w.mkdir()
    gp = w / "graph.json"
    gp.write_text(json.dumps(FIX, indent=2) + "\n")
    monkeypatch.setattr(graph, "_pushes_main", lambda a: True)
    monkeypatch.setattr(graph, "git", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""))
    rc, out = _cli(gp, "archive", "A", "--apply", capsys=capsys)
    assert rc == 4 and "on origin/main" in out and not (w / "archive").exists()


def test_resolvable_same_results_after_archive(tmp_path: Path, capsys) -> None:
    plain, arch = _quiet_pair(tmp_path, capsys)
    for args in (
        ["next", "--json", "--parallel", "5"],
        ["summary"],
        ["ids", "--status", "done"],
        ["deps-open", "B-01"],
        ["deps-open", "B-03"],
    ):
        a, b = _cli(plain, *args, capsys=capsys), _cli(arch, *args, capsys=capsys)
        assert a == b, (args, a, b)
    assert _cli(arch, "next", "--json", "--parallel", "5", capsys=capsys)[1].strip() == '["B-01"]'  # B-04 overlaps B-02
    assert _cli(arch, "deps-open", "B-03", capsys=capsys)[1].strip() == "B-02"
    assert _cli(arch, "ids", "--status", "claimed", "--tiers", "T0,T1", "--with-tier", capsys=capsys)[1] == "B-02 T1\n"
    rc, out = _cli(arch, "show", "A-01", capsys=capsys)
    assert rc == 0 and json.loads(out) == FIX["tasks"][0] | {"archived": True}
    gp_, ga = graph.load_all(plain), graph.load_all(arch)
    assert [t["id"] for t in graph.ready(gp_)] == [t["id"] for t in graph.ready(ga)]


def test_check_rejects_id_in_both_and_reuse(tmp_path: Path, capsys) -> None:
    _, arch = _quiet_pair(tmp_path, capsys)
    g = json.loads(arch.read_text())
    g["tasks"].append(_t("A-01", "A", "todo"))  # a new task reusing an archived id
    arch.write_text(json.dumps(g))
    rc, out = _cli(arch, "check", capsys=capsys)
    assert rc == 1 and "A-01: id is in work/graph.json and in the archive" in out


def test_add_from(tmp_path: Path, capsys) -> None:
    _, arch = _quiet_pair(tmp_path, capsys)
    before = arch.read_text()
    bad = [tmp_path / f"bad{i}.json" for i in range(3)]
    bad[0].write_text(json.dumps(_t("A-02", "A", "todo")))  # archived id
    bad[1].write_text(json.dumps(_t("B-01", "B", "todo")))  # duplicate
    bad[2].write_text(json.dumps(_t("C-01", "C", "todo", ["Z-9"])))  # unknown dep
    for f in bad:
        rc, out = _cli(arch, "add", "--from", str(f), capsys=capsys)
        assert rc == 1 and "0 tasks added" in out, out
        assert arch.read_text() == before
    new = {k: v for k, v in _t("C-01", "C", "todo", ["A-01"]).items() if k not in ("status", "claimed_by", "pr")}
    good = tmp_path / "good.json"
    good.write_text(json.dumps([new]))
    rc, out = _cli(arch, "add", "--from", str(good), capsys=capsys)
    assert rc == 0 and "C-01" in out
    g = json.loads(arch.read_text())
    assert g["milestones"] == ["A", "B", "C"] and g["tasks"][-1]["status"] == "todo"
    assert _cli(arch, "check", capsys=capsys)[0] == 0


def test_classify_same_after_archive(tmp_path: Path) -> None:
    plain, arch = _pair(tmp_path)
    pol = policy.load_policy(switch=Path("/nonexistent/director-tiers"))
    files = [policy.FileStat("docs/x.md", 1, 0)]
    for br in ("t/A-01-refunds", "t/A-02-x", "t/B-02-y"):
        a = policy.classify(files, [], br, pol, graph_path=plain)
        b = policy.classify(files, [], br, pol, graph_path=arch)
        assert (policy.effective_lane(a), a.reasons) == (policy.effective_lane(b), b.reasons), br
    assert policy.effective_lane(policy.classify(files, [], "t/A-01-k", pol, graph_path=arch)) == "director"


def test_task_field_sees_archive(tmp_path: Path) -> None:
    plain, arch = _pair(tmp_path)
    pol = tmp_path / "policy.toml"
    pol.write_text("")
    for tid, key in (
        ("A-01", "tier"),
        ("A-02", "needs_local_data"),
        ("B-02", "touches"),
        ("A-01", "touches"),
    ):
        assert Hosts(pol, "p", plain).task_field(tid, key) == Hosts(pol, "p", arch).task_field(tid, key)
    assert Hosts(pol, "p", arch).task_field("A-01", "tier") == "T0"


def test_dash_milestones_same_after_archive(tmp_path: Path) -> None:
    def runner(cmd: list[str]) -> str:
        return "[]" if cmd[0] in ("gh", "paseo") else ""

    plain, arch = _pair(tmp_path)
    log = tmp_path / "loop.log"
    log.write_text("")
    s = [
        dash.collect(runner=runner, log_path=log, graph_path=p, remote=False, perf_path=tmp_path / "x")
        for p in (plain, arch)
    ]
    assert s[0]["milestones"] == s[1]["milestones"]
    assert s[1]["milestones"][0] | {} == {**s[1]["milestones"][0], "id": "A", "done": 2, "total": 2}
    assert s[0]["throughput"] == s[1]["throughput"]


# --- git-backed: check --base, claim/status/done on origin/main ----------------------------------
def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(
        ["git", *a], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    """Scratch repo with a copy of the harness, FIX on main, a feature branch `feat` checked out."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    w = tmp_path / "w"
    _git(tmp_path, "clone", "-q", str(origin), str(w))
    _git(w, "checkout", "-q", "-b", "main")
    (w / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "graph.py", w / "scripts" / "graph.py")
    shutil.copytree(ROOT / "harness", w / "harness", ignore=shutil.ignore_patterns("__pycache__"))
    (w / ".gitignore").write_text("__pycache__/\n")
    (w / "work").mkdir()
    (w / "work" / "graph.json").write_text(json.dumps(FIX, indent=2) + "\n")
    _git(w, "add", "-A")
    _git(w, "commit", "-qm", "init")
    _git(w, "push", "-q", "origin", "main")
    _git(w, "checkout", "-q", "-b", "feat")
    return w


def _g(w: Path, *a: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/graph.py", *a],
        cwd=w,
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
    )


def _archive_commit(w: Path, msg: str = "archive A") -> None:
    assert _g(w, "archive", "A", "--apply").returncode == 0
    _git(w, "add", "-A")
    _git(w, "commit", "-qm", msg)


def test_check_base_move_is_unchanged(clone: Path) -> None:
    _archive_commit(clone)
    r = _g(clone, "check", "--base", "origin/main")
    assert r.returncode == 0, r.stdout


def test_check_base_delete_from_both_fails(clone: Path) -> None:
    _archive_commit(clone)
    a = clone / "work" / "archive" / "graph-A.json"
    d = json.loads(a.read_text())
    d["tasks"] = d["tasks"][1:]
    a.write_text(json.dumps(d))
    r = _g(clone, "check", "--base", "origin/main")
    assert r.returncode == 1 and "A-01: task deleted from graph and archive" in r.stdout


def test_check_base_archived_field_edit_fails(clone: Path) -> None:
    _archive_commit(clone)
    a = clone / "work" / "archive" / "graph-A.json"
    d = json.loads(a.read_text())
    d["tasks"][0]["acceptance"] = ["weakened"]
    a.write_text(json.dumps(d))
    r = _g(clone, "check", "--base", "origin/main")
    assert r.returncode == 1 and "A-01: protected field 'acceptance' changed" in r.stdout


def test_check_base_edit_after_archive_on_main_fails(clone: Path) -> None:
    """Base (fork) already archived: editing an archived task on a later branch is caught."""
    _git(clone, "checkout", "-q", "main")
    _archive_commit(clone)
    _git(clone, "push", "-q", "origin", "main")
    _git(clone, "checkout", "-q", "-B", "feat2", "origin/main")
    a = clone / "work" / "archive" / "graph-A.json"
    d = json.loads(a.read_text())
    d["tasks"][1]["tier"] = "T3"
    a.write_text(json.dumps(d))
    r = _g(clone, "check", "--base", "origin/main")
    assert r.returncode == 1 and "A-02: protected field 'tier' changed" in r.stdout


def test_stale_branch_before_main_archived(clone: Path) -> None:
    """Branch cut before main archived A: A's tasks are still in its graph.json; not a deletion, no error."""
    _git(clone, "checkout", "-q", "main")
    _archive_commit(clone)
    _git(clone, "push", "-q", "origin", "main")
    _git(clone, "checkout", "-q", "feat")
    (clone / "README").write_text("x\n")
    _git(clone, "add", "README")
    _git(clone, "commit", "-qm", "unrelated")
    _git(clone, "fetch", "-q", "origin")
    r = _g(clone, "check", "--base", "origin/main")
    assert r.returncode == 0, r.stdout


def test_claim_status_done_archived(clone: Path) -> None:
    _git(clone, "checkout", "-q", "main")
    _archive_commit(clone)
    _git(clone, "push", "-q", "origin", "main")
    before = _git(clone, "ls-remote", "origin", "main")
    r = _g(clone, "claim", "A-01", "--agent", "x")
    assert r.returncode == 3, r.stdout
    assert (
        "ERROR claim: A-01 is archived (done in milestone A)" in r.stdout
        and "hint: archived tasks are done" in r.stdout
    )
    r = _g(clone, "status", "A-02", "todo")
    assert r.returncode == 3 and "ERROR status: A-02 is archived" in r.stdout and "hint: reopening" in r.stdout
    r = _g(clone, "done", "A-02", "--pr", "1")
    assert r.returncode == 0 and "A-02 already done (archived)" in r.stdout
    assert _git(clone, "ls-remote", "origin", "main") == before  # nothing pushed
    r = _g(clone, "claim", "B-01", "--agent", "x")  # deps only in main's archive: ready
    assert r.returncode == 0, r.stdout
