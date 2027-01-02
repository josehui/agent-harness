# Reference

`harness help` lists commands; each takes `-h`. The installed `harness` runs a repo's own pinned copy for everything
except `init`, `upgrade` and `install-skill`, so your version and CI's never disagree.

## `.harness.toml`
| Key | Default | Meaning |
|---|---|---|
| `project.name` | directory name | titles, state directory `~/.<name>/`, cron tags |
| `project.main_branch` | detected | the loop needs `main` |
| `project.task_id_regex` | `^t/([A-Z][A-Z0-9]*-[0-9A-Za-z]+)` | branch name to task id |
| `project.graph_file` | `work/graph.json` | |
| `check.cmd` | detected | the gate |
| `check.ci_cmd` | `CI=true <cmd>` | the gate as CI runs it |
| `check.pre_push_cmd` | `check.cmd` | what the loop tells a fixer to pass before each push; set it when CI on a PR runs less than the full gate |
| `check.workflow` | `harness.yml` | workflow whose job `ci` means green or red |
| `demo.cmd` | empty | optional end-to-end demo |
| `prompts.dir` | `agents/prompts` | `<role>.md` here replaces a built-in prompt |
| `policy.file` | `config/merge_policy.toml` | |
| `loop.relay_retry_minutes` | `60` | a relayed CHANGES with no new commit and no running agent is relayed once more after this long; after as long again the PR becomes `needs-human` |
| `loop.stall_minutes` | `120` | main not green, or a green and approved PR unmerged, for this long: one entry per cause in "Needs you", sent once |
| `loop.shared_files` | `[]` | paths or globs (`docs/**`) many tasks add a line to; they never hold a task back, see [The loop](#the-loop) |
| `loop.overlap_wait_minutes` | `30` | a task held back only by overlap starts anyway after this long with a builder slot free; `0` = never |
| `agents.runner` | `auto` | who runs the agents: `local` (built in), `paseo`, or `auto`: Paseo when `project.paseo_root` is set |
| `agents.commands` | | table of agent CLIs for the built-in runner, see below |
| `agents.timeout_minutes` | `240` | the built-in runner stops an agent after this; `0` = never |
| `project.paseo_root` | | the checkout registered in Paseo |
| `project.timezone`, `agents.*`, `dashboard.*` | see `harness/config.py` | loop and dashboard |

`HARNESS_CONFIG=<file>` points elsewhere. Unknown keys warn, wrong types fail.

## `config/merge_policy.toml`
`[[rule]]` maps path globs to a lane; `[default]` covers the rest; the strictest match wins. `[size]`, `[guards]` and
labels can only make a PR stricter, except `fast-lane`, which you apply to skip the reviewer on an `agent` PR.
`harness setup` and `harness loop start` create the labels the process uses on GitHub; `harness doctor` lists missing ones.
`task_tier_agent` and `no_task_lane` under `[guards]` set a minimum. `harness explain` prints the rules,
`harness classify --branch <name>` applies them to the current commit.

## Tasks
`id`, `milestone`, `title`, `tier` (T0 to T3), `deps`, `acceptance`, `verify`, `touches`, `notes`; status is `todo`,
`claimed`, `in_review`, `done`, `blocked` or `needs-human`. A `verify` entry starting with `manual:` is listed for the
reviewer and not run. `harness graph archive <M> --apply` moves a finished milestone out of the file.

"Needs you" on the dashboard and the Director inbox show the newest note of a `blocked` or `needs-human` task, that is the
last `graph status --reason`. How it starts decides where it goes:

| Newest note | Shown as |
|---|---|
| `parked: <until what>` | not in "Needs you" and not sent; listed with the reason under "Parked (n)" |
| has `Director: <what to do>` | "Do <task>", with what follows `Director: ` first |
| `Director <yyyy-mm-dd>: <decision>` | parked too: it is decided. A note that only mentions an earlier decision is not |
| anything else | "Answer <task>" and the note |

```bash
scripts/harness graph status M1-04 blocked --reason "parked: until M1-02 has run for a week"
```
A parked task stays parked until a newer `--reason`, whatever its status; nothing sets it back to `todo` on that date.

## Upgrading a repo
`uv tool install --reinstall <this repo>`, then `harness upgrade` in the project. It replaces `harness/`, the harness
scripts and the marked section of AGENTS.md. It leaves your config, prompts, workflow, REVIEW.md and gate alone, and lists
templates you lack. Do not edit `harness/` inside a project: the next upgrade replaces it. Change it here.

## The loop
`harness loop start | stop | status | once | run`. It works in its own clone, `~/.<name>/loop/`, which follows main, so your
checkout is never touched; settings count once they are on main. Slots, tiers, merge hours and `automerge_enabled` are in
`config/merge_policy.toml`. Log: `~/.<name>/logs/merge_loop.log`.

The loop acts only on PRs and PR comments by the GitHub account it runs as. A verdict or `CHANGES:` by anyone else,
collaborators included, is ignored, so on a public repo a stranger cannot approve a PR or instruct an agent.

The loop starts tasks of the tiers in `auto_dispatch_tiers` (T1 to T3) by itself. A task of another tier is listed in "Needs
you" once its deps are done, and waits for you: `scripts/agents/dispatch.sh --task <ID>`.

**Overlap.** Two tasks that touch the same files do not run at once. A task being built holds everything in its `touches`;
one in review holds only the files its open PR changes. `loop.shared_files` hold nothing: a conflict there is small, and the
conflict fixer solves it. What is held, and by whom, is in the log and on the dashboard (`9 tasks held by overlap: 8 by
M1-02`). When a slot stays free, the held task with the fewest shared paths starts after `loop.overlap_wait_minutes`, one per
pass, and the log names what it overlaps with.

Pause without a commit: `touch ~/.<name>/state/pause-dispatch` or `pause-automerge`; remove the file to resume.

Cron does not read your shell profile. An agent that logs in with an environment variable (`ANTHROPIC_API_KEY`) needs it in
the crontab, or use `harness loop run` from a shell that has it.

## Agents
`builder_provider`, `reviewer_provider` and `planner_provider` in `config/merge_policy.toml` are `"<agent>"` or
`"<agent>/<model>"`. Known: `claude`, `codex`, `opencode`, `omp`. Any other CLI, or other flags for these, in `.harness.toml`:

```toml
[agents.commands]
mycli = "mycli --yes --model {model} {prompt}"
```
`{prompt}` is required. `{model}` and `{effort}` are optional; when empty, the word and the flag before it are left out. The
command has to finish by itself and must not ask for permission.

**Built-in runner.** One background process and one git worktree per agent, in `~/.<name>/agents/`, with the output in
`<id>.log`. It takes no messages: when a review comes back, a new agent continues on the branch.
**Paseo.** `harness setup --runner paseo`. Sessions stay open for messages, questions for you arrive in one "Director inbox"
chat, and `[[agents.host]]` in the merge policy spreads agents over machines. In a public repo, put those tables in a file
outside git instead, as `[[host]]`, and name it: `hosts_file = "~/.<name>/hosts.toml"` under `[agents]`.

**Another machine for agents (Linux or a Mac).** It needs Tailscale and a checkout of the repo that follows `main`; a Mac also
needs [Homebrew](https://brew.sh). In that checkout: `bash harness/agents/host_setup.sh --name <host>` (options: top of the
file). It installs the tools and the repo's agents, sets up Paseo and the cleanup of finished worktrees, and prints the host
table to add. Run the repo's gate there before you add it. The loop itself still needs Linux. On a Mac:
- Agents get Homebrew's bash, GNU tools and Python first in `PATH`, from `~/.config/harness-host.env`; your own terminals keep
  the macOS ones. Load that file to work as an agent does, e.g. before you run the gate.
- launchd runs the daemon (`harness.paseo`, shared by all projects) and the cleanup (`harness.reap.<name>`) while you are
  logged in. Restart: `launchctl kickstart -k gui/$UID/harness.paseo`; it ends the agents running there.
- It does not sleep on mains power while the daemon runs; a closed lid still puts it to sleep.

The dashboard (`harness dash`) is described in [DASHBOARD.md](DASHBOARD.md).
