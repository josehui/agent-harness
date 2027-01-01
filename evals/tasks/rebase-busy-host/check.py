"""Independent check: what ends up on the remote and with the (fake) agents, whatever the log says."""

import pytest
from test_rebase import branch_off, commit, git, repo, run  # noqa: F401

NOT_FINISHED = "check:\n\t@echo 'check NOT FINISHED: tests NOT run'; exit 75\n"
PASSES = "check:\n\t@echo check ok\n"
FAILS = "check:\n\t@echo 'check FAILED: 1/6 steps failed'; exit 1\n"


def head(work, branch="t/X-01-a"):
    git(work, "fetch", "-q", "origin")
    return git(work, "rev-parse", f"origin/{branch}").strip()


def prepare(work, makefile, clean=True):
    commit(work, "Makefile", makefile, "check")
    git(work, "push", "-q", "origin", "main")
    branch_off(work, "t/X-01-a", "b.txt" if clean else "a.txt", "line1\nbranch\nline3\n")
    main_moves(work, "c.txt" if clean else "a.txt")
    return head(work)


def main_moves(work, path):
    commit(work, path, f"line1\n{path} on main\nline3\n", "main moves")
    git(work, "push", "-q", "origin", "main")


def on_main(work):
    return (
        git(work, "merge-base", "origin/main", "origin/t/X-01-a").strip()
        == git(work, "rev-parse", "origin/main").strip()
    )


@pytest.mark.parametrize("makefile", [NOT_FINISHED, PASSES])
def test_pushed_once_per_main_commit(repo, makefile):  # noqa: F811
    work, env = repo
    old = prepare(work, makefile)
    out, calls = run(work, env, "t/X-01-a")
    assert head(work) != old and on_main(work), out
    assert "PASEO run" not in calls and "PASEO send" not in calls
    git(work, "push", "-q", "-f", "origin", f"{old}:refs/heads/t/X-01-a")
    out, calls = run(work, env, "t/X-01-a")
    assert head(work) == old and "PASEO run" not in calls and "PASEO send" not in calls, out
    main_moves(work, "d.txt")
    out, _ = run(work, env, "t/X-01-a")
    assert head(work) != old and on_main(work), out


@pytest.mark.parametrize(("makefile", "clean"), [(FAILS, True), (NOT_FINISHED, False)])
def test_the_rest_goes_to_a_fixer(repo, makefile, clean):  # noqa: F811
    work, env = repo
    old = prepare(work, makefile, clean)
    out, calls = run(work, env, "t/X-01-a")
    assert head(work) == old and calls.count("PASEO run") == 1, out
