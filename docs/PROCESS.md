# Process

**You set intent and own the risk. Agents build. The repo is the memory. Checks an agent cannot edit decide.**

## One task
```
plan ──► start ──► build ──► verify ──► finish ──► review ──► merge ──► done
(you      claim     on its    gate +     PR with    by lane    by lane   sync marks it
approve)  on main   branch    task proof evidence
```

| Step | What makes it hold |
|---|---|
| **Plan** | A planner writes tasks with observable acceptance and `verify` commands. They change only in a PR labelled `plan`, which needs your `director-approved` label. |
| **Claim** | One commit on main. If two agents race, one push is rejected. |
| **Build** | How is the builder's decision. T0 and T1 agree on an approach first (`work/contracts/`). |
| **Verify** | Commands come from main's graph, not the branch. The result counts for one commit only. |
| **Finish** | Refuses without passing evidence, or for T0 and T1 without an approved contract. Writes the PR: what, proof, risk, how to revert. |
| **CI** | `ci` runs the task's `verify` and the gate as the base commit defines them. `pr-guards` runs no PR code: it fails if the task graph changed, or if the lane is `director` and the PR lacks the label `director-approved`. A new push takes that label off again. |
| **Review** | A fresh context that never saw the build. Only Important findings block. Three rounds at most. |
| **Merge** | The lane, computed from the diff. |

## The loop
`harness loop start` makes this happen by itself. Each pass is plain bash and `gh`, with no model involved, and takes every
open PR one step further:

| It finds | It does |
|---|---|
| a ready task and a free slot | starts a builder in its own worktree |
| a contract or a PR without a verdict | starts a reviewer in another |
| `CHANGES`, red CI, a merge conflict | gives it to a builder or fixer; after the round limit, to you |
| an approved PR in a lane it may merge | merges it and marks the task done (once `automerge_enabled` is on). In lane `director` that takes your label `director-approved` on the current version; T0 tasks and the rules `money-path` and `irreversible` you always merge yourself |
| a `director` PR, a `needs-human` task | leaves it for you: `harness status` or the dashboard |
| red main | stops merging and starts one fixer |
| a builder that died | saves its commits and starts another |

Without the loop the same steps exist, and someone has to take each: you, or an agent you ask. That is how to work where
the loop cannot run, and for a task you want to build together with an agent.

## Risk
**Tier** is a property of the task: what does a mistake cost?

| Tier | Meaning | Before code | Approval |
|---|---|---|---|
| T0 | cannot be undone: money, data loss, security, deploys | contract, approved by a reviewer and you | reviewer + you |
| T1 | wrong results nobody notices | contract, approved by a reviewer | reviewer, whatever the lane |
| T2 | ordinary code | nothing | by lane |
| T3 | docs, prompts | nothing | by lane |

**Lane** is a property of the diff (`config/merge_policy.toml`): `auto` needs green CI, `agent` also a reviewer, `director`
also you. The strictest file wins. Deleting tests, touching the checks, or a T0 task means `director`. List your
irreversible paths there on day one; nothing can guess them for you. A branch that belongs to no task is never `auto`.

**What this cannot stop.**
- The `ci` job executes the PR's code, so code written to deceive can fake its own result. A reviewer stands against
  that; in the `auto` lane nothing does.
- GitHub runs the workflow file as the PR has it, so a PR can rewrite `pr-guards` itself. Only a rule outside the PR helps:
  a ruleset that restricts `.github/`, or a required code-owner review.
- The `agent` lane's reviewer is enforced by the loop and by `land`, not by CI.
- Contract approval is text in a file. Nothing checks who wrote it, or that the contract stayed the same afterwards.
- Anyone holding your GitHub token can add labels.

The process protects against mistakes and shortcuts, not against an attacker.

## Guarding main
CI only advises until GitHub enforces it. In the repo's rules for the main branch: require a PR, require the `ci` and
`pr-guards` jobs by name, and require branches to be up to date.

There is one catch. Claims and status changes are small `chore(graph): ...` commits pushed straight to main, so a
strict rule blocks them. Pick one:
- **You work alone or trust the token (simplest):** give your account a bypass in the ruleset. Agents that use your login
  get it too, so this protects against accidents and not against intent.
- **Agents have their own account:** put the bypass on that account only for `work/graph.json`-style pushes if your plan
  supports path rules; otherwise let a small bot make graph commits.
- **Private repo on a free plan:** GitHub offers no rules. The next best thing is a CI job on main that fails when it
  receives anything except a squash merge or a graph commit.

`harness doctor` tells you which state you are in.

## Keeping it small
A rule in this harness is a guess about what a model gets wrong. Guesses expire.
- `harness report "..."` collects what gets in the way. Unattended agents have nobody else to tell.
- `harness stats` shows reverts per 100 changes and review rounds. Remove one step, watch a month, put it back if reverts rise.
- After a model upgrade, do that on purpose. Ask of every step: when did it last catch something?
- A mistake that happens twice becomes a test or lint rule. A line in a prompt is the last resort.
