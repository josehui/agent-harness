#!/usr/bin/env bash
exec bash "$(dirname "${BASH_SOURCE[0]}")/../../harness/agents/ask_director.sh" "$@"
