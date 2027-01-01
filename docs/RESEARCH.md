# Research: agent harness practice, 2026

Read on 2026-12-27. "Changed" means it differs from the 2025-style process this harness started from.

## The short version
1. **Take structure away as models improve, keep the checks.** The 2025 advice (rituals, step lists, a contract per task,
   shouted rules) now costs money and quality. What still pays: clear done criteria, a real environment, end-to-end
   proof, and rules a change cannot edit.
2. **Nobody agrees that more reviewers help.** One fresh reviewer, on risky changes, preferably another model family.
3. **Judge the process by outcomes** (reverts, incidents, rounds), not by how thorough it feels.

## Findings and decisions
| Finding | Source | Decision here |
|---|---|---|
| "Double-check" rituals raised cost 23% and a reviewer on every step 89%, with no gain in accuracy | [Anthropic, Dec 2026][unhobble] | **Changed.** No full check at session start; one verification at the end |
| Fixed steps and shouted rules over-constrain; give goal, reason and done criteria | [Anthropic, Dec][unhobble], [Jul][context] | **Changed.** All role prompts rewritten; `doctor` flags shouting |
| The per-chunk contract and evaluator stopped paying off with Opus 4.6; keep them where the task is past what the model does reliably alone | [Anthropic, Mar][longrun] | **Changed.** Contracts only for T0 and T1 (before: one for every task) |
| AGENTS.md: only what the code cannot show. A map, not a manual | [Anthropic, Dec][rethink], [OpenAI, Feb][openai] | **Changed.** Small generated section; folder tours discouraged; size checked |
| A change must not edit the check that judges it; read REVIEW.md from the base branch | [Anthropic, Nov][verify] | **Changed.** CI runs the task's `verify`, the policy and the tool itself from the base branch. Before, only the lanes did this |
| Evidence counts for one commit | [Anthropic, Nov][verify], [Oct][review] | **Changed.** `verify` stores commit + result; `finish` needs a match |
| Agents marked work done without running it; make that structurally impossible | [Anthropic, demo repo][cwc] | **Changed.** `finish` refuses without passing evidence |
| Prefer end-to-end, property and old-versus-new tests | [Anthropic, Nov][verify] | In the planner prompt |
| 27 of 37 builds that passed the agent's own tests failed a hidden answer key. Asked to check edge cases, agents claimed 8x more than they did | [Google Cloud, Dec][google] | **Changed.** The planner writes `verify`; the reviewer breaks the key line to see a test fail |
| Same-model second reviewers rubber-stamp; mixing model families helped | [Google Cloud, Dec][google] | One reviewer. The loop's template suggests a different model |
| Independent review: 0.71 against 0.66 correctness, for 2.5x the cost (7 tasks, so weak evidence) | [Warp, Dec][warp] | Review follows risk; the `auto` lane skips it |
| One PR went through 50+ rounds. Fix: cap at three, review only the new diff, tag severity, name the class of bug | [Anthropic, Oct][review] | **Changed.** All four in the reviewer prompt. Before: five rounds |
| Risk comes from the change, not the author. Simple descriptions beat a complex decision tree | [Anthropic, Dec][prs] | Kept: lanes from the diff |
| Merge queue: re-check with the change applied to main | [Anthropic, Oct][review] | **New.** `land` does this in a throwaway worktree, without GitHub |
| Reverts per 1,000 changes fell two thirds while volume grew 7x, because outcomes tuned the policy daily | [Anthropic, Dec][prs] | **New.** `harness stats` |
| A broken environment shows up as slightly worse work, not as an error | [Cursor, Jun][cursor] | **New.** Initializer's first job; `init.sh` proven in a fresh clone; CI runs it |
| Let unattended agents report broken tools and missing access | [Anthropic][unhobble], [Cursor][cursor] | **New.** `harness report` |
| Deny rules for what cannot be undone; the rest can be judgment | [Anthropic, Dec][rethink] | **New.** `.claude/settings.json` template |
| Durable state in the repo: goal, plan with checks, decisions, status | [OpenAI][codexlong] | Kept: graph, decisions, PRs. **Changed:** no progress note when a PR says it already |
| Rules enforced by linters whose errors say how to fix them; regular cleanup | [OpenAI, Feb][openai] | Kept: errors carry a hint; gardener role |
| Shared state and general tools beat prescribed coordination | [Anthropic, Dec][unhobble] | Kept: a graph in git and a CLI, no agent-to-agent protocol |

## Considered, not built
- **Mutation testing in CI.** Google saw 14% fewer test gaps. The tools are language-specific; the reviewer does a manual
  version. Add it per project for T0 code.
- **Observe-before-enforce modes for gates.** Right for a team. Alone, you notice a bad gate the same day.
- **Sandbox and network limits.** The strongest protection for unattended work, but it belongs to the machine and not the
  repo. Do set it up; see [Anthropic, Dec][rethink].
- **A Stop hook that runs the checks.** Only works in Claude Code. `finish` and CI cover every agent.

## Measuring our own prompts
Everyone recommends evals of the harness itself; they need 10 to 20 finished tasks from real repos to be worth anything.
`evals/run.py` runs a builder on tasks from this repo's history, in a container without the finished work, and judges the
branch it pushes with a check the original builder did not write. Pilot, January 2027: three tasks, the current builder
prompt, two identical runs each.

| Task | Passed | Tokens (run 1, run 2) | Minutes |
|---|---|---|---|
| draft-changes | 2 of 2 | 0.33 M, 0.48 M | 6, 6 |
| reap-backup | 2 of 2 | 0.87 M, 1.14 M | 10, 9 |
| rebase-busy-host | 2 of 2 | 0.62 M, 0.58 M | 8, 8 |

- All six passed and were handed over, so these tasks cannot show that one prompt is better. Harder ones are needed first:
  work whose first version got `CHANGES`, with the finding in the check.
- The same setup used up to 45% more tokens the second time. Two runs cannot show a smaller difference in cost.
- These runs were judged before the checks were tightened (a waiting draft is never rebased, one push per commit of main
  also when the host's check passes). The branches were not kept, so they were not judged again.
- Tokens are input and output together, as the agent reports them, with no discount for cached input.

## How far to trust this
Most of it is vendors describing their own setup. The cost figures come from a toy support-desk benchmark, Google's from
small Python repos, Warp's from seven tasks. The direction is consistent across all of them; the numbers will not transfer.
`harness stats` on your own repos beats any of it.

[unhobble]: https://claude.dev/blog/unhobbling-agent-harnesses/
[context]: https://claude.dev/blog/the-new-rules-of-context-engineering-for-claude-5-generation-models/
[rethink]: https://claude.dev/blog/rethinking-claude-code-best-practices/
[verify]: https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/
[review]: https://claude.dev/blog/solving-code-review-at-anthropic/
[prs]: https://claude.dev/blog/our-prs-doubled-every-45-days/
[longrun]: https://www.anthropic.com/engineering/harness-design-long-running-apps
[cwc]: https://github.com/anthropics/cwc-long-running-agents
[openai]: https://openai.com/index/harness-engineering/
[codexlong]: https://developers.openai.com/blog/run-long-horizon-tasks-with-codex
[cursor]: https://cursor.com/blog/cloud-agent-lessons
[google]: https://cloud.google.com/blog/topics/developers-practitioners/designing-better-loops-how-to-build-reliable-guardrails-for-multi-agent-coding
[warp]: https://www.warp.dev/blog/how-to-eval-your-coding-agents
