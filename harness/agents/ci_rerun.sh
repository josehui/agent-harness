#!/usr/bin/env bash
# Re-run main `ci` cancelled by a newer push. Several merges within minutes cancel the superseded main runs;
# when only graph-only commits (ci skipped) follow, no main commit with the merged code gets a green `ci`
# and whatever installs or deploys "the newest green main" silently takes an older build.
# Each pass: the newest code commit of the last 15 on origin/main (graph-only = touches nothing but
# work/graph.json, for which the check.workflow file skips `ci`); if its push runs are all cancelled,
# re-run the newest one once (it contains the earlier commits). State: ~/.<project>/state/ci-rerun.json.
# Usage: scripts/agents/ci_rerun.sh   (merge_loop.sh runs it every pass)
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"

state="$SWITCH_DIR/ci-rerun.json"
sha=""
for c in $(git rev-list -n 15 origin/main); do
  [[ -n "$(git diff --name-only "$c^" "$c" 2>/dev/null | grep -vx 'work/graph.json')" ]] && { sha=$c; break; }
done
[[ -n "$sha" ]] || exit 0
# "<id> <attempt> <status> <conclusion>" per push run of check.workflow for that SHA, newest first; PR runs never match
runs=$(gh run list --branch main --event push --workflow "$CI_WORKFLOW" --commit "$sha" --json databaseId,status,conclusion,attempt \
         -q '.[] | "\(.databaseId) \(.attempt) \(.status) \(.conclusion)"' 2>/dev/null) || exit 0
# no run yet (just pushed), or any run queued / in progress / finished other than cancelled: nothing to do
[[ -n "$runs" ]] && ! grep -qv ' completed cancelled$' <<<"$runs" || exit 0
read -r id att _ <<<"$runs"
# once per SHA; main_ci_state (_common.sh) may already have re-run it (mark)
[[ -f "$SWITCH_DIR/main-rerun-$id" ]] || jq -e --arg s "$sha" 'has($s)' "$state" >/dev/null 2>&1 && exit 0
mkdir -p "$SWITCH_DIR"
jq --arg s "$sha" --argjson id "$id" '. + {($s): $id}' "$state" 2>/dev/null >"$state.tmp" \
  || jq -n --arg s "$sha" --argjson id "$id" '{($s): $id}' >"$state.tmp"
mv "$state.tmp" "$state"
if gh run rerun "$id" >/dev/null 2>&1; then
  echo "$att" >"$SWITCH_DIR/main-rerun-$id"  # main_ci_state's mark: it won't re-run this run again
  log "ci-rerun: ${sha:0:7} (cancelled by a newer push)"
else
  log "ERROR ci-rerun: gh run rerun $id failed for ${sha:0:7}; not retried"
fi
