# Dashboard

Live read-only view of the agent loop: graph, PRs, agents, merge-loop log. Stdlib server in `harness/dash/`.

## Open
- Local: `scripts/harness dash` then http://127.0.0.1:8780/ (`[dashboard]` bind/port/poll in `.harness.toml`).
- Service: `scripts/harness dash --install` writes `~/.config/systemd/user/<project>-dash.service`
  (runs from the loop clone `project.paseo_root`, `Restart=on-failure`) and enables + starts it.
  `--dry-run` prints without changing anything; `--uninstall` stops, disables and removes it.
- Tailnet: install prints `tailscale serve --bg --set-path=/<project> http://127.0.0.1:<port>`;
  add `--tailscale` to run it. Open `https://<host>.<tailnet>.ts.net/<project>/`.
- Logs: `journalctl --user -u <project>-dash -f`.

## Panels
- **Header**: project, per-milestone done/total bars, main CI conclusion, loop log freshness, Director inbox
  (agent id, open batch, items). `harness/agents/ask_director.sh` with Paseo, sends "Needs you" items, one batch at a time, to the
  `<project>: Director inbox` Paseo agent; turn it off with `[agents] inbox = false` in `.harness.toml`.
- **Needs you** (count in the page title; each entry starts with what to do): director-lane PRs approved + green (merge them,
  or the reason `do-not-merge`), or lacking only `director-approved`; tasks `blocked`, `needs-human` once their deps are done,
  ready tasks of a tier the loop never starts by itself (`start`),
  PRs at the CHANGES round limit or labelled `needs-human`; `stall`: main not green, or a green and approved PR
  unmerged, for `loop.stall_minutes` with nothing else asking you; collector errors (`ERROR <source>: ...`) show here too.
  Folded below it and not counted: **PRs merged while relaxed** (**clear all** removes the label from those listed) and
  **Parked (n)**, tasks that only wait ([the `parked:` note](REFERENCE.md#tasks)).
- **Task DAG**: tasks by milestone and status; click a task for acceptance, verify, contract/review links.
- **Pull requests**: open PRs with merge lane (auto/agent/director), CI verdict, latest review verdict, round.
- **Agents**: the loop's agents for this project: role, task, status.
- **Loop log**: last 30 lines of `~/.<project>/logs/merge_loop.log`.

## Actions
- None on the page: it is read-only. Act through `gh`, `scripts/graph.py`, `paseo`.
- Page refreshes on SSE `changed` events (`api/events`); state comes from `api/state`.
  With no page open the state is collected every 5 minutes; opening one collects at once.
  Both URLs are relative, so the page works under any path prefix.

## Security model
- Server binds `127.0.0.1` only; reachable remotely only via `tailscale serve` (tailnet members, ACLs apply).
- Never `tailscale funnel`: that would publish the dashboard to the public internet.
- No auth, no writes, no secrets in state; it shows what `gh`/`paseo` already show the local user.
- `tailscale serve --set-path=/<project> off` removes the exposure (`--uninstall --tailscale` runs it).

## Task actions (task panel → Actions)
Click a task in the graph. All go through the same token/Origin/rate gate and the audit log.
- **force start**: `dispatch.sh --task <ID>` — starts a builder now, skipping tier, file-overlap,
  WIP and budget checks (and `pause-dispatch`). Only `todo` tasks whose deps are done; main must be green.
- **stop**: archives the task's live agents and sets it back to `todo`. Branch and PR are kept;
  the next start (or the loop) picks it up again.
- **set status**: `todo` / `blocked` / `needs-human` / `in_review` on origin/main (`graph.py status`).
  `done` only happens through a merge; `claimed` only through a builder.

## Director tiers
Header → "Director tiers": tick which task tiers need your merge, then **set**. Tiers locked (greyed) come from
`config/merge_policy.toml` (git floor) and can't be removed here; ticked extras are written to
`~/.<project>/state/director-tiers` and apply on the next loop run.

## Relax Director lane
Section "Relax Director lane": tick rules, set hours (1–72), **relax**. Until it expires, a PR whose director lane
comes only from ticked rules (default: every relaxable one, incl. `plan` PRs) is lane `agent`: reviewer APPROVE +
green CI, then the loop merges it with label `merged-relaxed` + a comment, and it is listed in the folded row
"n PRs merged while relaxed" until you remove the label or press **clear all**. `irreversible` and `harness-guards` are greyed:
never relaxable; T0 tasks, `tier:T0`/`needs-human`/`do-not-merge` and test deletions stay director. A header banner
shows the expiry; **restore now** deletes `~/.<project>/state/director-relax.json`. The loop logs set/expire/each merge.
CI's `pr-guards` has no switch (floor only). Its protected-path check covers only the never-relaxable rules, so it
doesn't block relaxed PRs; but a `plan` PR that edits existing tasks' protected fields still fails the graph check
without `director-approved` (adding tasks passes), so those still wait for you.
