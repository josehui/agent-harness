# agent-harness

The tool that sets up and runs an agent-built, human-steered repo. It is copied into other repos as `harness/`, so
whatever lands here ends up judging other people's changes.

What you cannot see in the code:
- **The loop talks to agents through one command line**, that of `paseo`. `harness/runner.py` answers the same arguments
  without Paseo. A new option in a launcher has to work in both.
- **Standard library only**, because a repo's pinned copy runs before anything is installed there.
- **Two checkouts in CI.** The base branch's copy runs inside the PR's checkout. `graph.ROOT` is where the code lives,
  `verify.work_root()` is where the change lives. Mixing them up lets a PR judge itself.
- **`mutate_main` is the only way to write graph state.** It never touches the caller's branch or files.
- Tests drive the real CLI in throwaway repos with fake `gh` and `paseo`. Nothing in the suite may reach the network.
- **This repo is public.** Nothing about the projects that use it goes in here: no names, PR numbers, outages, hosts,
  paths or people, in files, commits, PR texts or comments. Describe the problem in general terms.
- `skills/launch-and-watch` is for a machine that runs Paseo; `harness/skill/SKILL.md` ships with the tool.

<!-- harness:begin -->
## How work happens here
The repo is the only memory between sessions. Work is a graph of small tasks; each one says how to prove it is done.

| Need | Command |
|---|---|
| Where things stand | `scripts/harness status` |
| Take a task (or continue one) | `scripts/harness start [ID]` (`--resume`) |
| The gate | `bash scripts/check.sh` |
| Prove it | `scripts/harness verify` |
| Hand it over | `scripts/harness finish --note "what changed and why"` |
| Stuck: needs a decision, secret or money | `scripts/harness graph status <ID> needs-human --reason "question + your recommendation"` |
| The harness or environment is broken | `scripts/harness report "..."` |

- Whoever wrote a change does not approve it. A reviewer starts from a fresh context: `scripts/harness prompt reviewer`.
- `acceptance`, `verify`, `tier` and `deps` in `work/graph.json` change only in a PR labelled `plan`, because they
  define done; status is written to main by the commands above, never on your branch. Read the graph through `scripts/harness graph show <ID>`; the file is too big to be useful raw.
- `config/merge_policy.toml` decides who must approve; `scripts/harness explain` prints it. CI reads it from the
  base branch, so editing the rules in your own PR has no effect on that PR.
- A new dependency or a choice that is hard to reverse gets a short note in `docs/decisions/` (context, decision,
  consequences), so the next session does not reopen it.
<!-- harness:end -->
