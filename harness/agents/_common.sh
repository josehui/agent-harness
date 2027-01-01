#!/usr/bin/env bash
# Shared settings for agent dispatch scripts. Override via env.
set -euo pipefail

AGENTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$AGENTS_DIR/../.." && pwd)"

# Project identity comes from .harness.toml ($HARNESS_CONFIG, else <repo>/.harness.toml).
# Fail closed like harness.config.load_runtime_config: explicit missing file or empty name → exit 2.
_cfg_die() { echo "ERROR agents: $1" >&2; echo "  hint: $2" >&2; exit 2; }
if [[ -n "${HARNESS_CONFIG:-}" && ! -f "$HARNESS_CONFIG" ]]; then
  _cfg_die "HARNESS_CONFIG points to missing file $HARNESS_CONFIG" "fix the path or unset HARNESS_CONFIG to use <repo>/.harness.toml"
fi
hcfg() { "$REPO_ROOT/scripts/harness" config --file "${HARNESS_CONFIG:-$REPO_ROOT/.harness.toml}" --get "$1"; }
# Every key the loop needs, in one `harness config` call (NUL-separated: a command may span lines).
PROJECT=""; PROMPTS_REL=""; _root=""; RUNNER=""; CI_WORKFLOW=""; CHECK_CMD=""; CHECK_CI_CMD=""; CHECK_PRE_PUSH_CMD=""; RELAY_RETRY_MIN=""
{ for _k in PROJECT PROMPTS_REL _root RUNNER CI_WORKFLOW CHECK_CMD CHECK_CI_CMD CHECK_PRE_PUSH_CMD RELAY_RETRY_MIN; do IFS= read -r -d '' "$_k"; done; } < <(
  "$REPO_ROOT/scripts/harness" config --file "${HARNESS_CONFIG:-$REPO_ROOT/.harness.toml}" --json \
  | python3 -c "import json,sys;c=json.load(sys.stdin);p,k=c['project'],c['check'];print(p['name'],c['prompts']['dir'],p['paseo_root'],c['agents']['runner'],k['workflow'],k['cmd'],k['ci_cmd'],k['pre_push_cmd'],c['loop']['relay_retry_minutes'],sep='\0',end='\0')"
) || true
[[ -n "$PROJECT" ]] || _cfg_die "project.name is empty" "set [project] name in ${HARNESS_CONFIG:-$REPO_ROOT/.harness.toml}"
# PROMPTS_REL: repo-relative, as used in agent prompts
PROMPTS="$REPO_ROOT/$PROMPTS_REL"

prompt_ref() {  # path an agent should follow for role $1: project override if present, else rendered generic
  if [[ -f "$PROMPTS/$1.md" ]]; then echo "$PROMPTS_REL/$1.md"; return; fi
  local out="$REPO_ROOT/.harness/prompts/$1.md"   # gitignored; absolute so worktree agents can read it
  mkdir -p "${out%/*}"
  "$REPO_ROOT/scripts/harness" prompt "$1" >"$out" || _cfg_die "cannot render prompt '$1'" "add $PROMPTS_REL/$1.md or harness/prompts/$1.md"
  echo "$out"
}

# Paseo groups workspaces by the directory an agent is launched from. All agents must be
# launched from the ONE registered project checkout (the Director's clone, project.paseo_root),
# even when the script itself runs from the merge loop's private clone (~/.$PROJECT/loop/$PROJECT);
# otherwise Paseo creates a second project. Worktrees branch off origin refs, so the state of
# that checkout's working tree doesn't matter.
PASEO_PROJECT_ROOT="${HARNESS_PASEO_PROJECT_ROOT:-${_root/#\~/$HOME}}"
# Which runner starts agents (harness/runner.py, kind()): Paseo, or the built-in one, which needs no registered
# checkout and gives each agent a worktree of the clone this script runs from.
if [[ "$RUNNER" == auto ]]; then if [[ -n "$PASEO_PROJECT_ROOT" ]]; then RUNNER=paseo; else RUNNER=local; fi; fi
if [[ "$RUNNER" == local ]]; then
  RUNNER_CMD=("$REPO_ROOT/scripts/harness" runner); PASEO_PROJECT_ROOT="$REPO_ROOT"
else RUNNER_CMD=(paseo); fi
if [[ ! -d "${PASEO_PROJECT_ROOT:-/nonexistent}/.git" ]]; then
  echo "WARN agents: '$PASEO_PROJECT_ROOT' is not a git checkout; launching from $REPO_ROOT (Paseo may show a 2nd '$PROJECT' project)" >&2
  PASEO_PROJECT_ROOT="$REPO_ROOT"
fi

# Providers/models (Paseo provider strings). The reviewer should differ from the builder when possible.


# Concurrency budget: config/merge_policy.toml [agents], overridable by env.
# Read [agents] ONCE (one python3 for all keys; it was 12 processes ≈ 1.2 s per script/test).
# [[agents.host]] tables are read separately (__host lines: name, paseo, ssh, project_root, caps; no
# secrets). A parse error is fatal: swallowing it would silently reset every cap to its default.
POLICY_FILE="${HARNESS_POLICY_FILE:-$REPO_ROOT/config/merge_policy.toml}"
_POL_AGENTS="$(PYTHONPATH="$REPO_ROOT" python3 -c "
import sys
from harness.config import HarnessConfigError, agent_caps, agent_models, caps_pause, load_hosts
from pathlib import Path
try:
    hosts, a = load_hosts(Path(sys.argv[1]))
    caps, pause = agent_caps(Path(sys.argv[1]), sys.argv[2]), caps_pause(Path(sys.argv[1]), sys.argv[2])
    models = agent_models(Path(sys.argv[1]), sys.argv[2])
except HarnessConfigError as e:
    sys.exit(f'ERROR agents: {e.message}')
for k, v in a.items():
    if k != 'host':
        print(k + '=' + (','.join(map(str, v)) if isinstance(v, list) else str(v)))
for h in hosts:
    print('__host=' + '|'.join(str(h[k]) for k in ('name', 'paseo', 'ssh', 'project_root', 'max_builders', 'max_reviewers')))
for n, c in caps.items():  # runtime caps: min(~/.<project>/state/agent-caps.json, git)
    print(f'__caps={n}|{c[\"builder\"][\"cap\"]}|{c[\"reviewer\"][\"cap\"]}')
print(f'__caps_pause={int(pause)}')
for r, m in models.items():  # dashboard model picker: ~/.<project>/state/agent-models.json over git
    if m['source'] == 'builder':  # fixer has no entry of its own: shell falls back to effective BUILDER_*
        continue
    print(f'__{r}_provider={m[\"provider\"]}'); print(f'__{r}_thinking={m[\"thinking\"]}')
" "$POLICY_FILE" "$PROJECT")" || _cfg_die "cannot read [agents] in $POLICY_FILE" "fix the TOML; see the ERROR line above"
_pol_agents() {  # _pol_agents <key> <default>
  local line; line=$(grep -m1 "^$1=" <<<"$_POL_AGENTS" || true)
  if [[ -n "$line" ]]; then echo "${line#*=}"; else echo "$2"; fi
}
# Role models: env HARNESS_<ROLE>_* > runtime file (dashboard) > git; __<role>_* already folds file over git.
BUILDER_PROVIDER="${HARNESS_BUILDER_PROVIDER:-$(_pol_agents __builder_provider claude)}"
REVIEWER_PROVIDER="${HARNESS_REVIEWER_PROVIDER:-$(_pol_agents __reviewer_provider claude)}"
FIXER_PROVIDER="${HARNESS_FIXER_PROVIDER:-$(_pol_agents __fixer_provider "$BUILDER_PROVIDER")}"
PLANNER_PROVIDER="${HARNESS_PLANNER_PROVIDER:-$(_pol_agents planner_provider claude)}"
BUILDER_THINKING="${HARNESS_BUILDER_THINKING-$(_pol_agents __builder_thinking medium)}"
REVIEWER_THINKING="${HARNESS_REVIEWER_THINKING-$(_pol_agents __reviewer_thinking medium)}"
FIXER_THINKING="${HARNESS_FIXER_THINKING-$(_pol_agents __fixer_thinking "$BUILDER_THINKING")}"
PLANNER_THINKING="${HARNESS_PLANNER_THINKING-$(_pol_agents planner_thinking medium)}"
MAX_BUILDERS="${HARNESS_MAX_BUILDERS:-$(_pol_agents max_builders 2)}"
MAX_REVIEWERS="${HARNESS_MAX_REVIEWERS:-$(_pol_agents max_reviewers 1)}"
AUTO_TIERS="${HARNESS_AUTO_TIERS:-$(_pol_agents auto_dispatch_tiers T2,T3)}"
NIGHT_TIERS="${HARNESS_NIGHT_TIERS:-$(_pol_agents night_tiers T2,T3)}"
MAX_OPEN_PRS="${HARNESS_MAX_OPEN_PRS:-$(_pol_agents max_open_prs 5)}"
MAX_OPEN_DIRECTOR_PRS="${HARNESS_MAX_OPEN_DIRECTOR_PRS:-$(_pol_agents max_open_director_prs 3)}"

# --- Runner access: the ONLY place harness/agents talks to `paseo` (except schedules.sh) or to the built-in runner,
# which takes the same arguments ---
# No [[agents.host]] block: plain `$RUNNER_CMD …` on this machine.
# With hosts: every call goes through `python3 -m harness.config hosts`, which adds --host and passes
# the host's secret as env PASEO_PASSWORD (never argv). Agents in listings carry `.host`.
HOST_NAMES=(); declare -A HOST_PASEO=() HOST_SSH=() HOST_ROOT=()
BUILDER_CAP=0; REVIEWER_CAP=0
while IFS='|' read -r _n _p _s _r _b _v; do
  [[ -n "$_n" ]] || continue
  HOST_NAMES+=("$_n"); HOST_PASEO[$_n]="$_p"; HOST_SSH[$_n]="$_s"; HOST_ROOT[$_n]="${_r/#\~/$HOME}"
done < <(grep '^__host=' <<<"$_POL_AGENTS" | cut -d= -f2-)
# Caps = effective runtime caps, re-read each time a loop script sources this file (every pass).
while IFS='|' read -r _n _b _v; do
  [[ -n "$_n" ]] || continue
  BUILDER_CAP=$((BUILDER_CAP + _b)); REVIEWER_CAP=$((REVIEWER_CAP + _v))
done < <(grep '^__caps=' <<<"$_POL_AGENTS" | cut -d= -f2-)
[[ -n "${REAP_LOCAL_ONLY:-}" ]] && { HOST_NAMES=(); HOST_PASEO=(); HOST_SSH=(); }  # run on a host itself (e.g. reap.sh there): local paseo only, no ssh
HOSTS_ON=${#HOST_NAMES[@]}
# No hosts: HARNESS_MAX_* replaces the git ceiling (shell only; the dash shows git): min(file, env or git).
(( HOSTS_ON )) || { BUILDER_CAP=$(( BUILDER_CAP < MAX_BUILDERS ? BUILDER_CAP : MAX_BUILDERS ))
                    REVIEWER_CAP=$(( REVIEWER_CAP < MAX_REVIEWERS ? REVIEWER_CAP : MAX_REVIEWERS )); }
CAPS_PAUSE="$(_pol_agents __caps_pause 0)"  # caps file sets builders 0 on every host ≡ pause-dispatch
LAUNCHED_HOSTS=""  # hosts of agents started in this pass (they may not list as running yet)

# -W ignore::RuntimeWarning: `-m harness.config` after `harness/__init__` imported it warns on every call (runpy);
# that line led every failed-launch message in the loop log.
_hosts() { PYTHONPATH="$REPO_ROOT" python3 -W ignore::RuntimeWarning -m harness.config hosts --policy "$POLICY_FILE" --project "$PROJECT" --graph "$REPO_ROOT/work/graph.json" "$@"; }
px() {  # px <host|""|-> <paseo args…>: one paseo call on that host's daemon ("" / "-" = local, no hosts)
  local h="${1#-}"; shift
  if (( HOSTS_ON )) && [[ -n "$h" ]]; then
    env -u PASEO_AGENT_ID -u PASEO_AGENT_CWD -u PASEO_WORKSPACE_ID PYTHONPATH="$REPO_ROOT" \
      python3 -W ignore::RuntimeWarning -m harness.config hosts --policy "$POLICY_FILE" --project "$PROJECT" exec "$h" -- "$@"
  else
    env -u PASEO_AGENT_ID -u PASEO_AGENT_CWD -u PASEO_WORKSPACE_ID "${RUNNER_CMD[@]}" "$@"
  fi
}
paseo_ls_all() {  # paseo_ls_all [--label k=v …] → JSON list of this project's agents over every host, each tagged .host
  # Several projects can share a Paseo. Roles, task ids and PR numbers repeat between them; the name prefix does not.
  paseo_ls_any "$@" | jq -c --arg p "$PROJECT: " '[.[] | select((.name // "") | startswith($p))]'
}
paseo_ls_any() {  # the same with every agent there is, also other projects' and the Director's own chats
  if (( HOSTS_ON )); then _hosts ls -- "$@"; else "${RUNNER_CMD[@]}" ls -g "$@" --json; fi
}
paseo_send() { px "$1" send "$2" --no-wait "$3"; }            # paseo_send <host> <agent> <message>
paseo_archive() { local h="$1"; shift; px "$h" archive "$@"; }   # paseo_archive <host> [--force] <agent>
paseo_ws_ls_all() {  # every up host's `workspace ls --json`, merged, tagged .host
  if (( HOSTS_ON )); then _hosts ws; else "${RUNNER_CMD[@]}" workspace ls --json; fi
}
pick_host() {  # pick_host <role> [task] → host name ("" when no hosts); no eligible host → why, return 1
  (( HOSTS_ON )) || { echo ""; return 0; }
  _hosts pick --role "$1" --task "${2:-}" --launched "$LAUNCHED_HOSTS" || return 1
}
host_is_remote() { (( HOSTS_ON )) && [[ -n "$1" && -n "${HOST_PASEO[$1]:-}" ]]; }
host_git() {  # host_git <host> <dir> <git args…>: local git, ssh for a remote host; 97 = unknown (no way to read)
  local h="$1" d="$2"; shift 2
  if ! host_is_remote "$h"; then git -C "$d" "$@"; return; fi
  [[ -n "${HOST_SSH[$h]:-}" ]] || return 97
  [[ "$d" == "~/"* ]] && d="${d#\~/}"  # remote ~ = the ssh login's home = where ssh starts
  # shellcheck disable=SC2029  # quoted locally on purpose: the remote shell runs git with these args
  ssh -o BatchMode=yes -o ConnectTimeout="${HARNESS_HOST_TIMEOUT_S:-5}" "${HOST_SSH[$h]}" "$(printf '%q ' git -C "$d" "$@")" || {
    local rc=$?; (( rc == 255 )) && return 97; return "$rc"; }
}

running_with_label() {  # count running Paseo agents with label role=$1 (all hosts)
  paseo_ls_all --label "role=$1" 2>/dev/null \
    | jq '[.[] | select(.status=="running")] | length' 2>/dev/null \
    || echo 0
}

reviewer_running_for_pr() {  # true if a reviewer agent for PR #$1 is running (one per PR max)
  paseo_ls_all --label role=reviewer 2>/dev/null \
    | jq -e --arg t "PR #$1 " '[.[] | select(.status=="running" and ((.name // "") + " " | contains($t)))] | length > 0' \
    >/dev/null 2>&1
}

pr_agents() {  # pr_agents <PR> [task] → JSON list of live agents working on the PR (never reviewers), busy ones first
  # by name (every launcher writes "<project>: <ID|prN> <role> … PR #N …") or by label pr=N
  paseo_ls_all 2>/dev/null | jq -c --arg pr "$1" --arg t "$PROJECT: ${2:-none} " \
    '[.[] | select(.status != "closed" and .status != "error") | (.name // "") as $n
      | select(($n | startswith($t)) or ($n + " " | contains("PR #" + $pr + " ")) or .labels.pr == $pr)
      | select($n | test("reviewer") | not)] | sort_by(.status == "idle")' 2>/dev/null || echo '[]'
}

main_test_run() {  # "<id> <conclusion> <attempt>" of the newest completed main run that ran the tests, or ""
  # a graph-only push skips the `ci` job and concludes success; that must not hide a red main.
  # only a *successful* run with `ci` skipped is graph-only; skipped because `changes` failed (checkout) counts.
  # Unreadable jobs API → the run counts (old behaviour). All of the last 10 skipped → "" (unknown).
  local r c
  while read -r r; do
    [[ -n "$r" ]] || continue
    c=$(gh api "repos/{owner}/{repo}/actions/runs/${r%% *}/jobs" \
          --jq '[.jobs[] | select(.name == "ci")][0].conclusion // ""' 2>/dev/null || true)
    [[ "$c" == skipped && "$r" == *" success "* ]] || { echo "$r"; return 0; }
  done < <(gh run list --branch main --workflow "$CI_WORKFLOW" --status completed --limit 10 --json databaseId,conclusion,attempt \
             -q '.[] | "\(.databaseId) \(.conclusion) \(.attempt)"' 2>/dev/null || true)
}
# jq predicate on one job: it failed before any of our steps ran (no steps, `Set up job` / checkout failed,
# or no step failed at all = runner lost). Example: 'repository not found' at checkout.
INFRA_JOB_JQ='(.steps | length == 0) or ([.steps[] | select(.conclusion == "failure")][0].name // "Set up job" | test("^(Set up job|Run actions/checkout)"))'
main_ci_state() {  # _main_ci_state + since when main is not green: $SWITCH_DIR/main-red = "<epoch> <red|infra>" (stall alarm)
  local s since f="$SWITCH_DIR/main-red"; s=$(_main_ci_state)
  case "$s" in
    red|infra) since=$(cut -d' ' -f1 "$f" 2>/dev/null || true); mkdir -p "$SWITCH_DIR"; echo "${since:-$(date +%s)} $s" >"$f" ;;
    green) rm -f "$f" ;;
  esac
  echo "$s"
}
_main_ci_state() {  # green | red | infra | rerun | unknown — newest completed main CI run that ran the tests
  # infra = the run failed before any step of ours ran (no runner, Actions minutes/billing, outage, checkout).
  # That's not broken code: nobody should be sent to "fix" it. It gets the
  # one re-run first. cancelled = never completed: one re-run, then unknown, never green.
  command -v gh >/dev/null || { echo unknown; return; }
  local run c id att mark latest other
  # A re-run we asked for is in progress: main is not red meanwhile (the completed list would show an older run)
  latest=$(gh run list --branch main --workflow "$CI_WORKFLOW" --limit 1 --json databaseId,status \
           -q '.[0] | "\(.databaseId) \(.status)"' 2>/dev/null || true)
  [[ "${latest#* }" =~ ^(queued|in_progress|waiting|requested|pending)$ && -f "$SWITCH_DIR/main-rerun-${latest%% *}" ]] && { echo rerun; return; }
  run=$(main_test_run)
  [[ -n "$run" ]] || { echo unknown; return; }
  id="${run%% *}"; c="${run#* }"; att=1
  [[ "$c" == *" "* ]] && { att="${c#* }"; c="${c%% *}"; }
  mark="$SWITCH_DIR/main-rerun-$id"  # holds the attempt that was re-run
  case "$c" in
    success)
      # a re-run we started went green → log once (dashboard counter "re-runs green")
      if [[ -f "$mark" && ! -f "$mark.green" ]]; then touch "$mark.green"; log "main CI re-run went green (run $id)" >&2; fi
      echo green ;;
    failure|timed_out|startup_failure|cancelled)
      # what this run is once its one re-run is spent
      if [[ "$c" == cancelled ]]; then
        other=unknown
        # a queued main run replaced by a newer push is cancelled by GitHub: the newer run (still going) tests it
        [[ "${latest%% *}" != "$id" && "${latest#* }" =~ ^(queued|in_progress|waiting|requested|pending)$ ]] \
          && { echo unknown; return; }
      elif gh api "repos/{owner}/{repo}/actions/runs/$id/jobs" \
           --jq "[.jobs[] | select(.conclusion == \"failure\")] | length > 0 and all($INFRA_JOB_JQ)" 2>/dev/null \
           | grep -qx true; then other=infra
      else other=red; fi
      if [[ -f "$mark" ]]; then
        # re-run already asked: same attempt still listed = GitHub hasn't picked it up yet; a later attempt = red again
        if (( att <= $(cat "$mark" 2>/dev/null || echo 0) )); then echo rerun; else echo "$other"; fi
      # one re-run per red run before main counts as red (a flaky test would idle dispatch).
      # A cancelled run re-runs whole (`--failed` is for failures).
      elif gh run rerun "$id" $([[ "$c" == cancelled ]] || echo --failed) >/dev/null 2>&1; then
        mkdir -p "$SWITCH_DIR"; echo "$att" >"$mark"; log "main CI $c (run $id, $other): re-run started, main not red yet" >&2
        echo rerun
      else echo "$other"; fi ;;
    *) echo unknown ;;  # skipped/neutral: don't act on it
  esac
}
# The Director's sign-off is a line of its own that STARTS with DIRECTOR APPROVED ("DIRECTOR APPROVED (date: ...)").
# The phrase inside a sentence is not one: the reviewer's "Director: add DIRECTOR APPROVED under ## Review ..."
# must not release a T0 builder. DIRECTOR_OK in harness/graph.py is the same pattern.
DIRECTOR_OK_RE='^[[:space:]*_>-]*DIRECTOR APPROVED([^[:alnum:][:space:]]|[[:space:]]*$|[[:space:]]+[^[:alpha:][:space:]])'
# Same rule for the reviewer's verdict: the closing "(after ... CONTRACT APPROVED is appended)" turned the CHANGES
# into an approval. Same text as VERDICT in harness/graph.py (valid in ERE and Python): edit both.
VERDICT_RE='^[ *_>#-]*CONTRACT (APPROVED|CHANGES)([^A-Za-z0-9 ]| *$| +[^A-Za-z ])'
contract_review() {  # stdin = contract file → its ## Review section without HTML comments (the template's placeholder)
  awk '/^## Review/{f=1;next} f' | perl -0pe 's/<!--.*?-->//gs'
}
contract_verdicts() {  # stdin = review section → its verdict and sign-off lines in order, bare words only
  { grep -E "$VERDICT_RE|$DIRECTOR_OK_RE" || true; } | sed -E 's/^[^A-Z]*((CONTRACT|DIRECTOR) [A-Z]+).*/\1/'
}
contract_released() {  # contract_released <tier>, stdin = contract file: true = coding may start
  local verdicts; verdicts=$(contract_review | contract_verdicts)
  [[ "$(grep '^CONTRACT' <<<"$verdicts" | tail -1)" == "CONTRACT APPROVED" ]] || return 1
  [[ "$1" != T0 ]] || grep -q '^DIRECTOR' <<<"$verdicts"
}
main_untested_check() {  # newest code commit on origin/main with no completed `ci` run after N min → log + mark
  # Mark $SWITCH_DIR/main-untested ("<sha> <minutes>") is what the dashboard shows; removed once a run completes.
  local limit="${HARNESS_MAIN_UNTESTED_MIN:-30}" mark="$SWITCH_DIR/main-untested" sha ts age done
  read -r sha ts < <(git log -1 --format='%H %ct' origin/main -- . ':!work/graph.json' 2>/dev/null) || true
  [[ -n "$sha" ]] || return 0
  age=$(( ($(date +%s) - ts) / 60 ))
  done=$(gh run list --branch main --workflow "$CI_WORKFLOW" --commit "$sha" --status completed --json conclusion \
           -q '[.[] | select(.conclusion != "cancelled")] | length' 2>/dev/null || echo 1)
  if (( age < limit )) || [[ "$done" != 0 ]]; then rm -f "$mark"; return 0; fi
  [[ "$(cut -d' ' -f1 "$mark" 2>/dev/null)" == "$sha" ]] || log "main untested: ${sha:0:7} has no completed ci after ${age}m (> ${limit}m)"
  mkdir -p "$SWITCH_DIR"; echo "$sha $age" >"$mark"
}
main_is_green() {  # true unless main is genuinely red (infra/unknown/rerun don't block merges or start fixers)
  [[ "$(main_ci_state)" != red ]]
}

# --- One builder per task --------------------------------------------------------------
# Without this, resume builders pile up. Each can hit a provider 429 and go to status `error` within a
# minute; `error` didn't count as live and nothing remembered the start, so every pass started another.
# Every builder start (dispatch, contracts resume, orphans resume) goes through these two.
BUILDER_COOLDOWN_MIN="${HARNESS_BUILDER_COOLDOWN_MIN:-30}"
builder_may_start() {  # builder_may_start <ID> [cooldown-min]: 0 = may start; else prints "duplicate start prevented: …", returns 1
  local id="$1" cool="${2:-$BUILDER_COOLDOWN_MIN}" m="$SWITCH_DIR/builder-starts/$1" age live
  if [[ -f "$m" ]]; then
    age=$(( ($(date +%s) - $(stat -c %Y "$m")) / 60 )); (( age < 0 )) && age=0  # clock stepped back
    (( age < cool )) && { echo "duplicate start prevented: $id ($(cat "$m") started ${age}m ago, cooldown ${cool}m)"; return 1; }
  fi
  # by label AND by name ("<project>: <ID> builder"): either listing may miss an agent
  # ponytail: an unreadable listing counts as empty (the marker above still guards a recent start)
  live=$(jq -rs --arg p "$PROJECT: $id builder" '(.[0] // []) + [(.[1] // [])[] | select((.name // "") | startswith($p))]
           | map(select(.status != "closed" and .status != "error")) | first // empty | .id // "?"' \
         <(paseo_ls_all --label role=builder --label "task=$id" 2>/dev/null || echo '[]') \
         <(paseo_ls_all 2>/dev/null || echo '[]') 2>/dev/null || true)
  [[ -z "$live" ]] || { echo "duplicate start prevented: $id already has a live builder $live"; return 1; }
}
builder_started() {  # builder_started <ID> <agent-id>: record the start (cooldown marker holds the agent id)
  mkdir -p "$SWITCH_DIR/builder-starts"; echo "$2" >"$SWITCH_DIR/builder-starts/$1"
}
my_login() {  # repo owner = the gh login every agent runs under
  echo "${HARNESS_PR_AUTHOR:-$(gh api user -q .login 2>/dev/null || true)}"
}
only_mine() {  # only_mine <author-login>: true for PRs the loop may act on. Fails closed if the login is unknown.
  local me; me=$(my_login)
  [[ -n "$me" && "$1" == "$me" ]]
}

own_comments() {  # stdin = a PR's JSON with .comments → the same with only the repo owner's comments.
  # On a public repo anyone can write "APPROVE" or "CHANGES: ..." under a PR, or a marker the loop looks for.
  # Every read of .comments goes through this; an unknown login leaves none.
  jq -c --arg me "$(my_login)" '.comments = [(.comments // [])[] | select($me != "" and .author.login == $me)]'
}

# Runtime switches: untracked files that override git config without a PR (git = policy, these = on/off).
#   touch ~/.<project>/state/pause-automerge   → automerge.sh merges nothing
#   touch ~/.<project>/state/pause-dispatch    → dispatch.sh starts no builders
SWITCH_DIR="$HOME/.$PROJECT/state"
#   agent-caps.json with builder 0 on every host   → same as pause-dispatch (git/env zeros don't count)
switch_on() { [[ -f "$SWITCH_DIR/$1" ]] || [[ "$1" == pause-dispatch && "$CAPS_PAUSE" == 1 ]]; }

# rotate_log <file> [keep]: once per UTC day (first call after midnight) → <file>.1 … .<keep>, oldest dropped.
# Copy-truncate, so the cron's `>> file` fd keeps appending (O_APPEND writes land at the new end).
# harness/dash/looplog.py reads these generations (its KEEP matches the default here).
rotate_log() {
  local f="$1" keep="${2:-7}" i
  [[ -s "$f" && "$(date -u -r "$f" +%F)" != "$(date -u +%F)" ]] || return 0
  for ((i = keep - 1; i >= 1; i--)); do
    if [[ -f "$f.$i" ]]; then mv -f "$f.$i" "$f.$((i + 1))"; fi
  done
  cp -p "$f" "$f.1" && : >"$f"
}

# Branch → task id. Canonical t/<ID>-slug; also t-<id>-slug (Paseo worktree folder names can end up in a
# pushed PR branch once). BASH_REMATCH[1] or [2] holds the id; use task_of_branch.
TASK_BRANCH_RE='^t/([A-Z][A-Z0-9]*-[0-9A-Za-z]+)|^t-([a-z][a-z0-9]*-[0-9][0-9a-z]*)-'
task_of_branch() {  # task_of_branch <branch> → upper-case task id or ""
  [[ "$1" =~ $TASK_BRANCH_RE ]] || return 0
  local id="${BASH_REMATCH[1]:-${BASH_REMATCH[2]}}"; tr '[:lower:]' '[:upper:]' <<<"$id"
}

log() { echo "[$(date -u +%H:%M:%S)] $*"; }

# --- Paseo launch helpers ----------------------------------------------------------------
# Every agent we start is a fresh, independent session:
#  * clear PASEO_AGENT_* so Paseo doesn't record the launching session (e.g. the Director's
#    chat) as the parent; otherwise every agent shows "Message received: <that chat's title>"
#  * give the workspace a role-prefixed, human-readable title: "<icon> <ID> <role> · <description>"

ROLE_ICON_builder="🔨"; ROLE_ICON_reviewer="🔍"; ROLE_ICON_fixer="🔧"; ROLE_ICON_planner="🗺"; ROLE_ICON_init="🏗"

task_desc() {  # short description for a task id from the graph (≤ ~40 chars, whole words), or ""
  { python3 "$REPO_ROOT/scripts/graph.py" show "$1" 2>/dev/null || true; } | jq -r '.title // ""' 2>/dev/null \
    | python3 -c "
import sys,re
t=re.sub(r'\\s+',' ',sys.stdin.read().strip()); t=re.sub(r'\\s*\\(.*?\\)','',t)
if len(t)>40:
    t=t[:41].rsplit(' ',1)[0].rstrip(' ,;:-')+'…'
print(t)"
}

workspace_title() {  # workspace_title <role> <id> [extra] -> "🔨 M0-05 build · CSV export"
  local role="$1" id="$2" extra="${3:-}" icon_var="ROLE_ICON_$1" verb desc
  case "$role" in builder) verb="build";; reviewer) verb="review";; fixer) verb="fix";; planner) verb="plan";; init) verb="init";; *) verb="$role";; esac
  desc=$(task_desc "$id" 2>/dev/null || true)
  printf '%s %s %s%s%s' "${!icon_var:-•}" "$id" "$verb" "${extra:+ $extra}" "${desc:+ · $desc}"
}

# `pytest -n auto` run by an agent itself takes no turn (a check command may hold a lock), so several run at once: 2 workers
# each. `-n <k>` or the variable in the command still wins.
AGENT_ENV=(--env PYTEST_XDIST_AUTO_NUM_WORKERS=2)

paseo_launch() {  # paseo_launch <workspace-title> [--on <host>] <paseo run args...>; prints agent log line
  local title="$1"; shift
  local host="" out wks
  [[ "${1:-}" == --on ]] && { host="$2"; shift 2; }
  host_is_remote "$host" || git -C "$PASEO_PROJECT_ROOT" fetch -q origin 2>/dev/null || true  # so --base origin/main is current
  # Reasoning effort: callers may pass --thinking; else derive from the role (label role=...).
  local args=("$@") role="" effort="" a i
  if [[ " ${args[*]} " != *" --thinking "* ]]; then
    for a in "${args[@]}"; do [[ "$a" == role=* ]] && role="${a#role=}"; done
    case "$role" in
      reviewer) effort="$REVIEWER_THINKING" ;;
      planner) effort="$PLANNER_THINKING" ;;
      fixer) effort="$FIXER_THINKING" ;;
      *) effort="$BUILDER_THINKING" ;;  # builder, initializer
    esac
    [[ -n "$effort" ]] && args=(--thinking "$effort" "${args[@]}")
  fi
  # --mode build is an OpenCode mode; other CLIs (omp: full|...) reject it, so they keep their default mode.
  local provider="" kept=()
  for i in "${!args[@]}"; do [[ "${args[$i]}" == --provider ]] && provider="${args[i+1]:-}"; done
  if [[ -n "$provider" && ( "${provider%%/*}" != opencode || "$RUNNER" == local ) ]]; then
    for ((i = 0; i < ${#args[@]}; i++)); do
      if [[ "${args[$i]}" == --mode ]]; then i=$((i + 1)); else kept+=("${args[$i]}"); fi
    done
    args=("${kept[@]}")
  fi
  # On another host, agents start from that host's registered checkout (its daemon fetches origin there).
  if [[ -n "$host" && -n "${HOST_ROOT[$host]:-}" ]]; then
    for i in "${!args[@]}"; do [[ "${args[$i]}" == --cwd ]] && args[i+1]="${HOST_ROOT[$host]}"; done
  fi
  local atitle="$title" reason
  for i in "${!args[@]}"; do [[ "${args[$i]}" == --title ]] && atitle="${args[i+1]:-$title}"; done
  if ! out=$(px "$host" run --no-wait "${AGENT_ENV[@]}" "${args[@]}" 2>&1); then
    # One timestamped line with Paseo's own reason (its last "Error: …", else its last line), then the raw output.
    reason=$(grep -oE 'Error: .*' <<<"$out" | tail -1 || true)
    [[ -n "$reason" ]] || reason=$(grep -v '^[[:space:]]*$' <<<"$out" | tail -1 || true)
    log "launch FAILED: $atitle on ${host:-local}: ${reason:-no output}" >&2
    echo "ERROR paseo_launch: ${out//$'\n'/ | }" >&2
    _launch_state "$atitle" "${host:-local}" "${reason:-no output}"
    return 1
  fi
  _launch_state "$atitle"
  wks=$(grep -oE 'wks_[0-9a-f]+' <<<"$out" | head -1 || true)  # no new workspace → no id (not an error)
  if [[ -n "$wks" && -n "$title" ]]; then  # Paseo only: the built-in runner prints no wks_ id
    px "$host" workspace rename "$wks" "$title" >/dev/null 2>&1 \
      || log "WARN could not rename workspace $wks"
  fi
  grep -vE '^(Tip|Created workspace|Warning)' <<<"$out" | tail -1 || true
}

_launch_state() {  # _launch_state <agent-title> [<host> <reason>]: count a failed launch; title only = clear it
  # $SWITCH_DIR/launch-failures.json {title: {count, host, reason, last}}: the dashboard lists count >= 2 under "Needs you".
  local f="$SWITCH_DIR/launch-failures.json" tmp
  (( $# > 1 )) || [[ -f "$f" ]] || return 0
  mkdir -p "$SWITCH_DIR"; tmp="$f.$$"
  { if [[ -s "$f" ]]; then cat "$f"; else echo '{}'; fi; } \
    | if (( $# > 1 )); then
        jq --arg t "$1" --arg h "$2" --arg r "$3" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
          '.[$t] = {count: ((.[$t].count // 0) + 1), host: $h, reason: $r, last: $at}'
      else jq --arg t "$1" 'del(.[$t])'; fi >"$tmp" 2>/dev/null \
    && mv "$tmp" "$f" || { rm -f "$tmp"; log "WARN launch state not updated: $f unreadable" >&2; }
}
