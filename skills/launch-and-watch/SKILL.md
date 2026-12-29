---
name: launch-and-watch
description: Use when you start a Paseo agent (or any long job like CI) and want to keep working. Launch detached, watch with one background bash job whose exit wakes the conversation; never block or poll.
---

# Launch and watch

## 1. Launch detached
- Graph task builder: `harness/agents/dispatch.sh` (handles labels, worktree, providers). Do not hand-roll.
- Ad-hoc agent, always from the registered checkout (else Paseo makes a 2nd project):
  ```bash
  paseo run -d --title "<project>: <what>" --provider <provider> --mode build \
    --cwd <project.paseo_root> "<prompt>"      # prints the agent id
  ```
  Providers/models: `[agents]` in `config/merge_policy.toml`. Remote host: add `--host <host:port>`.

## 2. Watch: ONE background bash job (async, no timeout)
```bash
paseo wait <id> --timeout 3600 --json && paseo logs <id> | tail -40
```
- Keep working. The job's exit arrives as a follow-up message: read it, then act.
- Never block in the foreground. Do not poll or sleep-loop. Cancel by killing the job.

## Several agents or state changes
```bash
while sleep 30; do
  paseo ls --json | jq -e '.[]|select(.id|startswith("<id>"))|select(.status!="running")' && break
done
```

## Not this
- Builders/fixers started by `harness/agents/*.sh` stay fire-and-forget; results return via PR/CI.
- Paseo push notifies the human only; it does not wake a model.
