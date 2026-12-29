#!/usr/bin/env bash
# The gate: everything that has to pass before a change is handed over. CI runs this same file.
# Keep it fast and quiet: one ERROR line per failed step, full output in .logs/<step>.log.
set -uo pipefail
SECONDS=0   # bash inherits it from the environment
cd "$(dirname "$0")/.."
mkdir -p .logs
# name|command   (all steps run, so one pass shows every problem)
STEPS=(
  "graph|scripts/harness graph check"
  "docs|scripts/harness docs-check"
  {{test_step}}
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
