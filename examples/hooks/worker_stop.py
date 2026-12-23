#!/usr/bin/env python3
"""A worker's Stop or SubagentStop hook: run the `lite` tier on the worker's change.

    worker_stop.py --base REF [--verifyctl PATH] [--output-dir DIR] [--hook-limit SECONDS]

Reads the hook payload (JSON) on stdin, calls `verifyctl decide`, and prints a block decision
only when `decide` says `block`. Everything else lets the worker stop: `allow` is advisory, and
the note on stderr says whether it was verified. See docs/hooks.md.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import hook_common as hc


def main(argv: list[str], stdin: object) -> int:
    return hc.guarded(lambda: _main(argv, stdin))


def _main(argv: list[str], stdin: object) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="the commit the task started from")
    parser.add_argument("--verifyctl", default="verifyctl")
    parser.add_argument("--output-dir", default=None, help="outside every working tree")
    parser.add_argument("--hook-limit", type=int, default=600, help="the harness time limit (s)")
    args = parser.parse_args(argv)

    budget = hc.Budget(args.hook_limit)
    payload = hc.read_payload(stdin)
    tree = hc.tree_of(payload)
    deadline = hc.deadline_s(budget.remaining()) if hc.valid_limit(args.hook_limit) else None
    if tree is None or deadline is None:
        hc.note("no usable working directory or time limit")
        return hc.finish(None)
    out_dir = Path(args.output_dir or tempfile.mkdtemp(prefix="verifyctl-hook-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    output = out_dir / f"{hc.safe_name(payload.get('session_id'))}.json"
    code, out = hc.call(
        args.verifyctl,
        [
            "--tree", tree, "decide", "--tier", "lite", "--base", args.base,
            "--deadline", f"{deadline}s", "--output", str(output),
        ],
        budget.left(args.hook_limit),
    )  # fmt: skip
    return hc.finish(hc.parse_decision(out) if code == 0 else None)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
