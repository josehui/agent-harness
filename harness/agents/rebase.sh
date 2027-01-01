#!/usr/bin/env bash
# Resolve a PR's merge conflict with main so it doesn't sit forever (merge loop runs it).
#   1. Mechanical: in a scratch worktree, `git rebase origin/main`. If git resolves every hunk and
#      `check.pre_push_cmd` passes, or never got the host's test turn, force-push (with lease), once per main head.
#      New head → CI + review run again as usual; nothing merges before that CI is green.
#   An agent at work on the PR (builder, fixer) is left alone: no push under it, one message per head to merge main.
#   2. Otherwise: the PR's idle agent gets the conflict; with none, start ONE conflict-fixer agent for that PR head (resolve by intent, keep both
#      sides' changes, check green, push). A marker comment per head makes this happen once.
# Never touches main, never merges, never resolves work/graph.json by hand. Graph state lives on main, so
# the result is main's graph plus the tasks / milestones the branch ADDS (new ids). Resetting to main's copy
# would drop the tasks a plan PR adds.
# Usage: rebase.sh <PR> [--dry-run]
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"
PR="${1:?PR number required}"; DRY=0; [[ "${2:-}" == "--dry-run" ]] && DRY=1

info=$(gh pr view "$PR" --json headRefName,headRefOid,mergeable,isCrossRepository,comments | own_comments) || exit 0
[[ "$(jq -r .mergeable <<<"$info")" == CONFLICTING ]] || { log "rebase: PR #$PR not conflicting"; exit 0; }
[[ "$(jq -r .isCrossRepository <<<"$info")" == false ]] || { log "rebase: PR #$PR is from a fork, skipping"; exit 0; }
branch=$(jq -r .headRefName <<<"$info"); head=$(jq -r .headRefOid <<<"$info")
marker="<!-- $PROJECT:conflict-fixer $head -->"
if jq -e --arg m "$marker" '[.comments[].body | select(contains($m))] | length > 0' <<<"$info" >/dev/null; then
  log "rebase: PR #$PR conflict fixer already started for ${head:0:7}"; exit 0
fi
live=$(pr_agents "$PR" "$(task_of_branch "$branch")")
IFS=$'\t' read -r agent status agent_host < <(jq -r 'first // empty | [.id, .status, .host // ""] | @tsv' <<<"$live") || true
if [[ -n "${agent:-}" && "$status" != idle ]]; then
  told="<!-- $PROJECT:conflict-told $head -->"
  if jq -e --arg m "$told" '[.comments[].body | select(contains($m))] | length > 0' <<<"$info" >/dev/null; then
    log "rebase: PR #$PR conflicts, its agent $agent is running and was told; leaving it"; exit 0
  fi
  (( DRY )) && { log "rebase: PR #$PR would tell its running agent $agent to merge main"; exit 0; }
  # queue: never interrupt the turn it is in
  px "$agent_host" send "$agent" --no-wait --behavior queue "PR #$PR (branch $branch) conflicts with main. Before you finish: git fetch, git merge origin/main, resolve by intent (keep both sides' changes; for work/graph.json take main's version plus only the tasks this branch adds), run \`$CHECK_PRE_PUSH_CMD\`, push." >/dev/null \
    && gh pr comment "$PR" --body "Merge conflict with main: told the agent already working on this PR. $told" >/dev/null \
    && log "rebase: PR #$PR conflicts: told its running agent $agent to merge main" \
    || log "rebase: PR #$PR conflicts: its agent $agent is running and could not be told; leaving it"  # the built-in runner takes no messages
  exit 0
fi

git fetch -q origin main "$branch" || exit 0
main=$(git rev-parse origin/main); pushed="$SWITCH_DIR/rebased/$PR"  # holds the main head this PR was last pushed onto
if [[ "$(cat "$pushed" 2>/dev/null)" == "$main" ]]; then
  log "rebase: PR #$PR was already pushed onto main ${main:0:7}; waiting for main to move"; exit 0
fi
wt=$(mktemp -d "${TMPDIR:-/tmp}/rebase-pr$PR-XXXX"); trap 'git worktree remove --force "$wt" >/dev/null 2>&1; rm -rf "$wt"' EXIT
git worktree add -q --detach "$wt" "origin/$branch" || exit 0
ok=0; untested=""
if (
  cd "$wt"
  export GIT_EDITOR=true
  git rebase -q "$main" >/dev/null 2>&1 && exit 0
  # Graph state lives on main; a branch never owns it. Take main's (stage 2) plus what this commit adds
  # (in stage 3, in neither the base nor main), and continue, if that's the only conflict.
  while git diff --name-only --diff-filter=U | grep -qx "work/graph.json" && \
        [[ "$(git diff --name-only --diff-filter=U | wc -l)" -eq 1 ]]; do
    python3 - <<'PY' || break
import glob, json, subprocess

def show(stage: int, required: bool = False) -> dict:
    r = subprocess.run(["git", "show", f":{stage}:work/graph.json"], capture_output=True, text=True, check=required)
    return json.loads(r.stdout) if r.returncode == 0 else {}

base, main, branch = show(1), show(2, required=True), show(3)
ids = lambda g: {t["id"] for t in g.get("tasks", []) if isinstance(t, dict)}  # noqa: E731
# tasks this branch moved to work/archive/graph-*.json leave main's graph and stay known (never re-added).
archived = {t["id"] for f in glob.glob("work/archive/graph-*.json") for t in json.load(open(f)).get("tasks", [])}
main["tasks"] = [t for t in main.get("tasks", []) if not (isinstance(t, dict) and t.get("id") in archived)]
known = ids(base) | ids(main) | archived
main["tasks"] += [t for t in branch.get("tasks", []) if isinstance(t, dict) and t["id"] not in known]
ms, new = main.setdefault("milestones", []), branch.get("milestones", [])
for i, m in enumerate(new):  # a new milestone keeps its place after its predecessor
    if m not in ms:
        ms.insert(ms.index(new[i - 1]) + 1 if i and new[i - 1] in ms else len(ms), m)
open("work/graph.json", "w").write(json.dumps(main, indent=2) + "\n")
PY
    git add work/graph.json && { git rebase --continue >/dev/null 2>&1 && exit 0 || true; }
  done
  git rebase --abort >/dev/null 2>&1; exit 1
); then
  # Quick gate before pushing: what the project asks for before a push (CI tests the new head anyway).
  # A gate that queues for a per-host test turn waits a minute at most here (HARNESS_TEST_LOCK_WAIT) and prints
  # `check NOT FINISHED` when the turn never came: pushed untested. On a busy host the turn may never come.
  if out=$(cd "$wt" && { [[ ! -x scripts/init.sh ]] || ./scripts/init.sh; } 2>&1 && HARNESS_TEST_LOCK_WAIT=60 bash -c "$CHECK_PRE_PUSH_CMD" 2>&1); then ok=1
  elif grep -q '^check NOT FINISHED' <<<"$out"; then ok=1; untested=" (tests not run here: another run has the turn; ci tests it)"
  else log "rebase: PR #$PR rebased cleanly but '$CHECK_PRE_PUSH_CMD' fails → fixer"; fi
fi

if (( ok )); then
  if (( DRY )); then log "rebase: PR #$PR would push mechanical rebase$untested"; exit 0; fi
  git -C "$wt" push -q --force-with-lease="$branch:$head" origin "HEAD:$branch" \
    && { mkdir -p "${pushed%/*}"; echo "$main" >"$pushed"; log "rebase: PR #$PR rebased onto main and pushed$untested"; }
  exit 0
fi

(( DRY )) && { log "rebase: PR #$PR would hand the conflict to ${agent:-a new conflict fixer}"; exit 0; }
task_text="PR #$PR (branch $branch) conflicts with main. git fetch; git rebase origin/main.
Resolve every conflict by intent: keep both sides' changes unless they truly contradict (then main wins and say so in the PR).
For work/graph.json take main's version, then re-add only the tasks / milestones this branch adds (new ids): never change main's statuses or protected fields. Tasks the branch moved to work/archive/graph-*.json stay out of graph.json.
Fix anything main renamed or moved that this branch uses. Then run \`$CHECK_PRE_PUSH_CMD\` until green, push with
--force-with-lease, and comment 'rebased: <summary of what you resolved>' on the PR. Do not merge. Follow $(prompt_ref builder) quality rules."
if [[ -n "${agent:-}" ]]; then
  paseo_send "$agent_host" "$agent" "$task_text" >/dev/null \
    && gh pr comment "$PR" --body "Merge conflict with main: relayed to the PR's own agent. $marker" >/dev/null \
    && log "rebase: PR #$PR conflict relayed to its idle agent $agent"
  exit 0
fi
WT=$(workspace_title fixer "pr$PR" "conflict")
on=$(pick_host fixer "$(task_of_branch "$branch")") || { log "rebase: PR #$PR no host for a conflict fixer ($on)"; exit 0; }
paseo_launch "$WT" --on "$on" --title "$PROJECT: pr$PR fixer PR #$PR conflict" --provider "$FIXER_PROVIDER" --mode build \
  --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode checkout-pr --pr-number "$PR" \
  --label role=fixer --label "pr=$PR" --env "AGENT_ID=conflict-pr$PR" \
  "You are conflict-pr$PR (role: fixer). $task_text" >/dev/null \
  && gh pr comment "$PR" --body "Merge conflict with main: started a conflict fixer. $marker" >/dev/null \
  && log "rebase: PR #$PR conflict fixer started"
