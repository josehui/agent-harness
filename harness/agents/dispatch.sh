#!/usr/bin/env bash
# Start builder agents on ready tasks, within the concurrency budget.
# Usage: scripts/agents/dispatch.sh [--tiers T2,T3] [--max N] [--dry-run]
#        scripts/agents/dispatch.sh --task <ID>   force-start one todo task (Director: skips tier,
#        file-overlap, WIP and budget checks; deps must still be done, main must be green)
# Main red: one fix-main agent, and builders still start; touch ~/.<project>/state/pause-on-red = fixer only.
source "$(dirname "$0")/_common.sh"

TIERS="$AUTO_TIERS"; MAX="$BUILDER_CAP"; DRY=0; ONE=""; declare -A LATE=(); LATE_STARTED=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --tiers) TIERS="$2"; shift 2;;
    --max) MAX="$2"; shift 2;;
    --dry-run) DRY=1; shift;;
    --task) ONE="$2"; shift 2;;
    *) echo "ERROR dispatch: unknown arg $1" >&2; exit 2;;
  esac
done

cd "$REPO_ROOT"
git pull -q --rebase 2>/dev/null || true

state=$(main_ci_state); RED_NOTE=""; RED_PROMPT=""
[[ "$state" == rerun ]] && log "main CI failed once: re-run running, dispatch goes on"
if [[ "$state" == infra ]]; then
  log "main CI did not run (no runner / Actions down) — starting nothing; check the runner or Actions billing"
  exit 0
fi
if [[ "$state" == red ]]; then
  # pause-dispatch stops this too.
  switch_on pause-dispatch && { log "main is RED, but dispatch paused ($SWITCH_DIR/pause-dispatch)"; exit 0; }
  head=$(git rev-parse --short origin/main 2>/dev/null || echo unknown)
  # builders go on while main is red (merges stay paused: require_green_main). pause-on-red = old stop-all.
  RED_NOTE=" (main red)"
  switch_on pause-on-red && RED_NOTE=""
  if [[ -n "$RED_NOTE" ]]; then log "main is RED at $head — starting one fix-main agent, builders go on"
  else log "main is RED at $head — starting one fix-main agent instead of builders (pause-on-red)"; fi
  # One per red commit, not one per *running* fixer: an idle fixer still counts.
  # Only one fix-main agent at all : live by name OR by label task=main.
  if (( ! DRY )) && ! jq -es '[(.[0] // [])[] | select((.name // "") | test("main fixer"))] + (.[1] // [])
         | map(select(.status != "closed" and .status != "error")) | length > 0' \
         <(paseo_ls_all 2>/dev/null || echo '[]') <(paseo_ls_all --label role=fixer --label task=main 2>/dev/null || echo '[]') >/dev/null \
       && [[ ! -f "$SWITCH_DIR/main-fixer-$head" ]]; then
    mkdir -p "$SWITCH_DIR"; touch "$SWITCH_DIR/main-fixer-$head"
    if ! on=$(pick_host fixer); then log "main fixer: not started (no host: $on)"
    elif paseo_launch "🔧 main fix · restore green CI" --on "$on" --title "$PROJECT: main fixer" --provider "$FIXER_PROVIDER" --mode build --cwd "$PASEO_PROJECT_ROOT" \
      --new-workspace worktree --worktree-mode branch-off --new-branch "fix/main-$(date +%Y%m%d%H%M)" --base origin/main \
      --label role=fixer --label task=main --env AGENT_ID=fixer-1 \
      "You are fixer-1. CI on main is red. Follow $(prompt_ref builder) but your task is: make main green with the smallest correct fix. Do not weaken tests. Open a PR titled 'fix: restore green main'." >/dev/null; then
      log "main fixer started at $head"
    else log "main fixer: not started (launch failed)"; fi
  fi
  [[ -z "$ONE" ]] || { echo "ERROR dispatch: main is red, not starting $ONE" >&2; exit 2; }
  [[ -n "$RED_NOTE" ]] || exit 0
  RED_PROMPT=" Main is red at $head; a fix-main agent owns it: do your task, don't fix main, whatever the prompt says about a red main."
fi

if [[ -n "$ONE" ]]; then
  st=$(python3 scripts/graph.py show "$ONE" 2>/dev/null | jq -r '.status // empty' 2>/dev/null || true)
  [[ -n "$st" ]] || { echo "ERROR dispatch: unknown task $ONE" >&2; exit 2; }
  [[ "$st" == todo ]] || { echo "ERROR dispatch: $ONE is $st, not todo (set it to todo first)" >&2; exit 2; }
  open_deps=$(python3 scripts/graph.py deps-open "$ONE")
  [[ -z "$open_deps" ]] || { echo "ERROR dispatch: $ONE deps not done: $open_deps" >&2; exit 2; }
  # Status stays todo until the builder claims, so a double start would launch a duplicate builder.
  why=$(builder_may_start "$ONE") || { echo "ERROR dispatch: $why" >&2; exit 2; }
  IDS=("$ONE")
else
switch_on pause-dispatch && { log "dispatch paused ($SWITCH_DIR/pause-dispatch)"; exit 0; }

# WIP limits: review is the bottleneck, so don't pile up PRs nobody can merge.
# Only the owner's PRs count: a stranger opening PRs must not stall dispatch.
MINE=$(gh pr list --state open --json number,author -q ".[] | select(.author.login == \"$(my_login)\") | .number" 2>/dev/null || true)
OPEN=$(wc -w <<<"$MINE")
(( OPEN < MAX_OPEN_PRS )) || { log "WIP limit: $OPEN open PRs (max_open_prs=$MAX_OPEN_PRS)"; exit 0; }
DIR_OPEN=0
for n in $MINE; do
  [[ "$(python3 scripts/merge_policy.py classify --pr "$n" --json | jq -r .lane)" == "director" ]] && DIR_OPEN=$((DIR_OPEN + 1))
done
(( DIR_OPEN < MAX_OPEN_DIRECTOR_PRS )) || { log "WIP limit: $DIR_OPEN PRs waiting on the Director (max $MAX_OPEN_DIRECTOR_PRS)"; exit 0; }

ACTIVE=$(running_with_label builder)
SLOTS=$(( MAX - ACTIVE ))
(( SLOTS > 0 )) || { log "budget full ($ACTIVE builders running)"; exit 0; }

# A task in review holds others only on the files its open PR changes (no listing: on all it planned to touch).
HELD_FILE="$SWITCH_DIR/overlap-held.json"  # {task: epoch since when overlap holds it}
ARGS=(next --parallel "$SLOTS" --loop "$HELD_FILE"); [[ -n "$TIERS" ]] && ARGS+=(--tiers "$TIERS")
PLAN=$({ gh pr list --state open --limit 100 --json number,files 2>/dev/null || true; } | python3 scripts/graph.py "${ARGS[@]}") \
  || { log "ERROR dispatch: graph next failed: ${PLAN##*$'\n'}"; exit 0; }
(( DRY )) || { mkdir -p "$SWITCH_DIR"; jq -c .since <<<"$PLAN" >"$HELD_FILE"; }
HELD=$(jq -r .held <<<"$PLAN"); [[ -z "$HELD" ]] || log "$HELD"
mapfile -t IDS < <(jq -r '.start[], .late[].id' <<<"$PLAN")
while IFS=$'\t' read -r i why; do LATE[$i]="$why"; done < <(jq -r '.late[] | [.id, .why] | @tsv' <<<"$PLAN")
(( ${#IDS[@]} > 0 )) || { [[ -n "$HELD" ]] || log "no ready tasks${TIERS:+ for $TIERS}"; exit 0; }
fi

for ID in "${IDS[@]}"; do
  late="${LATE[$ID]:-}"
  [[ -z "$late" || -z "$LATE_STARTED" ]] || break  # one a pass; the next in line only when this one could not start
  why=$(builder_may_start "$ID") || { log "$why"; continue; }
  N=$(date +%s | tail -c 5)
  AGENT="b-${ID}-${N}"
  SLUG=$(python3 scripts/graph.py show "$ID" | jq -r '.title' | tr 'A-Z' 'a-z' | tr -cs 'a-z0-9' '-' | cut -c1-30 | sed 's/-$//')
  PROMPT="You are agent $AGENT (role: builder). Your task is $ID. Follow $(prompt_ref builder) exactly.$RED_PROMPT Claim it first with: python3 scripts/graph.py claim $ID --agent $AGENT"
  WT=$(workspace_title builder "$ID")
  CMD=(--title "$PROJECT: $ID builder" --provider "$BUILDER_PROVIDER" --mode build --cwd "$PASEO_PROJECT_ROOT"
       --new-workspace worktree --worktree-mode branch-off --new-branch "t/$ID-$SLUG" --base origin/main
       --label role=builder --label "task=$ID" --env "AGENT_ID=$AGENT" "$PROMPT")
  on=$(pick_host builder "$ID") || { log "no host for $ID ($on)"; continue; }
  LAUNCHED_HOSTS+=" $on"
  if (( DRY )); then echo "[$WT${on:+ @$on}] agent run ${CMD[*]:0:12} ...${late:+ ($late)}"; LATE_STARTED="$late"
  elif paseo_launch "$WT" --on "$on" "${CMD[@]}" >/dev/null; then builder_started "$ID" "$AGENT"; log "builder started: $ID ($AGENT) — $WT${on:+ on $on}$RED_NOTE${late:+ — $late}"; LATE_STARTED="$late"; fi
done
