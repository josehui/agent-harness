# Reference

`harness help` lists commands; each takes `-h`. The installed `harness` runs a repo's own pinned copy for everything
except `init`, `upgrade` and `install-skill`, so your version and CI's never disagree.

## `.harness.toml`
| Key | Default | Meaning |
|---|---|---|
| `project.name` | directory name | titles, state directory `~/.<name>/`, cron tags |
| `project.main_branch` | detected | the fleet needs `main` |
| `project.task_id_regex` | `^t/([A-Z][A-Z0-9]*-[0-9A-Za-z]+)` | branch name to task id |
| `project.graph_file` | `work/graph.json` | |
| `check.cmd` | detected | the gate |
| `check.ci_cmd` | `CI=true <cmd>` | the gate as CI runs it |
| `check.pre_push_cmd` | `check.cmd` | what the fleet tells a fixer to pass before each push; set it when CI on a PR runs less than the full gate |
| `check.workflow` | `harness.yml` | workflow whose job `ci` means green or red |
| `demo.cmd` | empty | optional end-to-end demo |
| `prompts.dir` | `agents/prompts` | `<role>.md` here replaces a built-in prompt |
| `policy.file` | `config/merge_policy.toml` | |
| `loop.relay_retry_minutes` | `60` | a relayed CHANGES with no new commit and no running agent is relayed once more after this long; after as long again the PR becomes `needs-human` |
| `loop.stall_minutes` | `120` | main not green, or a green and approved PR unmerged, for this long: one entry per cause in "Needs you", sent once |
| `project.paseo_root`, `project.timezone`, `agents.*`, `dashboard.*` | see `harness/config.py` | fleet |

`HARNESS_CONFIG=<file>` points elsewhere. Unknown keys warn, wrong types fail.

## `config/merge_policy.toml`
`[[rule]]` maps path globs to a lane; `[default]` covers the rest; the strictest match wins. `[size]`, `[guards]` and
labels can only make a PR stricter, except `fast-lane`, which you apply to skip the reviewer on an `agent` PR.
`task_tier_agent` and `no_task_lane` under `[guards]` set a minimum. `harness explain` prints the rules,
`harness classify --branch <name>` applies them to the current commit.

## Tasks
`id`, `milestone`, `title`, `tier` (T0 to T3), `deps`, `acceptance`, `verify`, `touches`, `notes`; status is `todo`,
`claimed`, `in_review`, `done`, `blocked` or `needs-human`. A `verify` entry starting with `manual:` is listed for the
reviewer and not run. `harness graph archive <M> --apply` moves a finished milestone out of the file.

## Upgrading a repo
`uv tool install --reinstall <this repo>`, then `harness upgrade` in the project. It replaces `harness/`, the harness
scripts and the marked section of AGENTS.md. It leaves your config, prompts, workflow, REVIEW.md and gate alone, and lists
templates you lack. Do not edit `harness/` inside a project: the next upgrade replaces it. Change it here.

## Fleet
Needs `paseo`, `gh`, `jq`, `flock`, a GitHub remote and cron. After `--fleet`:
1. Set `project.paseo_root` and the `[agents]` providers.
2. `scripts/agents/dispatch.sh --dry-run`, then `scripts/agents/merge_loop.sh --install` for the cron entry.
3. `automerge_enabled` starts as `false`: the loop reviews and reports, you merge. Turn it on when you agree with its verdicts.

Pause without a commit: `touch ~/.<name>/state/pause-dispatch` or `pause-automerge`; remove the file to resume.
The dashboard is described in [DASHBOARD.md](DASHBOARD.md).
