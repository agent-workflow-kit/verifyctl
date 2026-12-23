#!/bin/sh
# A pre_run hook (user config only): refuse to start the steps when the disk that holds the
# temporary directory is nearly full. A failing pre_run makes the run `fail` with reason
# `hook_failed` and no step runs; `decide` then answers allow, verified false.
# The hook runs in / with no inherited VERIFYCTL_* variables, so the threshold comes from a
# variable of its own (HOOK_MIN_FREE_KB, default 1048576 KiB = 1 GiB).
# It fails closed: a threshold or a free-space figure that is not a number is a failure.
set -eu
min_kb="${HOOK_MIN_FREE_KB:-1048576}"
case "$min_kb" in
    '' | *[!0-9]*)
        echo "HOOK_MIN_FREE_KB is not a number" >&2
        exit 1
        ;;
esac
if ! listing=$(df -Pk "${TMPDIR:-/tmp}" 2>/dev/null); then
    echo "cannot read the free space of ${TMPDIR:-/tmp}" >&2
    exit 1
fi
free_kb=$(printf '%s\n' "$listing" | awk 'NR == 2 { print $4 }')
case "$free_kb" in
    '' | *[!0-9]*)
        echo "the free space of ${TMPDIR:-/tmp} is not a number" >&2
        exit 1
        ;;
esac
if ! [ "$free_kb" -ge "$min_kb" ]; then
    echo "only ${free_kb} KiB free, need ${min_kb}" >&2
    exit 1
fi
