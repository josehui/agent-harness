#!/usr/bin/env bash
# The gate: everything that has to pass before a change is handed over. CI runs this same file.
# Keep it fast and quiet: one ERROR line per failed step, full output in .logs/<step>.log.
set -uo pipefail
SECONDS=0   # bash inherits it from the environment
cd "$(dirname "$0")/.."
mkdir -p .logs
# The loop's tests take minutes. CI runs them always; here only when the branch touches what they cover.
LOOP=(agent_shell ask_director contracts_loop dash_actions dash_install dash_state hosts loop_waste perf_nightly rebase requests_loop runner)
SKIP=""
if [[ -z "${CI:-}" ]] && git diff --quiet main -- harness/agents harness/dash harness/perf_nightly.py harness/runner.py harness/loop.py harness/setup.py harness/config.py harness/graph.py harness/policy.py; then
  SKIP=$(printf -- '--ignore=tests/test_%s.py ' "${LOOP[@]}")
fi
export SKIP
# name|command   (all steps run, so one pass shows every problem)
STEPS=(
  "graph|scripts/harness graph check"
  "docs|scripts/harness docs-check"
  "format|uv run ruff format --check ."
  "lint|uv run ruff check ."
  "shell|for f in harness/agents/*.sh scripts/*.sh; do bash -n \$f || exit 1; done"
  "tests|uv run pytest -q -n auto $SKIP"
)
failed=()
for step in "${STEPS[@]}"; do
  name="${step%%|*}"
  if ! bash -c "${step#*|}" >".logs/$name.log" 2>&1; then
    failed+=("$name")
    echo "ERROR $name: $(grep -m1 -iE 'error|fail' ".logs/$name.log" | cut -c1-160) (see .logs/$name.log)"
  fi
done
if (( ${#failed[@]} )); then echo "check FAILED: ${#failed[@]}/${#STEPS[@]} steps failed (${failed[*]}) in ${SECONDS}s"; exit 1; fi
echo "check ok: ${#STEPS[@]} steps"
