#!/usr/bin/env bash
# Recover "orphaned" claims: a task is `claimed`, has no open PR, and no live agent is working on it
# (its builder's session ended). Nothing else resumes these: dispatch only starts `todo` tasks and
# contracts.sh only handles T0/T1 contract waits.
#
# For each orphan, after a grace period (the claim, branch or last agent is older than GRACE_MIN):
#   1. local worktree on t/<ID>-… with commits not on origin → push them (never force);
#      push fails → log and retry next cycle (never reset: the commits exist only locally)
#   2. a pushed branch exists → start a resume builder on it (marker file per branch head; one retry
#      if it dies without committing, then needs-human)
#   3. no branch and no commits anywhere → set the task back to `todo` so dispatch restarts it;
#      a local t/<ID> worktree but nothing pushed → needs-human (a fresh builder would collide)
# T0/T1 tasks still waiting on a contract verdict are left to contracts.sh.
# Agent hosts: agents on a down host count as live for host_down_grace_min, then their task is an
# orphan here and resumes on another host. Before that launch a lease (agent, host, branch tip) is written;
# no lease, no launch. A worktree on a remote host is read over ssh; when it can't be read, nothing is
# reset and no needs-human is set (unknown is never clean).
# Usage: orphans.sh [--dry-run]   (merge_loop runs it every cycle, before reap.sh)
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1
GRACE_MIN="${HARNESS_ORPHAN_GRACE_MIN:-30}"
STATE_DIR="$HOME/.$PROJECT/state/orphans"; mkdir -p "$STATE_DIR"

agents=$(paseo_ls_all 2>/dev/null) || { log "orphans: paseo unavailable"; exit 0; }
known=""; (( HOSTS_ON )) && known=$(_hosts known 2>/dev/null || true)  # last listing per host (host id status cwd name)
open_heads=$(gh pr list --state open --json headRefName -q '.[].headRefName' 2>/dev/null) || { log "orphans: gh unavailable"; exit 0; }
git fetch -q origin 2>/dev/null || true
now=$(date +%s)

mapfile -t CLAIMED < <(python3 scripts/graph.py ids --status claimed --with-tier)
for line in "${CLAIMED[@]}"; do
  ID="${line% *}"; TIER="${line#* }"
  # someone is on it: any non-closed, non-error agent labelled task=<ID> (builder, fixer, reviewer)
  # (paseo ls --json has no labels; every launcher names agents "<project>: <ID> <role>…")
  if jq -e --arg p "$PROJECT: $ID " '[.[] | select(((.name // "") | startswith($p)) and .status != "closed" and .status != "error")]
         | length > 0' <<<"$agents" >/dev/null; then continue; fi
  ref=$(git for-each-ref --format='%(refname:short)' "refs/remotes/origin/t/$ID-*" "refs/remotes/origin/t/$ID" | head -1)
  branch="${ref#origin/}"
  [[ -n "$branch" ]] && grep -qx "$branch" <<<"$open_heads" && continue     # PR open: review/fix loop owns it

  # 1a. the task's last agent ran on another host: read its worktree there (ssh), never guess
  remote_unknown=0
  rline=$(awk -F'\t' -v p="$PROJECT: $ID " 'index($5, p) == 1' <<<"$known" | while IFS=$'\t' read -r h _ _ c _; do
            if host_is_remote "$h"; then printf '%s\t%s\n' "$h" "$c"; break; fi; done)
  if [[ -n "$rline" ]]; then
    rh="${rline%%$'\t'*}"; rc="${rline#*$'\t'}"
    if rbr=$(host_git "$rh" "$rc" branch --show-current 2>/dev/null) \
       && rahead=$(host_git "$rh" "$rc" rev-list --count "origin/$rbr..HEAD" 2>/dev/null); then
      if (( rahead > 0 )); then
        if (( DRY )); then log "orphans: $ID would push $rahead commit(s) from $rh:$rc"
        elif host_git "$rh" "$rc" push -q -u origin "HEAD:$rbr" >/dev/null 2>&1; then
          log "orphans: $ID pushed $rahead commit(s) from $rh ($rbr)"; git fetch -q origin 2>/dev/null || true
          ref="origin/$rbr"; branch="$rbr"
        else log "orphans: $ID push from $rh:$rc failed; retry next cycle"; continue; fi
      fi
    else
      remote_unknown=1; log "orphans: $ID worktree on $rh ($rc) cannot be read (host down or no ssh): no reset, resume only from a pushed branch"
    fi
  fi

  # 1. unpushed local commits in a Paseo worktree of this task
  wt=$(git worktree list --porcelain | awk -v id="$ID" '/^worktree /{w=$2} /^branch refs\/heads\/t\//{b=$2; sub("refs/heads/","",b); if (b ~ "^t/" id "(-|$)") print w "\t" b}' | head -1)
  if [[ -n "$wt" ]]; then
    wdir="${wt%%$'\t'*}"; wbr="${wt#*$'\t'}"
    ahead=$(git -C "$wdir" rev-list --count "origin/$wbr..HEAD" 2>/dev/null || git -C "$wdir" rev-list --count "origin/main..HEAD" 2>/dev/null || echo 0)
    if (( ahead > 0 )); then
      if (( DRY )); then log "orphans: $ID would push $ahead local commit(s) from $wdir"; branch="$wbr"; ref="$wbr"
      elif err=$(git -C "$wdir" push -q -u origin "HEAD:$wbr" 2>&1); then
        log "orphans: $ID pushed $ahead local commit(s) ($wbr)"
        git fetch -q origin 2>/dev/null; branch="$wbr"; ref="origin/$wbr"
      else
        # never fall through to the reset: the commits exist only in $wdir. Retry next cycle.
        log "orphans: $ID push failed from $wdir ($wbr): ${err//$'\n'/ }"; continue
      fi
    fi
  fi

  # grace period: newest of the branch tip / claim commit on main
  last=$(git log -1 --format=%ct "$ref" 2>/dev/null || true)
  [[ -z "$last" ]] && last=$(git log -1 --format=%ct --grep="claim $ID " origin/main 2>/dev/null || echo 0)
  # a future tip/mtime (clock stepped back, skewed host) counts as age 0, never negative: grace 0 = no wait
  age=$(( now - ${last:-0} )); (( age < 0 )) && age=0
  (( age >= GRACE_MIN * 60 )) || { log "orphans: $ID no live agent, within ${GRACE_MIN}m grace"; continue; }

  if [[ -z "$branch" ]] || ! git rev-parse -q --verify "$ref" >/dev/null; then
    if (( remote_unknown )); then log "orphans: $ID skipped: nothing pushed and its remote worktree is unknown"; continue; fi
    if [[ -n "$wt" ]]; then
      # a local t/<ID> worktree (maybe uncommitted work) would collide with a fresh builder's branch
      if (( DRY )); then log "orphans: $ID would set needs-human (local worktree $wdir, nothing pushed)"
      else python3 scripts/graph.py status "$ID" needs-human --reason "orphaned claim: local worktree $wdir, nothing pushed" >/dev/null \
        && log "orphans: $ID needs-human (local worktree $wdir, nothing pushed)"; fi
      continue
    fi
    # 3. nothing to resume from: hand the task back to dispatch
    if (( DRY )); then log "orphans: $ID would reset to todo (no branch, no live agent)"
    else python3 scripts/graph.py status "$ID" todo --reason "orphaned claim: builder ended before pushing" >/dev/null \
      && log "orphans: $ID reset to todo (builder ended before pushing anything)"; fi
    continue
  fi
  if [[ "$TIER" == T0 || "$TIER" == T1 ]] && git show "$ref:work/contracts/$ID.md" >/dev/null 2>&1 \
     && ! git show "$ref:work/contracts/$ID.md" | contract_released "$TIER"; then
    log "orphans: $ID contract not released yet — contracts.sh owns it"; continue
  fi

  # 2. resume per branch head: one retry if the resume builder dies without committing, then needs-human
  head=$(git rev-parse "$ref"); mark="$STATE_DIR/$ID-${head:0:12}"
  tries=0
  if [[ -f "$mark" ]]; then
    age=$(( now - $(stat -c %Y "$mark") )); (( age < 0 )) && age=0
    (( age < GRACE_MIN * 60 )) && { log "orphans: $ID resume builder already started for ${head:0:7}"; continue; }
    tries=$(cat "$mark"); tries=${tries:-1}
    if (( tries >= 2 )); then
      if (( DRY )); then log "orphans: $ID would set needs-human ($tries resume builders died on ${head:0:7})"
      else python3 scripts/graph.py status "$ID" needs-human --reason "orphaned claim: $tries resume builders ended without progress on $branch" >/dev/null \
        && log "orphans: $ID needs-human ($tries resume builders died on ${head:0:7})"; fi
      continue
    fi
  fi
  # one builder per task; cooldown = the grace, so the per-head retry rule above still works
  why=$(builder_may_start "$ID" "$GRACE_MIN") || { log "orphans: $why"; continue; }
  if (( DRY )); then log "orphans: $ID would start a resume builder on $branch"; continue; fi
  AGENT="b-$ID-o$(date +%s | tail -c 5)"
  on=$(pick_host builder "$ID") || { log "orphans: no host for $ID resume builder ($on)"; continue; }
  if (( HOSTS_ON )) && ! _hosts lease-write "$ID" --agent "$AGENT" --host "$on" --tip "$head"; then
    log "orphans: $ID lease not written: resume not started"; continue
  fi
  paseo_launch "$(workspace_title builder "$ID" resume)" --on "$on" --title "$PROJECT: $ID builder" --provider "$BUILDER_PROVIDER" \
    --mode build --cwd "$PASEO_PROJECT_ROOT" --new-workspace worktree --worktree-mode checkout-branch --branch "$branch" \
    --label role=builder --label "task=$ID" --env "AGENT_ID=$AGENT" \
    "You are agent $AGENT (role: builder), resuming task $ID (already claimed; do not claim again) on branch $branch. The previous builder's session ended before it opened a PR. Resume from branch tip $head (the lease): git fetch; check git ls-remote shows $head; your first push is git push --force-with-lease=$branch:$head; rebase onto origin/main; read work/contracts/$ID.md and the commits on the branch to see what's done; finish the remaining acceptance items; \`$CHECK_CMD\` and \`$CHECK_CI_CMD\` green; open the PR (gh pr create --fill) and set status in_review. Follow $(prompt_ref builder)." >/dev/null \
    || continue  # failure logged by paseo_launch; a last-task failure must not exit 1 (merge_loop would skip reap + dispatch)
  echo $((tries + 1)) >"$mark"; builder_started "$ID" "$AGENT"; log "orphans: $ID resume builder started on $branch ($AGENT, try $((tries + 1)))"
done
