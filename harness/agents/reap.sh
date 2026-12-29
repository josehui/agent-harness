#!/usr/bin/env bash
# Archive finished loop agents so Paseo/dashboard only show live work.
# Finished = named "<project>: …" and either closed (session ended; it can't do more work, and
# contracts.sh starts a resume builder if its task still needs one) or idle with its PR (#N in
# name) merged/closed or its task done in the graph. Archive is a soft-delete; history stays in Paseo.
# Agent hosts: agents are archived on the host they run on. An agent fenced off by a lease (its task
# was resumed elsewhere while its host was down) is archived when its host is back. A workspace on a remote
# host is read over ssh; when it can't be read it is kept (unknown is never clean).
# Usage: reap.sh [--dry-run]    (merge_loop runs it every cycle)
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1

agents=$(paseo_ls_all 2>/dev/null) || { log "reap: paseo unavailable"; exit 0; }
if (( HOSTS_ON )); then
  # stale agents: their task carries a lease for another agent → archive where they run, once reachable
  while IFS=$'\t' read -r sh sid stask; do
    [[ -n "$sid" ]] || continue
    jq -e --arg h "$sh" --arg i "$sid" '[.[] | select(.host == $h and .id == $i and (.host_down | not))] | length > 0' <<<"$agents" >/dev/null || continue
    if (( DRY )); then log "reap: would archive stale $stask agent $sid on $sh (lease elsewhere)"
    else paseo_archive "$sh" --force "$sid" >/dev/null 2>&1 && log "reap: archived stale $stask agent $sid on $sh (task resumed elsewhere)"; fi
  done < <(_hosts stale 2>/dev/null || true)
fi
done_ids=$(python3 scripts/graph.py ids --status done | tr '\n' ' ')   # archived tasks count as done
prs=$(gh pr list --state open --json number -q '.[].number' 2>/dev/null) || { log "reap: gh unavailable"; exit 0; }
open_prs=" $(tr '\n' ' ' <<<"$prs") "

n=0
while IFS=$'\t' read -r id status host role name; do
  [[ "$status" == running ]] && continue
  rest="${name#"$PROJECT: "}"
  [[ "$rest" == "$name" || "$rest" == main ]] && continue          # not a loop agent / the main session
  [[ "$role" == inbox || "$rest" == "Director inbox" ]] && continue  # the Director inbox (ask_director.sh): never
  pr=$(grep -oE 'PR #[0-9]+' <<<"$rest" | grep -oE '[0-9]+' | head -1 || true)
  task="${rest%% *}"
  if [[ "$status" == closed ]]; then
    :                                                              # ended: always archive
  elif [[ -n "$pr" ]]; then
    [[ "$open_prs" == *" $pr "* ]] && continue                     # PR still open: keep its agents
  elif [[ " $done_ids " != *" $task "* ]]; then
    continue                                                       # task not done yet
  fi
  if (( DRY )); then log "reap: would archive $name"; else
    paseo_archive "$host" "$id" >/dev/null 2>&1 && log "reap: archived $name"
  fi
  n=$((n + 1))
done < <(jq -r '.[] | select(.host_down | not) | [.id, .status, (.host // "-"), (.labels.role // "-"), (.name // "")] | @tsv' <<<"$agents")
log "reap: $n finished agent(s)"

# Workspaces: archiving an agent leaves its worktree workspace in the Paseo sidebar. Archive a
# loop worktree workspace once no listed (non-archived) agent uses it. Paseo deletes the worktree,
# so skip any with uncommitted changes or commits not on a remote branch (never lose work).
(( DRY )) || agents=$(paseo_ls_all 2>/dev/null) || exit 0
used=$(jq -r '.[] | "\(.host // "-")\t\(.cwd)"' <<<"$agents" | sed "s#\t~#\t$HOME#")
# Commits of merged PRs: their branches are squash-merged then deleted, so "on a remote branch"
# alone would keep every finished worktree forever. Closed-unmerged PRs don't count (abandoned work).
# (headRefOid only: asking for every commit of 100 PRs exceeds GitHub's GraphQL node limit.)
landed=$(gh pr list --state merged --limit 200 --json headRefOid,mergedAt 2>/dev/null \
  | jq -r '.[] | select(.mergedAt != null) | .headRefOid' 2>/dev/null || true)
in_landed() {  # in_landed <dir> <sha>: sha is contained in a merged PR's final head
  local o; for o in $landed; do git -C "$1" merge-base --is-ancestor "$2" "$o" 2>/dev/null && return 0; done; return 1
}
# Builders run `graph.py claim|status` in their worktree: it pushes to main AND mirrors the claim into the
# worktree's own work/graph.json. That file alone is not work (main has the real state): drop it before
# deciding; anything else still keeps the workspace. Prints the porcelain lines that do count.
real_changes() { grep -vE '^(M |MM| M) work/graph\.json$' <<<"$1" || true; }
w=0
while IFS=$'\t' read -r wid whost cwd name; do
  rst=""
  grep -qxF -- "$whost"$'\t'"$cwd" <<<"$used" && continue
  if host_is_remote "$whost"; then
    # ponytail: remote workspaces are archived only when ssh proves them clean AND pushed; the
    # squash-merge content check below stays local-only. Upgrade: run it over ssh too.
    rst=$(host_git "$whost" "$cwd" status --porcelain 2>/dev/null) && rbr=$(host_git "$whost" "$cwd" branch -r --contains HEAD 2>/dev/null) \
      || { log "reap: keep workspace $name on $whost (cannot read it)"; continue; }
    [[ -z "$(real_changes "$rst")" && -n "$rbr" ]] || { log "reap: keep workspace $name on $whost (uncommitted or unpushed)"; continue; }
  elif [[ -d "$cwd" ]]; then
    rst=$(git -C "$cwd" status --porcelain 2>/dev/null || true)
    [[ -n "$(real_changes "$rst")" ]] && { log "reap: keep workspace $name (uncommitted changes)"; continue; }
    head=$(git -C "$cwd" rev-parse HEAD 2>/dev/null || true)
    if [[ -z "$(git -C "$cwd" branch -r --contains HEAD 2>/dev/null)" ]] && ! in_landed "$cwd" "$head"; then
      # Reviewer/fixer worktrees hold local copies of a PR's commits (rebased/amended, so other hashes) plus
      # note commits, and the PR was squash-merged and its branch deleted. Hashes can't prove it landed;
      # content can: archive if the branch's PR is merged and every non-note file the worktree changed
      # vs its merge-base has exactly that content in the PR's squash commit on main.
      br=$(git -C "$cwd" branch --show-current 2>/dev/null | sed -E 's/-[0-9]+$//')
      # Detached HEAD: `gh pr list --head ""` matches any merged PR, so it can't prove anything.
      if [[ -z "$br" ]]; then log "reap: keep workspace $name (detached HEAD, unpushed commits)"; continue; fi
      mc=$(gh pr list --state merged --head "$br" --limit 1 --json mergeCommit -q '.[0].mergeCommit.oid // empty' 2>/dev/null || true)
      if [[ -z "$mc" ]]; then log "reap: keep workspace $name (unpushed commits)"; continue; fi
      mb=$(git -C "$cwd" merge-base HEAD origin/main 2>/dev/null || true)
      same=1
      while read -r f; do
        [[ -z "$f" ]] && continue
        [[ "$(git -C "$cwd" rev-parse -q "HEAD:$f" 2>/dev/null)" == "$(git -C "$cwd" rev-parse -q "$mc:$f" 2>/dev/null)" ]] || { same=0; break; }
      done < <(git -C "$cwd" diff --name-only "${mb:-HEAD}" HEAD 2>/dev/null | grep -vE '^work/(reviews|progress|contracts|notes|graph\.json)' || true)
      if (( ! same )); then log "reap: keep workspace $name (unpushed commits differ from merged PR)"; continue; fi
    fi
  fi
  if (( DRY )); then log "reap: would archive workspace $name"; else
    if [[ -n "$rst" ]]; then  # only work/graph.json is left (checked above): restore it; keep the workspace on failure
      host_git "$whost" "$cwd" checkout -q HEAD -- work/graph.json 2>/dev/null \
        || { log "reap: keep workspace $name (cannot restore work/graph.json)"; continue; }
    fi
    px "$whost" workspace archive "$wid" >/dev/null 2>&1 && log "reap: archived workspace $name"
  fi
  w=$((w + 1))
done < <(paseo_ws_ls_all 2>/dev/null | jq -r --arg p "$PROJECT" \
  '.[] | select(.project == $p and .isolation == "worktree") | [.workspaceId, (.host // "-"), .cwd, .name] | @tsv')
log "reap: $w idle workspace(s)"
