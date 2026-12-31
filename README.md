# agent-harness

An engineering process for repos that agents build and you steer. The repo is the memory. Works for a new repo or
one you already have. Standard-library Python 3.11+ and bash.

```bash
uv tool install git+https://github.com/josehui/agent-harness   # the `harness` command
harness install-skill                # optional: teaches Claude Code, OpenCode, Codex and omp to use it
```

## New project
```bash
harness init ~/src/acme && cd ~/src/acme
```
Then tell an agent: *"Follow `scripts/harness prompt initializer`. This project is ..."*. It sets up the environment,
the checks and a first milestone.

## Existing project
```bash
cd ~/src/thing && harness init .     # adds files, overwrites none, finds your test command
git add -A && git commit -m "chore: add agent harness"
scripts/harness doctor               # what is still missing for unattended work
```

## Every day
```bash
harness status                       # CI, work in flight, what waits for you, what is ready
harness add "CSV export" --accept "a file with one row per order downloads" --verify "npm run e2e -- export"
harness start                        # claim a task, create the branch, print what done means
harness verify                       # the gate + the task's own proof, recorded for this commit
harness finish --note "why"          # needs passing proof; pushes, opens the PR
```
Or give an agent one line: *"Pick up the next task"* (with the skill), or *"Follow `scripts/harness prompt builder`"*.

Without GitHub, `harness land M0-01 --approved-by you` replaces the PR: it applies the branch to main, runs every check
on the result, and commits only if they pass.

## What goes into a repo
| Path | What |
|---|---|
| `work/graph.json` | tasks: what must be true, the commands that prove it, risk tier, dependencies |
| `config/merge_policy.toml` | who has to approve which paths (`auto`, `agent`, `director`) |
| `REVIEW.md`, `AGENTS.md` | what failure means here; what an agent cannot see in the code |
| `scripts/check.sh`, `scripts/init.sh` | the gate; fresh clone to working build |
| `.github/workflows/harness.yml` | CI, which judges a PR with the base branch's rules, tasks and tool |
| `harness/` | a pinned copy of this tool; `harness upgrade` refreshes it |

`harness init --fleet` (or `harness upgrade --fleet` later) adds the Paseo loop that starts builders and reviewers and
merges by policy, plus the dashboard. Start without it.

## Read more
- [Getting started slides](docs/slides/onboarding.pdf): a walkthrough for new users (source: `docs/slides/onboarding.html`)
- [docs/PROCESS.md](docs/PROCESS.md): how the process works, and guarding `main`
- [docs/RESEARCH.md](docs/RESEARCH.md): what the labs published in 2026 and what changed here because of it
- [docs/REFERENCE.md](docs/REFERENCE.md): configuration and the fleet

Develop: `uv sync && bash scripts/check.sh`.

License: [MIT](LICENSE).
