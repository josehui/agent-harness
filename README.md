# agent-harness

An engineering process for repos that agents build and you steer. You plan and approve; a loop starts builders and
reviewers, sends back what fails, and merges what your rules allow. The repo is the memory. Works for a new repo or one
you already have, with Claude Code, Codex, OpenCode, omp, or any CLI that takes a prompt.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh                # only if you do not have uv
uv tool install git+https://github.com/josehui/agent-harness   # the `harness` command
harness install-skill                # optional: teaches Claude Code, OpenCode, Codex and omp to use it
```

## New project
```bash
harness init ~/src/acme && cd ~/src/acme
harness setup                        # installs what is missing, picks your agent, checks that it answers
git commit -am "chore: choose agent"
gh repo create acme --private --source . --push
```
Then tell an agent: *"Follow `scripts/harness prompt initializer`. This project is ..."*. It sets up the environment,
the checks and a first milestone. When you have approved the plan: `harness loop start`.

## Existing project
```bash
cd ~/src/thing && harness init .     # adds files, overwrites none, finds your test command
harness setup
git add -A && git commit -m "chore: add agent harness" && git push
harness doctor                       # what is still missing for unattended work
harness loop start                   # when you are happy with the checks and have a task or two
```

## The loop
Every 5 minutes, one pass: merge what is approved, send review findings and red CI back to an agent, start reviewers, start
builders on ready tasks. It is a script, not an agent, so it cannot be talked out of a rule.

```bash
harness loop start | stop | status   # from cron, in its own clone; `harness loop run` needs no cron
```
- It starts agents on **your account and quota**, and they run commands as you **without asking**. Use a machine or user
  with nothing private on it.
- Automatic merging starts **off**: the loop builds and reviews, you merge. Turn on `automerge_enabled` in
  `config/merge_policy.toml` when you agree with its verdicts.
- It needs Linux (or WSL), GitHub and a branch called `main`. Elsewhere, work through the steps below by hand.
- [Paseo](https://paseo.sh) is optional: `harness setup --runner paseo` runs the agents there, so you can watch and
  answer them from its app and spread them over several machines.

## Every day
```bash
harness status                       # CI, work in flight, what waits for you, what is ready
harness add "CSV export" --accept "a file with one row per order downloads" --verify "npm run e2e -- export"
# what the loop has its agents do; do it yourself for a task you want to build in your own session:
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

## Read more
- [Getting started slides](docs/slides/onboarding.pdf): a walkthrough for new users (source: `docs/slides/onboarding.html`)
- [docs/PROCESS.md](docs/PROCESS.md): how the process works, and guarding `main`
- [docs/RESEARCH.md](docs/RESEARCH.md): what the labs published in 2026 and what changed here because of it
- [docs/REFERENCE.md](docs/REFERENCE.md): configuration, the loop, other agents, the dashboard

Develop: `uv sync && bash scripts/check.sh`. `evals/run.py -h` measures a builder prompt on finished tasks from this repo.

License: [MIT](LICENSE).
