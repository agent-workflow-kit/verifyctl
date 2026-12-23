#!/bin/sh
# A pre_run hook (user config only): refuse to start the steps when the disk that holds the
# temporary directory is nearly full. A failing pre_run makes the run `fail` with reason
# `hook_failed` and no step runs; `decide` then answers allow, verified false.
# The hook runs in / with no inherited VERIFYCTL_* variables, so the threshold comes from a
# variable of its own.
set -eu
min_kb="${HOOK_MIN_FREE_KB:-1048576}"
free_kb=$(df -Pk "${TMPDIR:-/tmp}" | awk 'NR == 2 { print $4 }')
if [ "$free_kb" -lt "$min_kb" ]; then
    echo "only ${free_kb} KiB free, need ${min_kb}" >&2
    exit 1
fi
