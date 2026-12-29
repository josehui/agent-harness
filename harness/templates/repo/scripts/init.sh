#!/usr/bin/env bash
# Make a fresh clone or worktree ready to build and test. Idempotent. CI runs it too.
set -euo pipefail
cd "$(dirname "$0")/.."
{{setup}}
