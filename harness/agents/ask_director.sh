#!/usr/bin/env bash
# Ask the Director in Paseo instead of waiting for a look at the dashboard: the waits the dashboard lists under "Needs you"
# (harness/dash collect → needs_you) go, batched, to ONE dedicated agent "<project>: Director inbox" (label
# role=inbox, on [agents] director_host, cwd project.paseo_root), never to their own chat. It shows the batch
# and applies the reply (role prompt `inbox`). One outstanding batch: nothing more is sent until the reply
# (a user message in the inbox newer than the batch, or the inbox ran `python3 -m harness.dash.asks answered`);
# new waits accumulate into the next batch. No inbox (none yet, or archived) → started with the batch.
# reap.sh never archives it. Off: [agents] inbox = false (.harness.toml).
# State: ~/.<project>/state/director-asks.json (harness/dash/asks.py). Usage: ask_director.sh (merge_loop, every pass)
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"

{ read -r on; read -r host; } < <(hcfg agents.inbox; hcfg agents.director_host) || true
[[ "${on:-}" == true && "$RUNNER" == paseo ]] || exit 0  # needs a chat: without Paseo, `harness status` and the dashboard list the waits
asks() { PYTHONPATH="$REPO_ROOT" python3 -m harness.dash.asks "$@"; }
# the live inbox: oldest if ever more than one; archived (not listed) and down hosts don't count. `closed` does:
# Paseo unloads an agent after ~1 h idle and a send wakes it (skipping it started a new inbox every hour)
agents=$(paseo_ls_all --label role=inbox 2>/dev/null) || { log "ask_director: paseo unavailable"; exit 0; }
IFS=$'\t' read -r id status replied < <(jq -r '[.[] | select(.labels.role == "inbox" and (.host_down | not))] | sort_by(.createdAt) | first // {}
  | [.id // "", .status // "", .lastUserMessageAt // ""] | @tsv' <<<"$agents") || true
# busy (the Director is talking to it, or it is applying the reply): a send now would queue behind that turn
[[ "${status:-}" == running ]] && exit 0
msg=$(asks plan "${id:-}" "${replied:-}") || { log "ERROR ask_director: cannot collect the waits"; exit 0; }
[[ -n "$msg" ]] || exit 0
n=$(grep -c '^[0-9]*\. ' <<<"$msg")
if [[ -n "${id:-}" ]]; then
  # queue: never interrupt (a sender without PASEO_AGENT_ID defaults to interrupt)
  px "${host:-}" send "$id" --no-wait --behavior queue "$msg" >/dev/null 2>&1 && ok=1
else
  id=new  # its id is read back from the listing next pass
  # builder's provider, not the planner's: it follows the dashboard's runtime model picker (planner has no entry there)
  paseo_launch "📥 Director inbox" --on "${host:-}" --title "$PROJECT: Director inbox" --provider "$BUILDER_PROVIDER" \
    --mode build --cwd "$PASEO_PROJECT_ROOT" --label role=inbox \
    "You are the $PROJECT Director inbox. Follow $(prompt_ref inbox). First batch:"$'\n\n'"$msg" >/dev/null && ok=1
fi
if [[ -n "${ok:-}" ]]; then
  asks sent "$id" && log "ask_director: asked the Director about $n item(s) (inbox $id)"
else
  asks failed && log "ask_director: send FAILED (inbox ${id}${host:+ on $host}); retrying every pass"
fi
exit 0
