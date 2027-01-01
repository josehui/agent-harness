#!/usr/bin/env bash
# Drive the T0/T1 contract round-trip so nobody has to relay messages by hand:
#
#   builder pushes work/contracts/<ID>.md (no "## Review" verdict yet)  → start a contract reviewer
#   reviewer writes CONTRACT CHANGES  (or T1 CONTRACT APPROVED)         → send verdict to the builder
#   T0 + reviewer CONTRACT APPROVED, no "DIRECTOR APPROVED" line         → listed as "needs you" (dashboard/brief)
#
# State lives in the contract file on the task branch (origin/t/<ID>-…), so this survives agents dying.
# A marker per (task, verdict hash) in ~/.<project>/state/contracts/ makes each relay happen once.
# Usage: contracts.sh [--dry-run]    (merge_loop runs it every cycle)
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1
STATE_DIR="$HOME/.$PROJECT/state/contracts"; mkdir -p "$STATE_DIR"

git fetch -q origin 2>/dev/null || true

ensure_reviewer() {  # ensure_reviewer <id> <ref> <why>: exactly one running contract reviewer
  if paseo_ls_all --label role=reviewer --label "task=$1" 2>/dev/null \
       | jq -e '[.[] | select(.status=="running" and (.name|test("contract")))] | length > 0' >/dev/null; then
    log "contracts: $1 contract under review"
  elif (( DRY )); then
    log "contracts: $1 would start contract reviewer ($2, $3)"
  else
    if bash "$AGENTS_DIR/review.sh" --contract "$1" --ref "$2" >/dev/null; then log "contracts: $1 contract reviewer started ($2, $3)"; fi
  fi
}

# claimed (not yet in review) T0/T1 tasks
mapfile -t TASKS < <(python3 scripts/graph.py ids --status claimed --tiers T0,T1 --with-tier)
(( ${#TASKS[@]} )) || { log "contracts: no claimed T0/T1 tasks"; exit 0; }

for line in "${TASKS[@]}"; do
  ID="${line% *}"; TIER="${line#* }"
  ref=$(git for-each-ref --format='%(refname:short)' "refs/remotes/origin/t/$ID-*" "refs/remotes/origin/t/$ID" | head -1)
  if [[ -z "$ref" ]]; then log "contracts: $ID claimed but no branch pushed yet"; continue; fi
  body=$(git show "$ref:work/contracts/$ID.md" 2>/dev/null || true)
  if [[ -z "$body" ]]; then log "contracts: $ID branch has no work/contracts/$ID.md yet"; continue; fi

  # Drop HTML comments first: the template's `<!-- reviewer writes CONTRACT APPROVED or CONTRACT
  # CHANGES ... -->` placeholder was read as a CHANGES verdict.
  # Only lines that start with the words count, for the verdict, the sign-off and the relay key alike.
  verdict_lines=$(contract_review <<<"$body" | contract_verdicts)
  verdict=$(grep '^CONTRACT' <<<"$verdict_lines" | tail -1 || true)
  director_ok=$(grep -c '^DIRECTOR' <<<"$verdict_lines" || true)

  body_hash=$(printf '%s' "$body" | sha256sum | cut -c1-12)
  if [[ -z "$verdict" ]]; then ensure_reviewer "$ID" "$ref" "first review"; continue; fi

  # Key the relay on the verdict lines only (each CONTRACT APPROVED/CHANGES, DIRECTOR APPROVED, in
  # order), not the whole section: builders add notes under ## Review when resubmitting, which made
  # the old CHANGES look new → re-relayed, and the resubmission was never re-reviewed.
  verdicts=$(tr '\n' '|' <<<"$verdict_lines")
  mark="$STATE_DIR/$ID-v-$(printf '%s' "$verdicts" | sha256sum | cut -c1-12)"
  if [[ -f "$mark" ]]; then
    # Verdict already relayed. If the builder pushed a revised contract since (body changed but the
    # last verdict is still the old CHANGES), it's a resubmission → re-review.
    if [[ "$verdict" == "CONTRACT CHANGES" && "$(cat "$mark")" != "$body_hash" ]]; then
      ensure_reviewer "$ID" "$ref" "resubmitted"
    elif [[ ! -s "$mark" ]] || ! paseo_ls_all --label role=builder --label "task=$ID" 2>/dev/null \
           | jq -e '[.[] | select(.status != "closed" and .status != "error")] | length > 0' >/dev/null; then
      # Relayed to nobody (empty marker) or the builder has
      # since died: forget the marker so the block below starts a resume builder.
      rm -f "$mark"; log "contracts: $ID $verdict relayed but no live builder — resuming"
    else
      log "contracts: $ID $verdict already relayed"
    fi
    [[ -f "$mark" ]] && continue
  fi

  builder=$(paseo_ls_all --label role=builder --label "task=$ID" 2>/dev/null \
    | jq -r '[.[] | select(.status != "closed" and .status != "error")] | first // empty | "\(.id)\t\(.host // "")"')
  bhost="${builder#*$'\t'}"; builder="${builder%%$'\t'*}"

  # Build T0 suffixes as plain variables: an inline `[[ T0 ]] && echo` substitution returns 1
  # for T1 and silently kills the script under set -e.
  t0_needs=""; t0_both=""
  if [[ $TIER == T0 ]]; then t0_needs=" and DIRECTOR APPROVED"; t0_both=" (reviewer + Director)"; fi
  case "$verdict:$TIER:$director_ok" in
    "CONTRACT CHANGES:"*)
      msg="Contract review for $ID is back: CONTRACT CHANGES. Read the '## Review' section of work/contracts/$ID.md on $ref (git fetch first), address every item in the contract, push, and end your turn: the next verdict is brought to you. Do not start coding until CONTRACT APPROVED${t0_needs}." ;;
    "CONTRACT APPROVED:T1:"*|"CONTRACT APPROVED:T0:"[1-9]*)
      msg="Contract for $ID is APPROVED${t0_both}. git fetch, read '## Review' in work/contracts/$ID.md on $ref for any notes, then implement per builder.md." ;;
    "CONTRACT APPROVED:T0:0")
      log "contracts: $ID (T0) reviewer approved — waiting for Director (add a 'DIRECTOR APPROVED' line under ## Review)"
      continue ;;
  esac

  if [[ -z "$builder" ]]; then
    # Builder died/was archived while waiting. dispatch only starts `todo` tasks, so resume here
    # on the existing branch (the task stays claimed). builder_may_start: one per task, cooldown.
    why=$(builder_may_start "$ID") || { log "contracts: $why"; continue; }
    if (( DRY )); then log "contracts: $ID would start a resume builder on $ref"; continue; fi
    AGENT="b-$ID-r$(date +%s | tail -c 5)"
    on=$(pick_host builder "$ID") || { log "contracts: no host for $ID resume builder ($on)"; continue; }
    paseo_launch "$(workspace_title builder "$ID" resume)" --on "$on" --title "$PROJECT: $ID builder" --provider "$BUILDER_PROVIDER" \
      --mode build --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode checkout-branch --branch "${ref#origin/}" \
      --label role=builder --label "task=$ID" --env "AGENT_ID=$AGENT" \
      "You are agent $AGENT (role: builder), resuming task $ID (already claimed; do not claim again) on branch ${ref#origin/}. Follow $(prompt_ref builder). $msg" >/dev/null \
      || continue  # failure logged by paseo_launch; no relay marker, so the next pass retries
    builder_started "$ID" "$AGENT"; log "contracts: $ID $verdict — no live builder, started resume builder $AGENT"
  elif (( DRY )); then
    log "contracts: $ID would relay $verdict to builder $builder"
    continue
  else
    paseo_send "$bhost" "$builder" "$msg" >/dev/null \
      && log "contracts: $ID $verdict relayed to builder $builder"
  fi
  printf '%s' "$body_hash" > "$mark"
done
