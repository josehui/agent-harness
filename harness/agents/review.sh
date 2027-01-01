#!/usr/bin/env bash
# Start a fresh reviewer agent on a PR (or on a contract with --contract).
# Usage: scripts/agents/review.sh <PR_NUMBER> [--dry-run]
#        scripts/agents/review.sh --contract <TASK_ID> [--dry-run]
#        scripts/agents/review.sh --pending        # review every open PR without a review yet
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"

DRY=0; SINCE=""; args=()
while [[ $# -gt 0 ]]; do
  case "$1" in --dry-run) DRY=1; shift;; --since) SINCE="$2"; shift 2;; *) args+=("$1"); shift;; esac
done
set -- "${args[@]}"

LAUNCHED=0  # reviewers started (or, with --dry-run, that would be) by this invocation

start_pr_review() {
  local PR="$1" ID
  if reviewer_running_for_pr "$PR"; then log "PR #$PR: reviewer already running"; return 0; fi
  local BRANCH TASK_TXT info
  info=$(gh pr view "$PR" --json headRefName,author) || return 0
  # A stranger's PR (public repo) never gets an agent: a reviewer would run the check command on untrusted code.
  only_mine "$(jq -r .author.login <<<"$info")" || { log "PR #$PR: not by the repo owner; no reviewer"; return 0; }
  BRANCH=$(jq -r .headRefName <<<"$info")
  tb=$(task_of_branch "$BRANCH")
  if [[ -n "$tb" ]] && python3 scripts/graph.py show "$tb" >/dev/null 2>&1; then
    ID="$tb"; TASK_TXT="for task $ID"
  else
    ID="pr${PR}"; TASK_TXT="(no graph task: harness/fix PR — review against the PR description as the contract)"
  fi
  local AGENT="r-${ID}-pr${PR}"
  local PROMPT="You are agent $AGENT (role: reviewer). Review PR #$PR $TASK_TXT. Follow $(prompt_ref reviewer) exactly (PR review mode)."
  if [[ -n "$SINCE" ]]; then  # re-review after an APPROVE: name what changed since
    local commits; git fetch -q origin "$BRANCH" 2>/dev/null || true
    commits=$(git log --oneline "$SINCE..origin/$BRANCH" 2>/dev/null | head -20 | sed 's/^/  /' || true)
    PROMPT+=" This is a re-review: the PR was approved on ${SINCE:0:7}. Commits since that verdict:
${commits:-  (cannot list them: review the whole PR)}
Review those commits (the earlier changes were approved); keep the verdict rules."
  fi
  local WT
  if [[ "$ID" == pr* ]]; then
    WT="🔍 PR#$PR review · $(gh pr view "$PR" --json title -q .title | cut -c1-40)"
  else
    WT=$(workspace_title reviewer "$ID" "PR#$PR")
  fi
  local CMD=(--title "$PROJECT: $ID reviewer PR #$PR" --provider "$REVIEWER_PROVIDER" --mode build --cwd "$PASEO_PROJECT_ROOT"
       --new-workspace worktree --worktree-mode checkout-pr --pr-number "$PR"
       --label role=reviewer --label "task=$ID" --env "AGENT_ID=$AGENT" "$PROMPT")
  local on; on=$(pick_host reviewer "$ID") || { log "PR #$PR: no host for a reviewer ($on)"; return 0; }
  if (( DRY )); then echo "[$WT] agent run ${CMD[*]:0:12} ..."
  elif paseo_launch "$WT" --on "$on" "${CMD[@]}" >/dev/null; then log "reviewer started: PR #$PR — $WT${on:+ on $on}"
  else return 0; fi  # failure logged by paseo_launch; takes no slot, the next PR still gets its turn
  LAUNCHED=$((LAUNCHED + 1)); LAUNCHED_HOSTS+=" $on"
}

case "${1:-}" in
  --contract)
    ID="$2"; AGENT="rc-$ID"; REF=""
    [[ "${3:-}" == "--ref" ]] && REF="${4#origin/}"
    if [[ -z "$REF" ]]; then
      git fetch -q origin 2>/dev/null || true
      REF=$(git for-each-ref --format='%(refname:short)' "refs/remotes/origin/t/$ID-*" "refs/remotes/origin/t/$ID" | head -1 | sed 's#^origin/##')
    fi
    [[ -n "$REF" ]] || { log "ERROR review: no pushed branch for $ID (builder must push the contract first)"; exit 2; }
    PROMPT="You are agent $AGENT (role: reviewer). Review the contract work/contracts/$ID.md for task $ID on branch $REF. Follow $(prompt_ref reviewer) (contract review mode). You are in a worktree of that branch: write your verdict under '## Review' in the contract (if an earlier verdict exists, this is a resubmission: check every earlier item was addressed and APPEND a new CONTRACT APPROVED or CONTRACT CHANGES: block below it; the last verdict wins), then git commit and git push to $REF (only that file). The merge loop relays it to the builder."
    WT=$(workspace_title reviewer "$ID" "contract")
    CMD=(--title "$PROJECT: $ID reviewer contract" --provider "$REVIEWER_PROVIDER" --mode build --cwd "$PASEO_PROJECT_ROOT"
         --new-workspace worktree --worktree-mode checkout-branch --branch "$REF"
         --label role=reviewer --label "task=$ID" --env "AGENT_ID=$AGENT" "$PROMPT")
    on=$(pick_host reviewer "$ID") || { log "contract reviewer for $ID: no host ($on)"; exit 0; }
    if (( DRY )); then echo "[$WT] agent run ${CMD[*]:0:12} ..."; else paseo_launch "$WT" --on "$on" "${CMD[@]}" >/dev/null; log "contract reviewer started: $ID on $REF${on:+ ($on)}"; fi
    ;;
  --pending)
    # Budget = MAX_REVIEWERS - running, re-checked per PR. Agents just launched with --no-wait
    # may not show as running yet, so also count our own launches against the initial slots.
    SLOTS=$(( REVIEWER_CAP - $(running_with_label reviewer) ))
    PENDING=$(gh pr list --json number,comments -q '.[]' | own_comments | jq 'select([.comments[].body | test("^(APPROVE|CHANGES:)")] | any | not) | .number')
    for PR in $PENDING; do
      if (( LAUNCHED >= SLOTS || $(running_with_label reviewer) >= REVIEWER_CAP )); then
        log "reviewer budget full; PR #$PR waits"; break
      fi
      start_pr_review "$PR"
    done
    ;;
  ''|--dry-run) echo "usage: review.sh <PR> | --contract <ID> | --pending"; exit 2;;
  *) start_pr_review "$1";;
esac
