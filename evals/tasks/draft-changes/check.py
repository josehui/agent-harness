"""Independent check: what reaches the (fake) agents and GitHub, whatever the log says."""

import json

import pytest
from test_loop_waste import director_pr, gh, gh_read, repo, run  # noqa: F401

CHANGES = {"id": "c9", "body": "CHANGES: 1 important\n\nthe frobnicator leaks", "createdAt": "2026-01-14T12:00:00Z"}
APPROVE = {"id": "c8", "body": "APPROVE", "createdAt": "2026-01-14T12:00:00Z"}


def launched(calls: str) -> tuple[int, int]:
    return calls.count("PASEO run"), calls.count("PASEO send")


@pytest.mark.parametrize("mergeable", ["MERGEABLE", "CONFLICTING"])
@pytest.mark.parametrize(("builder", "want"), [(None, (1, 0)), ("idle", (0, 1)), ("running", (0, 0))])
def test_changes_on_a_draft(repo, builder, want, mergeable):  # noqa: F811
    work, env = repo
    director_pr(work, env, [CHANGES], "green", isDraft=True, mergeable=mergeable)
    if builder:
        env["FAKE_LABEL_LS"] = json.dumps([{"id": "b1", "status": builder, "name": "demo: X-02 builder"}])
    _, out, calls = run(work, env, "automerge.sh")
    assert launched(calls) == want, out
    assert ("frobnicator leaks" in calls) == (want != (0, 0))
    actions = gh_read(env, "actions")
    assert "pr merge" not in actions and "update-branch" not in actions


def test_relayed_once(repo):  # noqa: F811
    work, env = repo
    director_pr(work, env, [CHANGES], "green", isDraft=True)
    _, _, calls = run(work, env, "automerge.sh")
    assert launched(calls) == (1, 0)
    marker = {"id": "c10", "body": "<!-- demo:fix-dispatched c9 -->", "createdAt": "2026-01-14T12:05:00Z"}
    gh(env, "pr_view.json", json.loads(gh_read(env, "pr_view.json")) | {"comments": [CHANGES, marker]})
    _, out, calls = run(work, env, "automerge.sh")
    assert launched(calls) == (0, 0), out


@pytest.mark.parametrize(
    ("ci", "comments"),
    [
        ("pending", [CHANGES]),
        ("green", []),
        ("green", [APPROVE]),
        ("green", [CHANGES | {"createdAt": "2026-01-14T09:00:00Z"}]),  # older than the last commit
    ],
)
def test_other_drafts_wait(repo, ci, comments):  # noqa: F811
    work, env = repo
    director_pr(work, env, comments, ci, isDraft=True)
    _, out, calls = run(work, env, "automerge.sh")
    assert launched(calls) == (0, 0) and "pr merge" not in gh_read(env, "actions"), out
