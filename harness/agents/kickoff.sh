#!/usr/bin/env bash
# Day-1 kickoff: run the initializer agent once (the first bootstrap tasks of the graph, in one PR).
# Usage: scripts/agents/kickoff.sh [--dry-run]
source "$(dirname "$0")/_common.sh"

DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1

command -v gh >/dev/null || { echo "ERROR kickoff: gh CLI missing — sudo apt install gh && gh auth login"; exit 2; }
gh auth status >/dev/null 2>&1 || { echo "ERROR kickoff: gh not authenticated — gh auth login"; exit 2; }
git -C "$REPO_ROOT" remote get-url origin >/dev/null 2>&1 || { echo "ERROR kickoff: no origin — gh repo create $PROJECT --private --source . --push"; exit 2; }

PROMPT="You are agent init-1 (role: initializer). Follow $(prompt_ref initializer) exactly. Repo root: $REPO_ROOT."
CMD=(--title "$PROJECT: M0-init initializer" --provider "$BUILDER_PROVIDER" --mode build
     --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode branch-off --new-branch t/M0-init --base origin/main
     --label role=builder --label task=M0-init --env AGENT_ID=init-1 "$PROMPT")

if (( DRY )); then printf '%q ' "${CMD[@]}"; echo; exit 0; fi
paseo_launch "🏗 init · harness bootstrap" "${CMD[@]}" >/dev/null
log "initializer started — you'll get a Paseo push when it finishes"
