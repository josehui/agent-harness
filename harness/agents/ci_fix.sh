#!/usr/bin/env bash
# Start ONE fixer for a PR whose `ci` job is red and that nobody is working on.
# The builder watches its own PR's CI first; this is the fallback for when the builder's
# session has ended or CI broke later (rebase, main moved). merge_loop → automerge.sh calls it.
#   - skips if any live agent (builder/fixer) is on the PR's task or PR (name "<project>: <ID|prN> …")
#   - once per PR head commit (marker comment), so a fixer that can't fix it isn't restarted forever;
#     after MAX_CI_FIXES heads with red CI, the PR goes to needs-human
#   - no fixer when its only failures are tests also failing on red main; ci re-triggered once main is green
# Usage: ci_fix.sh <PR> [--dry-run]
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"
PR="${1:?PR number required}"; DRY=0; [[ "${2:-}" == "--dry-run" ]] && DRY=1
# Fixers are agent starts: pause-dispatch stops them (and pause-automerge, which the Director uses to "stop").
switch_on pause-dispatch && { log "ci-fix: paused ($SWITCH_DIR/pause-dispatch)"; exit 0; }
switch_on pause-automerge && { log "ci-fix: paused ($SWITCH_DIR/pause-automerge)"; exit 0; }
MAX_CI_FIXES="${HARNESS_MAX_CI_FIXES:-5}"

info=$(gh pr view "$PR" --json headRefName,headRefOid,comments,statusCheckRollup,author) || exit 0
only_mine "$(jq -r .author.login <<<"$info")" || { log "ci-fix: PR #$PR not by the repo owner; ignoring"; exit 0; }
branch=$(jq -r .headRefName <<<"$info"); head=$(jq -r .headRefOid <<<"$info")
task=$(task_of_branch "$branch")
marker="<!-- $PROJECT:ci-fixer $head -->"

if jq -e --arg m "$marker" '[.comments[].body | select(contains($m))] | length > 0' <<<"$info" >/dev/null; then
  log "ci-fix: PR #$PR fixer already started for ${head:0:7}"; exit 0
fi

# re-run before a fixer. A job cancelled at its time cap, a lost runner, or failures only in
# config/flaky_tests.txt get ONE re-run of the failed job per head (comment marker); a second red goes on.
rerun_marker="<!-- $PROJECT:ci-rerun $head -->"
ci_check=$(jq -c '[.statusCheckRollup[] | select((.name // .context) == "ci")] | last // {}' <<<"$info")
ci_url=$(jq -r '.detailsUrl // .targetUrl // ""' <<<"$ci_check")
run_id=$(grep -oE '/runs/[0-9]+' <<<"$ci_url" | grep -oE '[0-9]+' || true)
job_id=$(grep -oE '/job/[0-9]+' <<<"$ci_url" | grep -oE '[0-9]+' || true)
# CI that failed before any step of ours ran (no runner / Actions billing / checkout 'repository not found')
# is infra, not code: one re-run (below), then no fixer either. Unreadable job → not infra.
infra=0
[[ -n "$job_id" ]] && [[ "$(gh api "repos/{owner}/{repo}/actions/jobs/$job_id" --jq "$INFRA_JOB_JQ" 2>/dev/null)" == true ]] && infra=1
tests_step_only() {  # the PR's check command failed in its tests step only (lint/type/… all passed)
  [[ -n "$job_id" ]] && gh run view --job "$job_id" --log-failed 2>/dev/null | grep -q 'steps failed (tests) '
}
failed_tests() {  # failed_tests <run id> → sorted FAILED test ids from the run's check-logs artifact; 1 = unreadable
  local d; d=$(mktemp -d)
  if ! gh run download "$1" -n check-logs -D "$d" >/dev/null 2>&1 || [[ ! -f "$d/tests.log" ]]; then rm -rf "$d"; return 1; fi
  { grep -hoE '^FAILED tests/[^ ]+' "$d/tests.log" || true; } | cut -d' ' -f2 | sort -u
  rm -rf "$d"
}
rerun_why() {  # prints why the red is worth a re-run, or nothing
  local concl; concl=$(jq -r '.conclusion // .state // ""' <<<"$ci_check")
  (( infra )) && { echo "infra: failed before any step ran"; return; }
  [[ "$concl" == CANCELLED || "$concl" == TIMED_OUT ]] && { echo "job ${concl,,} (time cap)"; return; }
  [[ -n "$job_id" ]] || return 0
  gh api "repos/{owner}/{repo}/check-runs/$job_id/annotations" --jq '.[].message' 2>/dev/null \
    | grep -qiE 'lost communication|shutdown signal|runner .*(lost|offline)|exceeded the maximum execution time' \
    && { echo "runner lost / time cap"; return; }
  # flaky-only: the check failed only in its tests step, and every FAILED test (full tests.log from the
  # check-logs artifact) is listed. No FAILED line, or an empty list, is never flaky-only.
  local list="$REPO_ROOT/config/flaky_tests.txt" failed
  grep -qvE '^\s*(#|$)' "$list" 2>/dev/null || return 0
  tests_step_only || return 0
  failed=$(failed_tests "$run_id") || return 0
  [[ -n "$failed" ]] || return 0
  # shellcheck disable=SC2086  # one test id per word
  python3 -c '
import sys
listed = [ln.strip() for ln in open(sys.argv[1]) if ln.strip() and not ln.lstrip().startswith("#")]
sys.exit(0 if all(any(t == x or t.startswith((x + "::", x + "[")) for x in listed) for t in sys.argv[2:]) else 1)
' "$list" $failed || return 0
  echo "only listed flaky tests failed"
}
if [[ -n "$run_id" ]] && ! jq -e --arg m "$rerun_marker" '[.comments[].body | select(contains($m))] | length > 0' <<<"$info" >/dev/null; then
  why=$(rerun_why)
  if [[ -n "$why" ]]; then
    (( DRY )) && { log "ci-fix: PR #$PR would re-run ci ($why)"; exit 0; }
    if gh run rerun "$run_id" --failed >/dev/null 2>&1; then
      gh pr comment "$PR" --body "CI is red ($why): re-ran the failed job once before starting a fixer. $rerun_marker" >/dev/null || true
      log "ci-fix: PR #$PR ci re-run started ($why), no fixer yet"; exit 0
    fi
    log "ci-fix: PR #$PR re-run failed to start; going on"
  fi
fi
(( infra )) && { log "ci-fix: PR #$PR ci failed before any step ran (infra) — not starting a fixer"; exit 0; }
agents=$(paseo_ls_all 2>/dev/null || echo '[]')
if jq -e --arg a "$PROJECT: ${task:-none} " --arg b "PR #$PR" \
     '[.[] | select(.status != "closed" and .status != "error")
       | select(((.name // "") | startswith($a)) or ((.name // "") | contains($b)))
       | select((.name // "") | test("reviewer") | not)] | length > 0' <<<"$agents" >/dev/null; then
  log "ci-fix: PR #$PR has a live builder/fixer; leaving it"; exit 0
fi
# failures main has too are not this PR's. Inherit only when every check holds; anything unreadable → fixer.
inh="$SWITCH_DIR/inherited/$PR"; own=""; ign=""
[[ -f "$inh" && "$(cat "$inh")" != "$head" ]] && rm -f "$inh"  # new head: judge it fresh
if [[ -f "$inh" ]]; then
  mstate=$(main_ci_state)
  [[ "$mstate" == green ]] || { log "ci-fix: PR #$PR failures inherited from main, waiting (main $mstate)"; exit 0; }
  (( DRY )) && { log "ci-fix: PR #$PR would re-trigger ci (main green again)"; exit 0; }
  rm -f "$inh"
  if err=$(gh pr update-branch "$PR" 2>&1); then log "ci-fix: PR #$PR main green again: ci re-triggered"; exit 0; fi
  log "ci-fix: PR #$PR main green again, update-branch failed: $(tr '\n' ' ' <<<"$err")"  # goes on to a fixer
elif [[ "$(main_ci_state)" == red ]] && mrun=$(main_test_run) && [[ -n "$mrun" ]] \
     && pr_f=$(failed_tests "$run_id") && main_f=$(failed_tests "${mrun%% *}") && [[ -n "$pr_f" && -n "$main_f" ]]; then
  own=$(comm -23 <(echo "$pr_f") <(echo "$main_f") | tr '\n' ' '); ign=$(comm -12 <(echo "$pr_f") <(echo "$main_f") | tr '\n' ' ')
  if [[ -z "$own" ]] && tests_step_only; then
    log "ci-fix: PR #$PR failures inherited from main ($(wc -l <<<"$pr_f") tests failing on main run ${mrun%% *}) — no fixer"
    (( DRY )) || { mkdir -p "${inh%/*}"; echo "$head" >"$inh"; }
    exit 0
  fi
fi
tries=$(jq --arg p "<!-- $PROJECT:ci-fixer " '[.comments[].body | select(contains($p))] | length' <<<"$info")
if (( tries >= MAX_CI_FIXES )); then
  log "ci-fix: PR #$PR still red after $tries fixer runs → needs-human"
  (( DRY )) && exit 0
  gh pr edit "$PR" --add-label needs-human >/dev/null 2>&1 || true
  [[ -n "$task" ]] && python3 scripts/graph.py status "$task" needs-human --reason "CI red after $tries fixer runs on PR #$PR" >/dev/null || true
  exit 0
fi
run=$(jq -r '[.statusCheckRollup[] | select((.name // .context) == "ci") | (.detailsUrl // .targetUrl // "")] | last // ""' <<<"$info")
(( DRY )) && { log "ci-fix: PR #$PR would start a CI fixer (${head:0:7})"; exit 0; }
WT=$(workspace_title fixer "${task:-pr$PR}" "CI")
on=$(pick_host fixer "$task") || { log "ci-fix: PR #$PR no host for a fixer ($on)"; exit 0; }
paseo_launch "$WT" --on "$on" --title "$PROJECT: ${task:-pr$PR} fixer PR #$PR ci" --provider "$FIXER_PROVIDER" --mode build \
  --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode checkout-pr --pr-number "$PR" \
  --label role=fixer --label "task=${task:-pr$PR}" --label "pr=$PR" --env "AGENT_ID=cifix-pr$PR" \
  "You are cifix-pr$PR (role: fixer). The \`ci\` check on PR #$PR (branch $branch) is red: $run
Read it (gh run view <id> --log-failed) and reproduce the step or tests that failed; the whole gate as CI runs it is \`$CHECK_CI_CMD\`.
Fix the root cause; never weaken, skip or delete tests. Common traps: fixtures not committed, tests needing a
key or network, main moved (rebase).
Run what failed and \`$CHECK_PRE_PUSH_CMD\` until green, push, comment 'fixed: <summary>' on the PR. Don't merge; don't touch work/graph.json.
${own:+Your failing tests: $own
}${ign:+Failing on main too (a fix-main agent owns them), ignore: $ign
}Follow $(prompt_ref builder) quality rules." >/dev/null \
  && gh pr comment "$PR" --body "CI is red and nobody is on it: started a CI fixer ($((tries + 1))/$MAX_CI_FIXES). $marker" >/dev/null \
  && log "ci-fix: PR #$PR CI fixer started ($((tries + 1))/$MAX_CI_FIXES)"
