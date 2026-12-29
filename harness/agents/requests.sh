#!/usr/bin/env bash
# Triage loop for user requests filed as issues. Open `<project>-request` issues without `triaged` go, in one
# batch, to ONE triage agent (planner role, the `triage` prompt): it plans, answers, dedupes or fixes
# them and labels each one `triaged`. Starts when any waiting issue is severity:blocker, or >= BATCH wait,
# or the oldest has waited >= WAIT_MIN. Each issue is handed off once; still untriaged RETRY_MIN later, it is
# handed again and listed as stale (dashboard "Needs you"), as are open issues labelled needs-director.
# A needs-director issue whose newest repo-owner comment starts with `/decide` loses needs-director + triaged
# (once per comment id), so the next triage batch acts on the Director's decision.
# State: ~/.<project>/state/requests.json {handed: {"<n>": epoch}, waiting, stale, director, options: {"<n>":
# first line of the newest owner comment}, questions: {"<n>": that comment on one line}, decided: [comment ids], at}.
# Opt-in: a project without a triage prompt has no request loop, and this script does nothing.
# Usage: requests.sh [--dry-run]   (merge_loop runs it every pass)
source "$(dirname "$0")/_common.sh"
[[ -f "$PROMPTS/triage.md" || -f "$AGENTS_DIR/../prompts/triage.md" ]] || exit 0
cd "$REPO_ROOT"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1
ST="$SWITCH_DIR/requests.json"; LABEL="$PROJECT-request"

mkdir -p "$SWITCH_DIR"

# Director decisions: an owner `/decide` comment newer than every other owner comment (triage's question, posted
# under the same login) re-queues the issue. Before the main list, so this pass already sees it untriaged.
dir=$(gh issue list --label "$LABEL" --label needs-director --state open --limit 50 --json number,comments \
  2>/dev/null) || { log "requests: gh unavailable"; exit 0; }
requeue=$(DIR="$dir" python3 - "$ST" "$(my_login)" <<'PY'
import json, os, sys
st, me = sys.argv[1], sys.argv[2]
try:
    s = json.load(open(st))
except (OSError, ValueError):
    s = {}
seen, options, questions = set(s.get("decided", [])), {}, {}
for i in json.loads(os.environ["DIR"]):
    own = [c for c in i["comments"] if me and (c.get("author") or {}).get("login") == me
           and not c["body"].startswith("re-queued for triage")]
    if not own:
        continue
    last = own[-1]
    if last["body"].lstrip().startswith("/decide"):
        if last["id"] not in seen:
            print(f"{i['number']}\t{last['id']}")
    else:
        options[str(i["number"])] = (last["body"].strip().splitlines() or [""])[0][:160]
        questions[str(i["number"])] = " ".join(last["body"].split())[:600]  # ask_director.sh sends it whole
s["options"], s["questions"] = options, questions
json.dump(s, open(st, "w"))
PY
) || { log "ERROR requests: cannot read /decide comments"; requeue=""; }
while IFS=$'\t' read -r n cid; do
  [[ -n "$n" ]] || continue
  if (( DRY )); then log "requests: would re-queue #$n (Director /decide)"; continue; fi
  gh issue edit "$n" --remove-label needs-director --remove-label triaged >/dev/null 2>&1 \
    || { log "WARN requests: cannot re-queue #$n"; continue; }
  gh issue comment "$n" --body "re-queued for triage with the Director's decision" >/dev/null 2>&1 || true
  jq --arg c "$cid" '.decided = ((.decided // []) + [$c])' "$ST" >"$ST.$$" && mv "$ST.$$" "$ST"
  log "requests: #$n re-queued for triage (Director /decide)"
done <<<"$requeue"

issues=$(gh issue list --label "$LABEL" --state open --limit 200 --json number,labels,createdAt 2>/dev/null) \
  || { log "requests: gh unavailable"; exit 0; }

# prints "go <n>…" or "wait <why>"; rewrites $ST (handed drops issues that got triaged or closed)
plan=$(ISSUES="$issues" python3 - "$ST" "$(date +%s)" "${HARNESS_REQUESTS_BATCH:-3}" "${HARNESS_REQUESTS_WAIT_MIN:-60}" \
  "${HARNESS_REQUESTS_RETRY_MIN:-360}" <<'PY'
import json, os, sys
from datetime import datetime
st, now, batch, wait, retry = sys.argv[1], int(sys.argv[2]), *map(int, sys.argv[3:])
try:
    old = json.load(open(st))
except (OSError, ValueError):
    old = {}
handed = old.get("handed", {})
issues = json.loads(os.environ["ISSUES"])
labels = {i["number"]: {lb["name"] for lb in i["labels"]} for i in issues}
age = {i["number"]: (now - datetime.fromisoformat(i["createdAt"].replace("Z", "+00:00")).timestamp()) / 60 for i in issues}
waiting = sorted(n for n, ls in labels.items() if "triaged" not in ls)
handed = {k: v for k, v in handed.items() if int(k) in waiting}
stale = [n for n in waiting if str(n) in handed and now - handed[str(n)] >= retry * 60]
fresh = [n for n in waiting if str(n) not in handed or n in stale]
why = ("" if not fresh else "stale" if stale else "blocker" if any("severity:blocker" in labels[n] for n in fresh)
       else f"{len(fresh)} waiting" if len(fresh) >= batch else f"oldest {age[max(fresh, key=age.get)]:.0f} min"
       if max(age[n] for n in fresh) >= wait else "")
director = sorted(n for n, ls in labels.items() if "needs-director" in ls)
json.dump({"handed": handed, "waiting": waiting, "stale": stale, "director": director, "at": now,
           "options": old.get("options", {}), "questions": old.get("questions", {}),
           "decided": old.get("decided", [])}, open(st, "w"))
print(f"go {' '.join(map(str, fresh))}" if why else f"wait {len(waiting)} waiting, {len(fresh)} not handed off")
PY
) || { log "ERROR requests: cannot read issues or $ST"; exit 0; }
[[ "$plan" == go* ]] || { log "requests: $plan"; exit 0; }
read -ra nums <<<"${plan#go }"
switch_on pause-dispatch && { log "requests: ${#nums[@]} to triage, dispatch paused"; exit 0; }

triage=$(paseo_ls_all --label role=planner --label task=requests 2>/dev/null || echo '[]')
if jq -e '[.[] | select(.status == "running")] | length > 0' <<<"$triage" >/dev/null 2>&1; then
  log "requests: triage agent still running; #${nums[*]} wait for the next one"; exit 0
fi
refs=$(printf '#%s ' "${nums[@]}"); refs="${refs% }"
AGENT="triage-$(date +%s | tail -c 5)"
PROMPT="You are agent $AGENT (role: triage). Triage the $PROJECT requests $refs. Follow $(prompt_ref triage) exactly."
if (( DRY )); then log "requests: would start a triage agent for $refs"; exit 0; fi
# finished (idle) triage agents: reap.sh keeps them (their 'task' is never done in the graph)
while IFS=$'\t' read -r id host; do
  [[ -n "$id" ]] && paseo_archive "$host" "$id" >/dev/null 2>&1 || true
done < <(jq -r '.[] | select(.status == "idle") | [.id, (.host // "-")] | @tsv' <<<"$triage" 2>/dev/null)
on=$(pick_host planner) || { log "requests: no host ($on)"; exit 0; }
paseo_launch "🗺 requests triage · $refs" --on "$on" --title "$PROJECT: requests triage" --provider "$PLANNER_PROVIDER" \
  --mode build --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode branch-off \
  --new-branch "plan/requests-$(date +%Y%m%d%H%M)" --base origin/main \
  --label role=planner --label task=requests --env "AGENT_ID=$AGENT" "$PROMPT" >/dev/null || exit 0
jq --argjson at "$(date +%s)" '.handed += ($ARGS.positional | map({(.): $at}) | add)' "$ST" --args "${nums[@]}" >"$ST.$$" \
  && mv "$ST.$$" "$ST"
log "requests: triage agent $AGENT started for $refs"
