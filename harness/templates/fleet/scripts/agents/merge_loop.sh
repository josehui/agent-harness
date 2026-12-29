#!/usr/bin/env bash
exec bash "$(dirname "${BASH_SOURCE[0]}")/../../harness/agents/merge_loop.sh" "$@"
