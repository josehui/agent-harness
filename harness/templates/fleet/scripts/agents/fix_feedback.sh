#!/usr/bin/env bash
exec bash "$(dirname "${BASH_SOURCE[0]}")/../../harness/agents/fix_feedback.sh" "$@"
