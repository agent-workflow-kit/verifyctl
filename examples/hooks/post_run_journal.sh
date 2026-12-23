#!/bin/sh
# A post_run hook (user config only): append one line per run to a journal outside every tree.
# It runs after the result is final: its failure changes nothing but a warning and the record's
# hooks.post_run. It runs in /, so it touches nothing of the tree.
# VERIFYCTL_RESULT and VERIFYCTL_REASON are set for post_run only (the reason is empty for a pass).
# Every value loses its control characters (a newline would forge a second journal line).
set -eu
journal="${HOOK_JOURNAL:-${XDG_STATE_HOME:-$HOME/.local/state}/verifyctl-hooks/journal.log}"
mkdir -p "$(dirname "$journal")"
clean() { printf '%s' "$1" | tr -d '\000-\037\177'; }
printf '%s %s %s %s result=%s reason=%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(clean "$VERIFYCTL_RUN_ID")" "$(clean "$VERIFYCTL_TIER")" \
    "$(clean "$VERIFYCTL_REPO")" "$(clean "$VERIFYCTL_RESULT")" "$(clean "$VERIFYCTL_REASON")" \
    >> "$journal"
