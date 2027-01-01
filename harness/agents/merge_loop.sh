#!/usr/bin/env bash
# Deterministic merge loop: brake on red main → auto-merge eligible PRs → start reviewers →
# dispatch builders into free slots. No LLM; safe to run every few minutes.
# Usage: scripts/agents/merge_loop.sh            run once
#        scripts/agents/merge_loop.sh --install  add the cron entry, every [loop].interval_minutes (idempotent)
#        scripts/agents/merge_loop.sh --uninstall
#        scripts/agents/merge_loop.sh --clone    only make the loop's own clone
source "$(dirname "$0")/_common.sh"
cd "$REPO_ROOT"

CRON_TAG="# $PROJECT-merge-loop"
# The loop runs in its own clean clone so it never switches branches in a human/agent
# working copy. It is fast-forwarded to origin/main on every run.
LOOP_HOME="${HARNESS_LOOP_HOME:-$HOME/.$PROJECT/loop/$PROJECT}"
case "${1:-}" in
  --install|--clone)
    if [[ ! -d "$LOOP_HOME/.git" ]]; then
      mkdir -p "$(dirname "$LOOP_HOME")"
      git clone -q "$(git -C "$REPO_ROOT" remote get-url origin)" "$LOOP_HOME"
      for k in user.name user.email; do  # an identity set only in this repo: claims and agents commit from the clone
        v=$(git -C "$REPO_ROOT" config --local "$k" || true); [[ -z "$v" ]] || git -C "$LOOP_HOME" config "$k" "$v"
      done
    fi
    mkdir -p "$HOME/.$PROJECT/logs"
    [[ "$1" != --clone ]] || exit 0
    every=$(python3 -c "import tomllib;print(int(tomllib.load(open('$REPO_ROOT/config/merge_policy.toml','rb')).get('loop',{}).get('interval_minutes',5)))" 2>/dev/null || echo 5)
    (( every >= 1 && every <= 60 )) || { log "ERROR merge-loop: interval_minutes must be 1..60 (got $every)"; exit 2; }
    # cron starts with an almost empty PATH: keep the directories the tools and agent CLIs are in now
    path="$HOME/.local/bin"
    for t in "${RUNNER_CMD[0]}" gh jq node python3 uv $(python3 -m harness.loop agents); do
      p=$(type -P "$t" || true); p="${p%/*}"
      [[ -z "$p" || "$p" == */scripts || ":$path:/usr/bin:/bin:" == *":$p:"* ]] || path+=":$p"
    done
    path+=":/usr/local/bin:/usr/bin:/bin"
    line="*/$every * * * * cd $LOOP_HOME && PATH=$path bash scripts/agents/merge_loop.sh >> $HOME/.$PROJECT/logs/merge_loop.log 2>&1 $CRON_TAG"
    # `|| true`: grep -v exits 1 when there are no other lines (e.g. empty crontab) under pipefail
    { crontab -l 2>/dev/null | grep -v "$CRON_TAG" || true; echo "$line"; } | crontab -
    log "installed: every $every min in $LOOP_HOME → ~/.$PROJECT/logs/merge_loop.log"; exit 0 ;;
  --uninstall)
    { crontab -l 2>/dev/null | grep -v "$CRON_TAG" || true; } | crontab -; log "uninstalled"; exit 0 ;;
esac

mkdir -p .logs
exec 9>.logs/merge_loop.lock
flock -n 9 || { log "merge-loop: previous run still active"; exit 0; }

# If invoked outside $LOOP_HOME, automatically delegate to $LOOP_HOME if available
if [[ "$REPO_ROOT" != "$LOOP_HOME" && -d "$LOOP_HOME/.git" ]]; then
  exec bash "$LOOP_HOME/scripts/agents/merge_loop.sh" "$@"
fi

# In $LOOP_HOME, discard any local mirror edits (e.g. graph.py claim) so fast-forward is always clean
if [[ "$REPO_ROOT" == "$LOOP_HOME" ]]; then
  git checkout -q -- work/graph.json 2>/dev/null || true
fi

# Refuse to run in a user working copy that has local changes or isn't on main.
if [[ -n "$(git status --porcelain --untracked-files=no)" || "$(git branch --show-current)" != "main" ]]; then
  log "ERROR merge-loop: $REPO_ROOT is not a clean main checkout; run from \$LOOP_HOME"
  exit 1
fi
# The cron appends here forever (it grows to tens of MB): keep 7 daily generations; the dash reads across them.
rotate_log "$HOME/.$PROJECT/logs/merge_loop.log" 7
# The dash unit runs from this clone and loads its code once: restart it when the clone has newer code than it loaded
# (harness/dash/__init__.py → harness/{config,graph,ci_status,perf_nightly,policy}). Asked of the clone's reflog at the
# time the unit started, so a pull by another script, or one a restart did not follow, counts as well.
DASH_PATHS='^(harness/dash/|harness/(__init__|__main__|config|graph|ci_status|perf_nightly|policy)\.py$|scripts/harness$)'
dash_restart() {
  local unit since old new err
  command -v systemctl >/dev/null || return 0
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"  # cron has none, and then systemctl --user cannot connect
  unit=$(cd "$REPO_ROOT" && PYTHONPATH=. python3 -c 'from pathlib import Path
from harness.config import load_runtime_config
from harness.dash.install import unit_name
print(unit_name(load_runtime_config(Path("."))))' 2>/dev/null) || return 0
  systemctl --user is-active --quiet "$unit" 2>/dev/null || return 0
  since=$(systemctl --user show "$unit" -p ActiveEnterTimestamp --value --timestamp=unix 2>/dev/null) || since=""
  new=$(git rev-parse HEAD)
  # a reflog that does not go back that far gives its oldest entry
  old=$(git rev-parse -q --verify "HEAD@{${since#@}}" 2>/dev/null) \
    || { log "ERROR dash: cannot tell which code $unit runs (started: ${since:-unknown})"; return 0; }
  grep -qE "$DASH_PATHS" <<<"$(git diff --name-only "$old" "$new")" || return 0
  if err=$(systemctl --user try-restart "$unit" 2>&1); then
    log "dash: restarted (harness/dash changed ${old:0:7}..${new:0:7})"
  else
    log "ERROR dash: try-restart $unit failed: ${err:-no output}"
  fi
}
git fetch -q origin main && git merge -q --ff-only origin/main || { log "ERROR merge-loop: cannot fast-forward main"; exit 1; }
dash_restart

# Also fast-forward the human checkout (PASEO_PROJECT_ROOT, where the project may be installed editable),
# but only when it is on main with no tracked changes; branches and local work are never touched.
if [[ -d "$PASEO_PROJECT_ROOT/.git" && "$PASEO_PROJECT_ROOT" != "$REPO_ROOT" ]]; then
  h=(git -C "$PASEO_PROJECT_ROOT")
  if [[ "$("${h[@]}" branch --show-current)" == main && -z "$("${h[@]}" status --porcelain --untracked-files=no)" ]]; then
    "${h[@]}" fetch -q origin main 2>/dev/null && "${h[@]}" merge -q --ff-only origin/main 2>/dev/null \
      || log "merge-loop: could not fast-forward $PASEO_PROJECT_ROOT (diverged?)"
  fi
fi
# Self-heal the cron interval if config/merge_policy.toml [loop].interval_minutes changed on main.
want=$(python3 -c "import tomllib;print(int(tomllib.load(open('config/merge_policy.toml','rb')).get('loop',{}).get('interval_minutes',5)))" 2>/dev/null || echo 5)
cron=$(crontab -l 2>/dev/null | grep "$CRON_TAG" || true)  # none: `harness loop run` or once, leave cron alone
if [[ -n "$cron" && "$cron" != "*/$want "* ]]; then
  bash "$0" --install >/dev/null && log "merge-loop: cron interval updated to every $want min"
fi

# perf-nightly status → ~/.<project>/state/perf-nightly.json (dash, brief); 2 red nights → one needs-human issue.
# Prints nothing when the repo has no perf-nightly workflow.
perf=$(python3 -m harness.perf_nightly 2>&1 | tail -1) || true
[[ -z "$perf" ]] || log "$perf"
main_untested_check  # code commit on main with no completed ci > 30 min → log + dashboard
bash "$AGENTS_DIR/ci_rerun.sh"  # main `ci` cancelled by a newer push, graph-only after it → re-run once
bash "$AGENTS_DIR/red_main.sh"
bash "$AGENTS_DIR/automerge.sh"
bash "$AGENTS_DIR/contracts.sh"
bash "$AGENTS_DIR/orphans.sh"
bash "$AGENTS_DIR/reap.sh"
bash "$AGENTS_DIR/dispatch.sh"
bash "$AGENTS_DIR/requests.sh"  # `<project>-request` issues → one triage agent per batch (no triage prompt: off)
bash "$AGENTS_DIR/ask_director.sh"  # new waits on the Director → one message to the inbox agent
