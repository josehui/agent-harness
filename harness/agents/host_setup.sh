#!/usr/bin/env bash
# Make this machine (Linux or a Mac) an extra agent host: `[[agents.host]]`, docs/REFERENCE.md. Run it ON that machine, from
# its checkout of the repo. Safe to run again. Needs Tailscale signed in, or --listen; on a Mac also Homebrew.
# Usage: bash harness/agents/host_setup.sh [--name <host>] [--listen <ip>:<port>] [--from user@machine] [--model-url URL]
#   --name       name in the printed host table (default: this hostname)
#   --listen     where the Paseo daemon listens (default: this machine's Tailscale address, port 6767)
#   --from       copy the opencode and omp settings (they hold API keys) from a machine that has them, over ssh. Files that
#                exist here are kept, nothing is written there. Other ssh options: SSH_OPTS="-p 2222 -i key"
#   --model-url  the model endpoint as this machine reaches it, e.g. https://box.example.ts.net: replaces
#                http://127.0.0.1:<port> in those settings
# Does: what the loop's scripts need, the repo's agents and Paseo (`harness setup --tools-only`), scripts/init.sh, a Paseo
# config with a new password, reap.sh every 10 minutes (cron; on a Mac launchd, which runs the daemon too).
# macOS starts this file with bash 3.2: no bash 4 syntax here, and no _common.sh.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
ROOT="$PWD"; NAME="$(hostname)"; LISTEN=""; SRC=""; MODEL_URL=""
while (( $# )); do case "$1" in
  --name) NAME="${2:?--name needs a value}"; shift 2;;
  --listen) LISTEN="${2:?--listen needs <ip>:<port>}"; shift 2;;
  --from) SRC="${2:?--from needs user@machine}"; shift 2;;
  --model-url) MODEL_URL="${2:?--model-url needs a URL}"; MODEL_URL="${MODEL_URL%/}"; shift 2;;
  *) echo "ERROR host-setup: unknown argument $1" >&2; exit 2;;
esac; done

MAC=0; [[ "$(uname -s)" == Darwin ]] && MAC=1
HOST_ENV="$HOME/.config/harness-host.env"
if (( MAC )); then
  # The scripts are written for bash 4+, GNU tools and python >= 3.11; macOS has bash 3.2, BSD tools and python 3.9.
  # Agents get Homebrew's first in PATH; the user's own terminals stay as they are.
  export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
  command -v brew >/dev/null || { echo "ERROR host-setup: Homebrew is missing (https://brew.sh)" >&2; exit 1; }
  need=()
  for f in bash coreutils findutils flock gh gnu-sed grep jq python@3.13 rsync; do
    brew list --formula "$f" >/dev/null 2>&1 || need+=("$f")
  done
  command -v npm >/dev/null || need+=(node)
  if (( ${#need[@]} )); then echo "+ brew install ${need[*]}"; brew install --quiet "${need[@]}"; fi
  b=$(brew --prefix); gnu=""
  for f in coreutils findutils gnu-sed grep; do gnu+="$b/opt/$f/libexec/gnubin:"; done
  mkdir -p "${HOST_ENV%/*}"
  cat >"$HOST_ENV" <<EOF
# Written by harness/agents/host_setup.sh: the environment of the agents on this Mac.
export HARNESS_AGENT_HOST=1
export TMPDIR=/tmp   # the default is so long that unix sockets in test folders pass macOS's 104-byte limit
export PATH="\$HOME/.local/bin:\$HOME/.opencode/bin:\$HOME/.bun/bin:$gnu$b/opt/python@3.13/libexec/bin:$b/bin:$(dirname "$(command -v npm)"):/usr/local/bin:\$PATH"
EOF
  # Every login shell puts the system folders first again (/etc/zprofile, /etc/profile): undo that, for agents only.
  rc="$HOME/.bash_profile"  # bash reads only the first of these that exists: never add one that hides another
  for f in .profile .bash_login .bash_profile; do [[ ! -f "$HOME/$f" ]] || rc="$HOME/$f"; done
  for f in "$HOME/.zprofile" "$rc"; do
    grep -qs '# harness-host$' "$f" || printf '%s\n' '' \
      'if [ -n "${HARNESS_AGENT_HOST:-}" ]; then . "$HOME/.config/harness-host.env"; fi # harness-host' >>"$f"
  done
  . "$HOST_ENV"
fi
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:$HOME/.bun/bin:$PATH"

scripts/harness setup --runner paseo --tools-only --yes
PROJECT=$(scripts/harness config --get project.name)
[[ ! -f scripts/init.sh ]] || bash scripts/init.sh

if [[ -n "$SRC" ]]; then
  command -v rsync >/dev/null || { echo "ERROR host-setup: --from needs rsync" >&2; exit 1; }
  mkdir -p ~/.config/opencode ~/.omp/agent
  copy() { rsync -a --ignore-existing -e "ssh ${SSH_OPTS:-} -o BatchMode=yes" "$@" 2>/dev/null || true; }  # some do not exist
  copy "$SRC":.config/opencode/{opencode.json,opencode.jsonc,package.json,package-lock.json,skills} ~/.config/opencode/
  copy "$SRC":.omp/agent/{models.yml,skills} ~/.omp/agent/  # its sessions and databases belong to one machine
  chmod 600 ~/.config/opencode/opencode.json* ~/.omp/agent/models.yml 2>/dev/null || true
  [[ ! -f ~/.config/opencode/package.json ]] || (cd ~/.config/opencode && npm install --silent) || true
  [[ -n "$(ls ~/.config/opencode/opencode.json* ~/.omp/agent/models.yml 2>/dev/null)" ]] \
    || echo "WARN no settings came from $SRC; does this work: ssh ${SSH_OPTS:-} $SRC true"
fi
for f in ~/.config/opencode/opencode.json ~/.config/opencode/opencode.jsonc ~/.omp/agent/models.yml; do
  [[ -f "$f" ]] && grep -qiE 'baseurl.*http://(127\.0\.0\.1|localhost):' "$f" || continue
  if [[ -n "$MODEL_URL" ]]; then sed -i -E "/baseurl/I s#http://(127\.0\.0\.1|localhost):[0-9]+#$MODEL_URL#" "$f"
  else echo "WARN $f expects a model endpoint on this machine: run one, or pass --model-url"; fi
done

bcrypt() {  # bcrypt <password>: its hash, the only form Paseo accepts. Linux: libcrypt, through perl. macOS: its own htpasswd
  local h re='^\$2[aby]\$12\$[./A-Za-z0-9]{53}$' salt
  salt=$(head -c 16 /dev/urandom | base64 | tr + . | cut -c1-21)e
  h=$(printf %s "$1" | perl -e 'print crypt(<STDIN>, $ARGV[0])' "\$2b\$12\$$salt" 2>/dev/null || true)
  [[ "$h" =~ $re ]] || h=$(printf %s "$1" | htpasswd -niBC 12 x 2>/dev/null | sed -n 's/^x://p' || true)
  [[ "$h" =~ $re ]] && echo "$h"
}
CFG=~/.paseo/config.json
PWFILE=~/.paseo/harness-new-password  # the config has only the hash: this stays until the password was printed
if [[ ! -f "$CFG" ]]; then
  if [[ -z "$LISTEN" ]]; then
    ts=$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)  # the Mac app's own CLI
    ip=$("$ts" ip -4 2>/dev/null | head -1 || true)
    [[ -n "$ip" ]] || { echo "ERROR host-setup: no Tailscale address; sign in to Tailscale, or pass --listen" >&2; exit 1; }
    LISTEN="$ip:6767"
  fi
  pw=$(head -c 24 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=')
  hash=$(bcrypt "$pw") || { echo "ERROR host-setup: cannot make a bcrypt hash with perl or htpasswd; install htpasswd" >&2; exit 1; }
  mkdir -p ~/.paseo
  (umask 077; printf '%s\n' "$pw" >"$PWFILE"
    jq -n --arg l "$LISTEN" --arg p "$hash" '{"$schema":"https://paseo.sh/schemas/paseo.config.v1.json",version:1,
    daemon:{listen:$l,agentProfiles:[],auth:{password:$p}},pluginsEnabled:false,
    agents:{providers:{omp:{enabled:true}}},features:{webUi:{enabled:true}}}' >"$CFG.new")
  mv "$CFG.new" "$CFG"
fi
NEWPW=$(cat "$PWFILE" 2>/dev/null || true)
# A config that was here (the Paseo app's, another project's) is kept, but the loop has to reach it, with a password.
listen=$(jq -r '.daemon.listen // ""' "$CFG")
case "$listen" in
  ""|0.0.0.0*|127.*|localhost*|\[::1\]*|/*) echo "WARN $CFG: daemon.listen is '$listen'; the loop's machine needs <address>:<port> there";;
esac
[[ -z "$LISTEN" || "$LISTEN" == "$listen" ]] || echo "WARN $CFG exists, so --listen $LISTEN is not used: change daemon.listen there"
jq -e '.daemon.auth.password // "" | length > 0' "$CFG" >/dev/null || echo "WARN $CFG: no password; run paseo daemon set-password"

launch() {  # launch <label> <log> <launchd keys, JSON> <command>: a launchd job in the agents' environment
  local plist="$HOME/Library/LaunchAgents/$1.plist"
  mkdir -p "${plist%/*}" "${2%/*}"
  python3 - "$@" >"$plist.new" <<'PY'
import json, plistlib, sys
label, log, keys, cmd = sys.argv[1:]
job = {"Label": label, "ProgramArguments": ["/bin/bash", "-c", '. "$HOME/.config/harness-host.env"; ' + cmd],
       "RunAtLoad": True, "StandardOutPath": log, "StandardErrorPath": log}
sys.stdout.buffer.write(plistlib.dumps(job | json.loads(keys)))
PY
  # A loaded daemon is left alone: reloading it would end the agents it runs. The cleanup follows a moved checkout.
  if [[ "$1" == harness.reap.* ]] && ! cmp -s "$plist.new" "$plist"; then
    launchctl bootout "gui/$UID/$1" >/dev/null 2>&1 || true
    for ((i = 0; i < 30; i++)); do launchctl print "gui/$UID/$1" >/dev/null 2>&1 || break; sleep 1; done  # a running one takes a while
  fi
  mv "$plist.new" "$plist"
  launchctl print "gui/$UID/$1" >/dev/null 2>&1 || launchctl bootstrap "gui/$UID" "$plist" \
    || echo "WARN launchd did not load $plist: log in on this Mac's own screen, then run this again"
}
log="$HOME/.$PROJECT/logs/reap.log"; mkdir -p "${log%/*}"
if (( MAC )); then  # not cron: it cannot read the login keychain, where gh keeps its token
  pid=$(jq -r '.pid // empty' ~/.paseo/paseo.pid 2>/dev/null || true)
  if ! launchctl print "gui/$UID/harness.paseo" >/dev/null 2>&1 && [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    echo "WARN a Paseo daemon runs (pid $pid) without the agents' environment: quit the app or 'paseo daemon stop', run this again"
  else  # caffeinate -s: no sleep on mains power while the daemon lives. Interactive: launchd slows other jobs down
    launch harness.paseo "$HOME/Library/Logs/harness.paseo.log" \
      '{"KeepAlive": {"SuccessfulExit": false}, "ProcessType": "Interactive"}' \
      'ulimit -n 10240; caffeinate -s -w $$ & exec paseo daemon run'
  fi
  launch "harness.reap.$PROJECT" "$log" '{"StartInterval": 600}' \
    "cd $(printf %q "$ROOT") && REAP_LOCAL_ONLY=1 exec bash harness/agents/reap.sh"
else
  # cron starts with an almost empty PATH: keep the directories the tools are in now (as merge_loop.sh --install does)
  path="$HOME/.local/bin"
  for t in paseo node gh jq python3 git; do
    p=$(type -P "$t" || true); p="${p%/*}"
    [[ -z "$p" || ":$path:/usr/bin:/bin:" == *":$p:"* ]] || path+=":$p"
  done
  path+=":/usr/local/bin:/usr/bin:/bin"
  line="*/10 * * * * cd $(printf %q "$ROOT") && REAP_LOCAL_ONLY=1 PATH=$(printf %q "$path") bash harness/agents/reap.sh >>$(printf %q "$log") 2>&1 # $PROJECT-reap"
  others=$(crontab -l 2>/dev/null | grep -v "# $PROJECT-reap\$" || true)
  printf '%s\n' ${others:+"$others"} "$line" | crontab -
fi

policy=$(scripts/harness config --get policy.file); table="[[agents.host]]"; into="$policy"
hosts_file=$(python3 -c 'import sys, tomllib
print(tomllib.load(open(sys.argv[1], "rb")).get("agents", {}).get("hosts_file", ""))' "$policy")
[[ -z "$hosts_file" ]] || { table="[[host]]"; into="$hosts_file"; }
echo; echo "host ok: $NAME. Left to do:"
gh auth status >/dev/null 2>&1 || echo "- here: gh auth login"
(( MAC )) || echo "- here: paseo daemon start"
echo "- on the loop's machine, the daemon's password, mode 600, in ~/.$PROJECT/secrets/paseo-$NAME:"
if [[ -n "$NEWPW" ]]; then echo "    mkdir -p ~/.$PROJECT/secrets && install -m600 /dev/stdin ~/.$PROJECT/secrets/paseo-$NAME <<<'$NEWPW'"
else echo "    (unchanged; another project that uses this machine has the same file)"; fi
cat <<EOF
- on the loop's machine, add to $into:
    $table
    name = "$NAME"
    paseo = "$listen"
    max_builders = 1
    max_reviewers = 1
    project_root = "$ROOT"
    secret = "file:~/.$PROJECT/secrets/paseo-$NAME"
EOF
rm -f "$PWFILE"
