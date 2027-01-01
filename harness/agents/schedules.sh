#!/usr/bin/env bash
# Install the recurring Paseo schedules (idempotent by name). Run once after M0 merges.
# Usage: scripts/agents/schedules.sh [--dry-run] [--tz Europe/Paris] [--only name,name]
# Night-shift tiers come from [agents].night_tiers (never hard-coded: tier numbering can change).
source "$(dirname "$0")/_common.sh"

[[ "$RUNNER" == paseo ]] || { echo "ERROR schedules: these are Paseo schedules, and the runner is $RUNNER" >&2; exit 2; }
DRY=0; TZ_NAME="${HARNESS_TZ:-UTC}"; ONLY=""
while [[ $# -gt 0 ]]; do
  case "$1" in --dry-run) DRY=1; shift;; --tz) TZ_NAME="$2"; shift 2;; --only) ONLY=",$2,"; shift 2;; *) shift;; esac
done

existing=$(paseo schedule ls --json 2>/dev/null | jq -r '.[].name // empty' || true)

add() {  # name cron provider prompt [tz]
  local name="$1" cron="$2" provider="$3" prompt="$4" tz="${5:-$TZ_NAME}"
  [[ -z "$ONLY" || "$ONLY" == *",${name#"$PROJECT-"},"* ]] || return 0
  if grep -qx "$name" <<<"$existing"; then log "exists: $name"; return; fi
  local effort="$BUILDER_THINKING"
  if [[ "$provider" == "$REVIEWER_PROVIDER" ]]; then effort="$REVIEWER_THINKING"; fi
  local CMD=(paseo schedule create --name "$name" --cron "$cron" --timezone "$tz" --provider "$provider"
             ${effort:+--thinking "$effort"} --mode build --cwd "$PASEO_PROJECT_ROOT" "$prompt")
  if (( DRY )); then printf '%q ' "${CMD[@]}"; echo; else "${CMD[@]}" >/dev/null; log "created: $name ($cron $tz)"; fi
}

# The brief agent stays visible in Paseo (reap.sh only archives "<project>: <ID|prN> …" agents) so the
# Director reads it in the app; its first line is a title, so it's easy to find in the list.
add "$PROJECT-morning-brief" "0 7 * * *" "$REVIEWER_PROVIDER" \
  "📰 $PROJECT morning brief. Follow $(prompt_ref morning_brief). Read-only. Start your reply with '📰 $PROJECT brief <date>'."

add "$PROJECT-night-shift" "0 1 * * *" "$BUILDER_PROVIDER" \
  "Run: bash harness/agents/dispatch.sh --tiers $NIGHT_TIERS --max 2 && bash harness/agents/review.sh --pending. Then report which agents you started. Do nothing else."

# The merge loop is deterministic bash (no LLM needed), so it runs from cron, not a Paseo
# agent: cheaper, and it can't be "talked out of" a rule. Installed by scripts/agents/merge_loop.sh --install.

add "$PROJECT-gardener" "0 3 * * 0" "$BUILDER_PROVIDER" \
  "You are the gardener. Follow $(prompt_ref gardener)."
