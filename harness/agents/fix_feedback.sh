#!/usr/bin/env bash
# Relay a reviewer's CHANGES: verdict on a PR back to a builder, exactly once per verdict.
#   * reuses the original builder session (same task label) if it's alive, else starts a fixer
#     in a worktree checked out at the PR
#   * idempotent: the merge loop calls this every few minutes while the verdict stays CHANGES;
#     a marker comment `<!-- $PROJECT:fix-dispatched <comment-id> -->` records each relay
#   * after max_rounds CHANGES verdicts the PR goes to needs-human instead
# Usage: scripts/agents/fix_feedback.sh <PR> [--dry-run]
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"

PR="${1:?PR number required}"
DRY=0; [[ "${2:-}" == "--dry-run" ]] && DRY=1
MAX_ROUNDS=$(python3 -c "import tomllib;print(tomllib.load(open('config/merge_policy.toml','rb')).get('review',{}).get('max_rounds',3))" 2>/dev/null || echo 3)

info=$(gh pr view "$PR" --json headRefName,comments,author,isDraft)
only_mine "$(jq -r .author.login <<<"$info")" || { log "PR #$PR: not by the repo owner; no fixer"; exit 0; }
branch=$(jq -r .headRefName <<<"$info")
verdict_json=$(jq -c '[.comments[] | select(.body | test("^(APPROVE|CHANGES:)"))] | last // {}' <<<"$info")
verdict_body=$(jq -r '.body // ""' <<<"$verdict_json")
verdict_id=$(jq -r '.id // ""' <<<"$verdict_json")

if [[ "$verdict_body" != CHANGES:* ]]; then
  log "PR #$PR: no open CHANGES verdict"
  exit 0
fi

# Already relayed this exact verdict?
if jq -e --arg id "$verdict_id" --arg m "$PROJECT:fix-dispatched " '[.comments[].body | select(contains($m + $id))] | length > 0' <<<"$info" >/dev/null; then
  log "PR #$PR: CHANGES verdict already dispatched; waiting for a new commit"
  exit 0
fi

task_id=""
tb=$(task_of_branch "$branch")
if [[ -n "$tb" ]] && python3 scripts/graph.py show "$tb" >/dev/null 2>&1; then
  task_id="$tb"
fi

rounds=$(jq -r '[.comments[] | select(.body | test("^CHANGES:"))] | length' <<<"$info")
if (( rounds >= MAX_ROUNDS )); then
  log "PR #$PR: $rounds CHANGES rounds (max $MAX_ROUNDS) → needs-human"
  (( DRY )) && exit 0
  [[ -n "$task_id" ]] && python3 scripts/graph.py status "$task_id" needs-human --reason "$rounds review rounds on PR #$PR" >/dev/null || true
  gh pr edit "$PR" --add-label needs-human >/dev/null 2>&1 || true
  gh pr comment "$PR" --body "Stopping the review loop after $rounds rounds: needs the Director. <!-- $PROJECT:fix-dispatched $verdict_id -->" >/dev/null
  exit 0
fi

# A fixer/builder for this PR already working? Don't start a second one.
label_args=(--label role=builder); [[ -n "$task_id" ]] && label_args+=(--label "task=$task_id") || label_args+=(--label "pr=$PR")
builders=$(paseo_ls_all "${label_args[@]}" 2>/dev/null || echo '[]')
if [[ $(jq '[.[] | select(.status=="running")] | length' <<<"$builders") -gt 0 ]]; then
  log "PR #$PR: a builder is already running for it; skip"
  exit 0
fi
agent=$(jq -r '[.[] | select(.status != "closed" and .status != "error")] | first // empty | "\(.id)\t\(.host // "")"' <<<"$builders")
agent_id="${agent%%$'\t'*}"; agent_host="${agent#*$'\t'}"

ready=""
[[ "$(jq -r .isDraft <<<"$info")" == true ]] && ready="
The PR is a draft: when you are finished, mark it ready (\`gh pr ready $PR\`), unless the PR body says what it is waiting for."

prompt="Reviewer requested changes on PR #$PR (round $rounds of max $MAX_ROUNDS):
$verdict_body

Address every item, make sure \`$CHECK_PRE_PUSH_CMD\` and the tests of the behaviour you changed pass, then commit and push to branch $branch. Run the full gate (\`$CHECK_CI_CMD\`) only if the review itself asks for it. Do not close or recreate the PR.$ready"

if (( DRY )); then log "PR #$PR: would relay round $rounds to ${agent_id:-a new fixer}"; exit 0; fi

if [[ -n "$agent_id" ]]; then
  paseo_send "$agent_host" "$agent_id" "$prompt" >/dev/null
  log "PR #$PR: relayed round $rounds to builder $agent_id"
else
  if [[ -n "$task_id" ]]; then WT=$(workspace_title fixer "$task_id" "r$rounds PR#$PR"); else WT="🔧 PR#$PR fix r$rounds"; fi
  on=$(pick_host fixer "$task_id") || { log "PR #$PR: no host for a fixer ($on)"; exit 0; }
  paseo_launch "$WT" --on "$on" --title "$PROJECT: ${task_id:-pr$PR} fixer PR #$PR" --provider "$FIXER_PROVIDER" ${FIXER_THINKING:+--thinking "$FIXER_THINKING"} --mode build \
    --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode checkout-pr --pr-number "$PR" \
    --label role=builder --label "task=${task_id:-pr$PR}" --label "pr=$PR" --env "AGENT_ID=fixer-pr$PR-r$rounds" \
    "$prompt" >/dev/null
  log "PR #$PR: started fixer for round $rounds — $WT"
fi
gh pr comment "$PR" --body "Relayed review round $rounds to a builder. <!-- $PROJECT:fix-dispatched $verdict_id -->" >/dev/null
