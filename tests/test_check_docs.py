from pathlib import Path

import pytest

from harness import docs_check


def make_repo(tmp_path: Path, agents_lines: int, doc: str) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "AGENTS.md").write_text("x\n" * agents_lines)
    (tmp_path / "docs" / "A.md").write_text(doc)
    (tmp_path / "docs" / "B.md").write_text("# B\n")


def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(docs_check, "ROOT", tmp_path)
    return docs_check.check()[1]


def test_clean_repo_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_repo(tmp_path, 120, "[ok](B.md) [up](../AGENTS.md#x) [web](https://x.y) [a](#top)\n")
    assert run(tmp_path, monkeypatch) == []


def test_agents_too_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_repo(tmp_path, 121, "")
    errs = run(tmp_path, monkeypatch)
    assert len(errs) == 1 and "AGENTS.md: 121 lines" in errs[0]


def test_broken_link_reported_but_code_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_repo(tmp_path, 10, "[bad](missing.md)\n`[code](nope.md)`\n```\n[fenced](nope.md)\n```\n")
    errs = run(tmp_path, monkeypatch)
    assert errs == ["ERROR docs/A.md:1: broken link 'missing.md' (fix the path or remove the link)"]
