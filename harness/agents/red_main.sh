#!/usr/bin/env bash
# Brake: if main CI is red and the head commit was an auto-merge, revert it via a PR
# (lane director, so it can't loop), freeze auto-merge, and tell the Director.
# A fix/main-* PR is never reverted: main was red before it, and its own run may still be going.
# Run from the same schedule as automerge.sh, before it.
# Usage: scripts/agents/red_main.sh [--dry-run]
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1

on=$(python3 -c "import tomllib;print(tomllib.load(open('config/merge_policy.toml','rb'))['post_merge'].get('auto_revert_on_red_main',False))")
[[ "$on" == "True" ]] || { log "red-main: auto_revert_on_red_main=false"; exit 0; }
main_is_green && { log "red-main: main is green"; exit 0; }

git fetch -q origin main
head=$(git rev-parse origin/main)
pr=$(gh api "repos/{owner}/{repo}/commits/$head/pulls" --jq '.[0].number // empty' 2>/dev/null || true)
auto=""
[[ -n "$pr" ]] && auto=$(gh pr view "$pr" --json labels,headRefName \
  -q '([.labels[].name] | index("automerged") != null) and (.headRefName | startswith("fix/main-") | not)')
if [[ "$auto" != "true" ]]; then
  log "red-main: main is red but HEAD ${head:0:7} was not an auto-merge (or is a fix-main PR) — fix-main agent handles it (dispatch.sh)"
  exit 0
fi

log "red-main: HEAD ${head:0:7} is auto-merged PR #$pr and main is red → revert + freeze"
(( DRY )) && exit 0

br="revert/pr-$pr"
git worktree add -q -b "$br" "/tmp/$PROJECT-revert-$pr" origin/main
(
  cd "/tmp/$PROJECT-revert-$pr"
  git revert --no-edit "$head" >/dev/null
  sed -i 's/^freeze = false/freeze = true/' config/merge_policy.toml
  git commit -q -am "chore(policy): freeze auto-merge after red main (PR #$pr)"
  git push -q -u origin "$br"
  gh pr create --title "revert: PR #$pr broke main (auto-merged)" --label tier:T2 \
    --body "main went red after auto-merging #$pr. This reverts it and sets \`freeze = true\` in config/merge_policy.toml.

Director: merge this to restore green main, investigate #$pr, then set \`freeze = false\` when ready." >/dev/null
)
git worktree remove --force "/tmp/$PROJECT-revert-$pr"
log "red-main: revert PR opened for #$pr; auto-merge frozen once it merges"
