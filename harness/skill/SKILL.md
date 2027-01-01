---
name: harness
description: Use to set up a new project for agent work, add the harness to an existing repo, or pick up, continue, verify, hand over, review or plan a task in a repo that has a .harness.toml. Triggers include "bootstrap a new repo", "start a new project", "pick up the next task", "continue task X", "what's next", "plan this milestone", "review this task".
---

# Harness

A repo with the harness holds a graph of small tasks, the commands that prove each one, and a policy for who has to
approve what. The `harness` command drives it; inside a repo, `scripts/harness` is the same tool pinned to that repo.
`harness help` lists everything.

## New project
1. Agree with the user on what it is for and what the first useful version does.
2. `harness init ~/src/<name>` creates the repo and its first commit. Then `harness setup` in it installs what
   is missing and picks the agent CLI; show the user what it would install before you add `--yes`.
3. In the repo, follow `scripts/harness prompt initializer`. It ends with a first milestone.
4. Creating a GitHub repo is the user's call: `gh repo create <name> --private --source . --push`.
5. Offer `harness loop start` once the plan is approved. It starts agents unattended on the user's quota, so it needs
   their explicit yes; `harness loop status` shows what it does.

## Existing repo
`harness init <path>` adds files and overwrites none; it detects the test command. Review `git status` with the user,
commit to the main branch, then `harness setup`, `scripts/harness doctor` and the initializer prompt for the gaps.

## Pick up work
If the loop is on (`harness loop status`), it builds ready tasks by itself: add or plan tasks and leave them to it, unless the
user wants one built in this session.
- `scripts/harness status`, then `scripts/harness start [ID]`; add `--resume` for a task someone already claimed.
- Follow `scripts/harness prompt builder`.
- The user describes something that is not in the graph: write it as a task first, because the task is what the
  reviewer checks against. `scripts/harness add "<title>" --accept "<observable result>" --verify "<command>" --why "<reason>"`.
  For a GitHub issue, read it with `gh issue view` and do the same. For more than about three tasks, use the planner prompt.

## Hand over and review
- `scripts/harness finish --note "..."` verifies, pushes and opens the PR, or marks the task in_review without GitHub.
- It prints the lane. For `agent` and `director`, give `scripts/harness prompt reviewer` plus the task id to a subagent
  or new session with a fresh context, and pass it nothing about how the work was done. Fix what it finds, at most three rounds.
- Merging is the user's decision, or the policy's. Without GitHub: `scripts/harness land <ID> --approved-by <who>`, naming
  whoever really approved it.

## Something is off
`scripts/harness report "<what broke>"` records a problem with the harness or environment. Report it even if you
found a way around it.
