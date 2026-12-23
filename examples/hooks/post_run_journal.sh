#!/bin/sh
# A post_run hook (user config only): append one line per run to a journal outside every tree.
# It runs after the result is final: its failure changes nothing but a warning and the record's
# hooks.post_run. It runs in /, so it touches nothing of the tree.
# VERIFYCTL_RESULT and VERIFYCTL_REASON are set for post_run only (the reason is empty for a pass).
set -eu
journal="${HOOK_JOURNAL:-${XDG_STATE_HOME:-$HOME/.local/state}/verifyctl-hooks/journal.log}"
mkdir -p "$(dirname "$journal")"
printf '%s %s %s %s result=%s reason=%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$VERIFYCTL_RUN_ID" "$VERIFYCTL_TIER" \
    "$VERIFYCTL_REPO" "$VERIFYCTL_RESULT" "$VERIFYCTL_REASON" >> "$journal"
