#!/usr/bin/env bash
# Merge open PRs that the merge policy allows, mark their graph task done, and start
# reviewers for PRs that need one. Safe to run often (cron, Paseo schedule, by hand).
#
# Usage: scripts/agents/automerge.sh [--dry-run] [--pr N]
#
# A PR merges only if ALL hold:
#   global.automerge_enabled and not global.freeze; inside automerge_hours; under the daily cap;
#   main is green (if require_green_main; the owner's fix/main-* PR, which repairs a red main, is exempt
#   from this one only); every required CI check passed; no merge conflict
#   (conflicts go to rebase.sh: mechanical rebase, else a conflict-fixer agent);
#   lane=auto  -> merge
#   lane=agent -> merge only if the latest reviewer comment starts with APPROVE (and was
#                 posted after the last commit), or the Director added the fast-lane label
#   lane=director -> merge only with APPROVE and the Director's label director-approved, added after this version was
#                 pushed; never T0, money-path, irreversible, do-not-merge or needs-human: the Director merges by hand
#   only pr-guards red, because director-approved is missing -> reviewed and relayed as if green, never merged
#   draft -> never merged, rebased or reviewed; a reviewer's CHANGES on it still goes to fix_feedback.sh
#   Director relax switch (~/.<project>/state/director-relax.json, dashboard): scoped director rules count as
#   lane=agent until it expires (never money-path / harness-guards / T0). Such a PR needs APPROVE (fast-lane
#   does not count) and is merged with label merged-relaxed + a PR comment, for the Director to review later.
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"

DRY=0; ONLY=""
while [[ $# -gt 0 ]]; do
  case "$1" in --dry-run) DRY=1; shift;; --pr) ONLY="$2"; shift 2;; *) echo "ERROR automerge: unknown arg $1"; exit 2;; esac
done

pol() { python3 -c "import tomllib,sys;d=tomllib.load(open('config/merge_policy.toml','rb'));print(eval(sys.argv[1]))" "$1"; }

ENABLED=$(pol "d['global']['automerge_enabled']")
FREEZE=$(pol "d['global']['freeze']")
HOURS=$(pol "d['global'].get('automerge_hours','')")
TZN=$(pol "d['global'].get('timezone','UTC')")
CAP=$(pol "d['global'].get('max_automerges_per_day',20)")
GREEN=$(pol "d['global'].get('require_green_main',True)")
MARK_DONE=$(pol "d['post_merge'].get('mark_task_done',True)")
SKIP_LABEL=$(pol "d['overrides'].get('skip_review_label','fast-lane')")

blocked_reason=""
[[ "$ENABLED" == "True" ]] || blocked_reason="automerge_enabled=false"
[[ "$FREEZE" == "True" ]] && blocked_reason="freeze=true"
switch_on pause-automerge && blocked_reason="paused ($SWITCH_DIR/pause-automerge)"
if [[ -z "$blocked_reason" && -n "$HOURS" ]]; then
  now=$(TZ="$TZN" date +%H%M); from=${HOURS%-*}; to=${HOURS#*-}
  (( 10#$now >= 10#${from/:/} && 10#$now < 10#${to/:/} )) || blocked_reason="outside automerge_hours $HOURS $TZN"
fi
if [[ -z "$blocked_reason" ]]; then
  since=$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)
  n=$(gh pr list --state merged --search "merged:>=$since label:automerged" --json number -q 'length' 2>/dev/null || echo 0)
  (( n < CAP )) || blocked_reason="daily cap reached ($n/$CAP)"
fi
if [[ -z "$blocked_reason" && "$GREEN" == "True" ]] && ! main_is_green; then
  blocked_reason="main is red"
fi
[[ -n "$blocked_reason" ]] && log "auto-merge paused: $blocked_reason (reporting only)"
# expire/remove the relax switch, log set/expire once (never in --dry-run: it deletes the file)
(( DRY )) || { t=$(python3 -m harness.policy relax-tick 2>&1) || true; [[ -n "$t" ]] && log "$t"; }

# --- helpers ---------------------------------------------------------------------------
APPROVED_DIR="$SWITCH_DIR/approved"  # <PR> = "<head sha>\t<createdAt of the verdict given on it>"; harness/dash reads it too
verdict_sha() {  # verdict_sha <PR> <verdict createdAt> → the head that verdict was given on, or "" (unknown)
  local f="$APPROVED_DIR/$1" sha at
  [[ -f "$f" ]] || return 0
  IFS=$'\t' read -r sha at <"$f"; [[ "$at" == "$2" ]] && echo "$sha"; return 0
}
own_patch_id() {  # own_patch_id <sha>: patch-id of the PR's own changes (merge-base with origin/main..sha), indentation included
  local mb; mb=$(git merge-base origin/main "$1" 2>/dev/null) || return 1
  git diff "$mb" "$1" | git patch-id --verbatim | cut -d' ' -f1
}
same_own_patch() {  # same_own_patch <reviewed sha> <head>: true only when both are readable and equal (fail closed)
  git fetch -q origin main 2>/dev/null || true
  git cat-file -e "$1^{commit}" 2>/dev/null || git fetch -q origin "$1" 2>/dev/null || return 1
  git cat-file -e "$2^{commit}" 2>/dev/null || git fetch -q origin "$2" 2>/dev/null || return 1
  local a b; a=$(own_patch_id "$1") && b=$(own_patch_id "$2") || return 1
  [[ -n "$a" && "$a" == "$b" ]]
}
only_merged_main() {  # only_merged_main <reviewed sha> <head>: nothing since but merges of main, conflicts resolved or not
  git merge-base --is-ancestor "$1" "$2" 2>/dev/null || return 1  # also when a commit is not readable
  local own; own=$(git rev-list --no-merges "$1..$2" ^origin/main) && [[ -z "$own" ]]
}
director_approved() {  # director_approved <PR> <head> <info>: the Director's label was added on this version of the PR
  # Against the first check of the head, not the commit date: a commit can be made before the label and pushed after it.
  jq -e '[.labels[].name] | index("director-approved") != null' <<<"$3" >/dev/null || return 1
  local at first sha seen f="$APPROVED_DIR/director-$1"
  at=$(gh api "repos/{owner}/{repo}/issues/$1/events" --paginate 2>/dev/null | jq -rs --arg me "$me" '[.[][]
       | select(.event == "labeled" and .label.name == "director-approved" and .actor.login == $me) | .created_at] | max // ""') || return 1
  first=$(jq -r '[.statusCheckRollup[].startedAt // empty | select(startswith("0001") | not)] | min // ""' <<<"$3")
  [[ -n "$at" ]] || return 1
  if [[ -z "$first" || ! "$at" > "$first" ]]; then  # or on an older one, and only main was merged in since
    [[ -f "$f" ]] && IFS=$'\t' read -r sha seen <"$f" && [[ "$seen" == "$at" ]] && same_own_patch "$sha" "$2" || return 1
  fi
  mkdir -p "$APPROVED_DIR"; printf '%s\t%s\n' "$2" "$at" >"$f"
}
add_followup() {  # add_followup <PR> <task id> <line>: a todo T3 task on main naming the PR (APPROVE-WITH-FOLLOWUP)
  PYTHONPATH="$REPO_ROOT" python3 - "$1" "$2" "$3" "$CHECK_CMD" <<'PY'
import json, sys
from harness import graph
pr, tid, line, check = sys.argv[1], sys.argv[2], sys.argv[3].strip() or "follow-up", sys.argv[4]
for _ in range(3):
    if graph.git("fetch", "-q", "origin", "main").returncode:
        sys.exit("ERROR followup: cannot fetch origin/main")
    g, arch = graph.main_graph()
    by = graph.tasks_by_id(graph.combine(g, arch))  # an archived parent keeps its milestone/touches
    new = f"{tid or 'PR' + pr}-F{pr}"
    if new in by:
        print(f"{new} already exists"); sys.exit(0)
    parent = by.get(tid, {})
    g["tasks"].append({
        "id": new, "milestone": parent.get("milestone") or g["milestones"][-1], "title": line[:120], "tier": "T3",
        "deps": [], "status": "todo", "claimed_by": None, "pr": None,
        "acceptance": [line], "verify": [check], "touches": parent.get("touches", []),
        "notes": f"Follow-up from APPROVE-WITH-FOLLOWUP on PR #{pr}" + (f" ({tid})" if tid else "") + ".",
    })
    c = graph.commit_graph_on_main(json.dumps(g, indent=2) + "\n", f"chore(graph): {new} follow-up of #{pr}")
    if graph.git("push", "-q", "origin", f"{c}:refs/heads/main").returncode == 0:
        print(f"follow-up task {new} added (PR #{pr})"); sys.exit(0)
sys.exit("ERROR followup: push to main rejected 3 times")
PY
}
flaky_list_check() {  # every new line in config/flaky_tests.txt → one needs-human issue (the list can't grow silently)
  local seen="$SWITCH_DIR/flaky_tests.seen" t
  mkdir -p "$SWITCH_DIR"; touch "$seen"
  while read -r t; do
    [[ -n "$t" ]] || continue
    if (( DRY )); then log "flaky list: would open needs-human for $t"; continue; fi
    gh issue create --label needs-human --title "flaky test listed: $t" \
      --body "\`$t\` was added to config/flaky_tests.txt: red CI that fails only there is re-run once before a fixer. Fix the test and remove the line." >/dev/null \
      && echo "$t" >>"$seen" && log "flaky list: $t added → needs-human issue"
  done < <(grep -vE '^\s*(#|$)' config/flaky_tests.txt 2>/dev/null | sort -u | comm -23 - <(sort -u "$seen"))
}
stop_finished_fixers() {  # archive live fixers whose PR merged/closed: CI fixers by label pr=N, main fixers by fix/main-* PR
  local fx id host pr br cwd st
  fx=$(paseo_ls_all --label role=fixer 2>/dev/null || echo '[]')
  while IFS=$'\t' read -r id host pr cwd; do
    [[ -n "$id" ]] || continue
    if [[ -z "$pr" ]]; then  # main fixer: the PR whose head is its fix/main-* branch
      br=$(git -C "$cwd" branch --show-current 2>/dev/null || true)
      [[ "$br" == fix/main-* ]] || continue
      pr=$(gh pr list --state all --head "$br" --json number -q '.[0].number // empty' 2>/dev/null || true)
      [[ -n "$pr" ]] || continue
    fi
    st=$(gh pr view "$pr" --json state -q .state 2>/dev/null || true)
    [[ "$st" == MERGED || "$st" == CLOSED ]] || continue
    if (( DRY )); then log "fixer: would stop $id (PR #$pr $st)"; continue; fi
    paseo_archive "$host" --force "$id" >/dev/null 2>&1 && log "fixer: stopped $id (PR #$pr ${st,,})"
  # `paseo ls --json` has no labels: the PR comes from the name ("… fixer PR #N …"), main fixers have none
  done < <(jq -r '.[] | select(.status != "closed" and .status != "error")
           | [.id, (.host // "-"), ((.name // "") | (capture("PR #(?<n>[0-9]+)").n // "")), (.cwd // "" | sub("^~"; env.HOME))] | @tsv' <<<"$fx")
}
flaky_list_check
stop_finished_fixers

# Only the repo owner's PRs (= every agent PR: agents use the Director's gh login). A stranger's PR
# (if the repo is ever public) gets no reviewer, fixer or merge from the loop.
me=$(my_login); export HARNESS_PR_AUTHOR="$me"  # one lookup for this pass and the scripts it starts
if [[ -n "$ONLY" ]]; then PRS="$ONLY"
else PRS=$(gh pr list --state open --json number,author -q ".[] | select(.author.login == \"$me\") | .number"); fi
merged=0; waiting=""  # waiting = "<PR>\t<shared cause or empty>\t<note>" per green, approved, unmerged PR (stall alarm)
REPO_SLUG=$(git remote get-url origin 2>/dev/null | grep -oE 'github\.com[:/][^/]+/[^/]+$' | sed -E 's#^github\.com[:/]##; s#\.git$##' || true)
for PR in $PRS; do
  info=$(gh pr view "$PR" --json headRefName,headRefOid,mergeable,isDraft,commits,comments,labels,statusCheckRollup,author,isCrossRepository | own_comments)
  branch=$(jq -r .headRefName <<<"$info")
  cls=$(python3 scripts/merge_policy.py classify --pr "$PR" --json)
  lane=$(jq -r .lane <<<"$cls")
  why=$(jq -r '.reasons | join("; ")' <<<"$cls")
  relaxed=$(jq -r '.relaxed // [] | join(", ")' <<<"$cls")  # non-empty = director lane lifted by the relax switch

  # CI verdict: newest run per check (superseded CANCELLED runs ignored), status contexts and
  # check runs keyed separately. Logic: harness/ci_status.py
  ci=$(python3 scripts/ci_status.py <<<"$info")
  draft=$(jq -r .isDraft <<<"$info"); mergeable=$(jq -r .mergeable <<<"$info")
  last_commit=$(jq -r '.commits[-1].committedDate' <<<"$info")
  verdict=$(jq -r --arg t "$last_commit" '[.comments[] | select(.createdAt > $t) | .body
           | select(test("^(APPROVE|CHANGES:)"))] | last // "none" | split("\n")[0][0:40]' <<<"$info")
  # Newest verdict whatever its age: a push (the loop's own rebase included) makes `verdict` "none".
  open_changes=$(jq -r '[.comments[].body | select(test("^(APPROVE|CHANGES:)"))] | last // "" | startswith("CHANGES:")' <<<"$info")
  has_skip=$(jq -r --arg l "$SKIP_LABEL" '[.labels[].name] | index($l) != null' <<<"$info")
  head=$(jq -r '.headRefOid // ""' <<<"$info")
  tid=$(task_of_branch "$branch")
  # remember the head each verdict was given on (a later push rewrites commit dates)
  last_v=$(jq -r '[.comments[] | select(.body | test("^(APPROVE|CHANGES:)"))] | last // {} | "\(.createdAt // "")\t\(.body // "" | split("\n")[0][0:200])"' <<<"$info")
  if [[ "$verdict" != none && -n "$head" ]]; then mkdir -p "$APPROVED_DIR"; printf '%s\t%s\n' "$head" "${last_v%%$'\t'*}" >"$APPROVED_DIR/$PR"; fi
  rr_since=""  # approved sha the re-review starts from (review.sh --since)
  if [[ "$verdict" == none && -n "${last_v#*$'\t'}" ]]; then
    rr_since=$(verdict_sha "$PR" "${last_v%%$'\t'*}"); said="${last_v#*$'\t'}"; said="${said%%[: ]*}"
    # A CHANGES also stands after a merge with resolved conflicts: that answers no finding. An APPROVE does not.
    if [[ -n "$rr_since" ]] && { same_own_patch "$rr_since" "$head" \
         || { [[ "$said" == CHANGES ]] && only_merged_main "$rr_since" "$head"; }; }; then
      verdict="${last_v#*$'\t'}"; verdict="${verdict:0:40}"
      log "PR #$PR: re-review skipped (only a merge/rebase of main since $said on ${rr_since:0:7})"
      printf '%s\t%s\n' "$head" "${last_v%%$'\t'*}" >"$APPROVED_DIR/$PR"  # the verdict holds for this head: the dashboard agrees
      rr_since=""
    fi
    [[ "$said" == APPROVE* ]] || rr_since=""  # --since tells the reviewer the PR was approved there
  fi
  # APPROVE-WITH-FOLLOWUP is never valid on T0 (reviewer.md): not an APPROVE there
  if [[ "$verdict" == APPROVE-WITH-FOLLOWUP* && -n "$tid" ]] \
     && [[ "$(python3 scripts/graph.py show "$tid" 2>/dev/null | jq -r '.tier // ""')" == T0 ]]; then
    verdict="none(followup-on-T0)"
  fi
  # ci re-run (ci_fix.sh) on this head went green → count it once (dashboard)
  if [[ "$ci" == green && -n "$head" ]] && jq -e --arg m "<!-- $PROJECT:ci-rerun $head -->" '[.comments[].body | select(contains($m))] | length > 0' <<<"$info" >/dev/null \
     && [[ ! -f "$APPROVED_DIR/rerun-green-$head" ]]; then
    mkdir -p "$APPROVED_DIR"; touch "$APPROVED_DIR/rerun-green-$head"; log "PR #$PR: ci re-run went green (${head:0:7})"
  fi

  # Only pr-guards is red and the Director's label is what it lacks (director lane, or one the relax switch lifted:
  # pr-guards does not know the switch): review and relay as if green. The merge guard below keeps it unmerged.
  if [[ "$ci" == red && ( "$lane" == director || -n "$relaxed" ) ]] \
     && jq -e '[.labels[].name] | index("director-approved") == null' <<<"$info" >/dev/null \
     && [[ "$(jq '.statusCheckRollup |= map(select((.name // .context) != "pr-guards"))' <<<"$info" | python3 scripts/ci_status.py)" == green ]]; then
    ci="needs-label"
  fi

  decision="wait"; note=""
  if [[ "$draft" == "true" ]]; then
    note="draft"
    if [[ "$verdict" == CHANGES* && "$ci" != pending ]]; then decision="fix"; note="draft, reviewer requested changes"; fi
  elif [[ "$mergeable" == "CONFLICTING" ]]; then decision="rebase"; note="merge conflict"
  elif [[ "$ci" == "red" ]] && jq -e '[.statusCheckRollup[] | select((.name // .context) == "ci")
          | (.conclusion // .state // "")] | last | test("FAILURE|ERROR|TIMED_OUT|CANCELLED")' <<<"$info" >/dev/null; then
    # The test job failed (not just pr-guards, which needs the Director's label). Nobody reviews red PRs,
    # so without this they sat red with no agent on them.
    decision="cifix"; note="CI red (ci job)"
  elif [[ "$ci" != "green" && "$ci" != needs-label ]]; then note="CI $ci"
  else
    case "$lane" in
      auto)
        # A PR that shrank into the auto lane must not merge past a reviewer's CHANGES.
        if [[ "$verdict" == CHANGES* ]]; then decision="fix"; note="reviewer requested changes"
        elif [[ "$open_changes" == "true" ]]; then decision="review"; note="CHANGES verdict predates the last push"
        else decision="merge"; note="lane auto"; fi ;;
      agent)
        if [[ "$verdict" == none\(followup-on-T0\) ]]; then note="APPROVE-WITH-FOLLOWUP is not allowed on T0: Director decides"
        elif [[ "$verdict" == APPROVE* ]]; then decision="merge"; note="reviewer APPROVE"
        elif [[ "$has_skip" == "true" && -z "$relaxed" ]]; then decision="merge"; note="$SKIP_LABEL"
        elif [[ "$verdict" == CHANGES* ]]; then
          decision="fix"
          note="reviewer requested changes"
        else decision="review"; note="needs reviewer"; fi ;;
      director)
        # Director still gets an independent review first, so they merge with evidence.
        if [[ "$verdict" == APPROVE* ]]; then
          by_hand=$(jq -r '.by_hand // [] | join(", ")' <<<"$cls")
          if [[ -n "$by_hand" || "$ENABLED" != "True" ]]; then note="reviewer APPROVE — Director merges by hand${by_hand:+: $by_hand}"
          elif [[ "$ci" == green ]] && director_approved "$PR" "$head" "$info"; then decision="merge"; note="reviewer APPROVE, director-approved"
          else note="reviewer APPROVE — Director merges by hand, or adds director-approved to this version"; fi
        elif [[ "$verdict" == CHANGES* ]]; then decision="fix"; note="reviewer requested changes"
        else decision="review"; note="needs reviewer (then Director merges)"; fi ;;
    esac
  fi
  if [[ "$ci" == needs-label && ( "$decision" == merge || "$note" == *"Director merges by hand"* ) ]]; then
    decision="wait"; note="$note, but pr-guards red: needs the director-approved label"
  fi
  ready=0; [[ "$decision" == merge || ( "$ci" == green && "$verdict" == APPROVE* ) ]] && ready=1
  if [[ "$decision" == "merge" && -n "$blocked_reason" ]]; then
    # blocked_reason is "main is red" only when nothing else blocks (checked last, above)
    if [[ "$blocked_reason" == "main is red" && "$branch" == fix/main-* ]] \
       && jq -e '.isCrossRepository == false' <<<"$info" >/dev/null && only_mine "$(jq -r '.author.login // ""' <<<"$info")"; then
      note="$note, repairs red main"
    else decision="wait"; note="$note, but $blocked_reason"; fi
  fi

  # needs-director label = waiting on the Director (GitHub queue + dashboard "Needs you"): the director-lane
  # APPROVE, T0 follow-up and missing-label notes above.
  waits=0
  [[ "$note" == *"Director merges by hand"* || "$note" == *"Director decides"* || "$note" == *"needs the director-approved label"* ]] && waits=1
  has_nd=$(jq -r '[.labels[].name] | index("needs-director") != null' <<<"$info")
  nd=""; (( waits )) && [[ "$has_nd" == false ]] && nd=add; (( ! waits )) && [[ "$has_nd" == true ]] && nd=remove

  log "PR #$PR [$lane] ci=$ci review=${verdict%% *} → $decision ($note)${nd:+ needs-director: $nd} | $why"
  (( DRY )) && continue
  if [[ -n "$nd" ]]; then gh pr edit "$PR" "--$nd-label" needs-director >/dev/null 2>&1 || log "WARN PR #$PR: could not $nd needs-director"; fi

  cause=""; [[ "$note" == *", but $blocked_reason" && -n "$blocked_reason" ]] && cause="${blocked_reason%% (*}"
  # closed hours end by themselves; a PR that waits on the Director is asked about already
  (( ready && ! waits )) && [[ "$decision" != merge && "$cause" != "outside automerge_hours"* ]] && waiting+="$PR"$'\t'"$cause"$'\t'"$note"$'\n'

  if [[ "$decision" == "merge" ]]; then
    gh pr edit "$PR" --add-label automerged >/dev/null 2>&1 || true
    if [[ -n "$relaxed" ]]; then
      gh label create merged-relaxed --color FBCA04 --description "merged while the Director lane was relaxed" >/dev/null 2>&1 || true
      gh pr edit "$PR" --add-label merged-relaxed >/dev/null 2>&1 || log "WARN could not label PR #$PR merged-relaxed"
    fi
    # -R: do not touch local branches; one that is checked out in an agent's worktree makes gh fail after the merge
    if gh pr merge "$PR" --squash --delete-branch ${head:+--match-head-commit "$head"} ${REPO_SLUG:+-R "$REPO_SLUG"} >/dev/null 2>&1; then
      merged=$((merged + 1)); log "merged PR #$PR"
      if [[ -n "$relaxed" ]]; then
        log "merged PR #$PR while Director lane relaxed ($relaxed): review when back"
        gh pr comment "$PR" --body "Merged while the Director lane was relaxed ($relaxed): reviewer APPROVE + green CI only. Director: review when back, then remove the \`merged-relaxed\` label." >/dev/null 2>&1 \
          || log "WARN could not comment on PR #$PR (relaxed merge)"
      fi
      if [[ "$MARK_DONE" == "True" && -n "$tid" ]]; then
        python3 scripts/graph.py done "$tid" --pr "$PR" || log "WARN could not mark $tid done"
      fi
      if [[ "$verdict" == APPROVE-WITH-FOLLOWUP* ]]; then
        line=$(jq -r '[.comments[].body | select(test("^APPROVE-WITH-FOLLOWUP:"))] | last | split("\n")[0] | sub("^APPROVE-WITH-FOLLOWUP:\\s*"; "")' <<<"$info")
        add_followup "$PR" "$tid" "$line" || log "WARN could not add follow-up task for PR #$PR"
      fi
    else
      log "ERROR automerge: gh pr merge #$PR failed"
      waiting+="$PR"$'\t\t'"gh pr merge failed"$'\n'
    fi
  elif [[ "$decision" == "review" ]]; then
    if reviewer_running_for_pr "$PR"; then
      log "PR #$PR: reviewer already running"
    elif (( $(running_with_label reviewer) < REVIEWER_CAP )); then
      bash "$AGENTS_DIR/review.sh" "$PR" ${rr_since:+--since "$rr_since"} || true
    else
      log "reviewer budget full; PR #$PR waits"
    fi
  elif [[ "$decision" == "cifix" ]]; then
    bash "$AGENTS_DIR/ci_fix.sh" "$PR" || true
  elif [[ "$decision" == "rebase" ]]; then
    # Mechanical rebase onto main when git can do it; else one conflict-fixer agent per PR head.
    bash "$AGENTS_DIR/rebase.sh" "$PR" || true
  elif [[ "$decision" == "fix" ]]; then
    # Auto-dispatch fix back to the builder session if still alive or start a fixer agent
    if (( $(running_with_label builder) < BUILDER_CAP )); then
      bash "$AGENTS_DIR/fix_feedback.sh" "$PR" || true
    else
      log "builder budget full; PR #$PR fix waits"
    fi
  fi
done
log "automerge: $merged merged"
if [[ -z "$ONLY" ]] && (( ! DRY )); then  # since when each of them waits: harness/dash turns an old one into a "Needs you" entry
  f="$SWITCH_DIR/waiting-prs.json"; mkdir -p "$SWITCH_DIR"
  old=$(jq -ce 'select(type == "object")' "$f" 2>/dev/null) || old='{}'
  jq -Rn --argjson old "$old" '[inputs | select(length > 0) | split("\t")
      | {key: .[0], value: {since: ($old[.[0]].since // (now | floor)), cause: .[1], note: .[2]}}] | from_entries' <<<"$waiting" >"$f.tmp" && mv "$f.tmp" "$f"
fi
# A PR merged or closed by hand still carries needs-director: drop it (gh's closed includes merged).
if [[ -z "$ONLY" ]] && (( ! DRY )); then
  for PR in $(gh pr list --state closed --label needs-director --limit 50 --json number -q '.[].number' 2>/dev/null); do
    gh pr edit "$PR" --remove-label needs-director >/dev/null 2>&1 && log "PR #$PR: needs-director removed (closed)"
  done
fi

# Reconcile: tasks whose PR was merged by hand (Director) are still open in the graph.
# Mark them done so dependants unblock without anyone editing work/graph.json.
# Matches by the PR's branch name (t/<ID>-...), because the PR number is often only
# recorded on the PR branch, not on main.
if [[ "$MARK_DONE" == "True" ]] && (( ! DRY )); then
  open_ids=$(python3 scripts/graph.py ids --status claimed,in_review | tr '\n' ' ')
  if [[ -n "$open_ids" ]]; then
    gh pr list --state merged --limit 30 --json number,headRefName -q '.[] | "\(.number) \(.headRefName)"' 2>/dev/null \
    | while read -r pr ref; do
        for tid in $open_ids; do
          # also t-<id>-… (lower-case dash form a Paseo worktree name can leak into a pushed branch)
          lref=$(tr '[:upper:]' '[:lower:]' <<<"$ref"); ltid=$(tr '[:upper:]' '[:lower:]' <<<"$tid")
          if [[ "$ref" == "t/$tid-"* || "$ref" == "t/$tid" || "$lref" == "t-$ltid-"* ]]; then
            python3 scripts/graph.py done "$tid" --pr "$pr" >/dev/null && log "graph: $tid done (PR #$pr merged by hand)"
          fi
        done
      done
  fi
fi
