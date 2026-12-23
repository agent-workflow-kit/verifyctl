#!/usr/bin/env python3
"""A lead's Stop hook: run the `full` tier unless a clean pass already covers this commit.

    lead_stop.py --base REF [--verifyctl PATH] [--output-dir DIR] [--hook-limit SECONDS]

1. Skip when `last` finds a clean pass at exactly HEAD and the tree is clean.
2. Size the run with `--dry-run` (`time_bound.total_s`); do not start a run that cannot finish
   inside the hook's limit.
3. Otherwise `decide --tier full --scope all` with a deadline.

See docs/hooks.md.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

import hook_common as hc


def git(tree: str, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", tree, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def clean_pass_at_head(exe: str, tree: str, limit: float) -> bool:
    head = git(tree, "rev-parse", "HEAD")
    status = git(tree, "status", "--porcelain")
    if head is None or status is None or status.strip():
        return False
    code, out = hc.call(exe, ["--tree", tree, "last", "--tier", "full", "--json"], limit)
    doc = hc.parse_json(out) if code == 0 else None
    return doc is not None and doc.get("commit") == head.strip()


def main(argv: list[str], stdin: object) -> int:
    return hc.guarded(lambda: _main(argv, stdin))


def _main(argv: list[str], stdin: object) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="the commit the item started from")
    parser.add_argument("--verifyctl", default="verifyctl")
    parser.add_argument("--output-dir", default=None, help="outside every working tree")
    parser.add_argument("--hook-limit", type=int, default=1800, help="the harness time limit (s)")
    args = parser.parse_args(argv)

    if not hc.valid_limit(args.hook_limit):
        hc.note(f"--hook-limit must be 1 to {hc.MAX_LIMIT_S} seconds")
        return hc.finish(None)
    budget = hc.Budget(args.hook_limit)
    payload = hc.read_payload(stdin)
    tree = hc.tree_of(payload)
    if tree is None:
        hc.note("no usable working directory")
        return hc.finish(None)
    if clean_pass_at_head(args.verifyctl, tree, budget.left(60)):
        hc.note("a clean pass of the full tier exists at HEAD; not running it again")
        return 0

    flags = ["--tier", "full", "--base", args.base, "--scope", "all"]
    dry_run = ["--tree", tree, "run", *flags, "--dry-run", "--json"]
    code, out = hc.call(args.verifyctl, dry_run, budget.left(120))
    plan = hc.parse_json(out) if code == 0 else None
    bound = plan.get("time_bound") if plan else None
    if not isinstance(bound, dict) or not isinstance(bound.get("total_s"), (int, float)):
        hc.note(f"the dry run gave no plan (exit {code}): nothing to run or a bad call")
        return hc.finish(None)
    # `decide` gets a deadline, so the worst case must fit the deadline, not the whole limit.
    deadline = hc.deadline_s(budget.remaining())
    if deadline is None:
        hc.note(f"no time is left of the {args.hook_limit}s hook limit; not started, NOT verified")
        return hc.finish(None)
    if bound["total_s"] > deadline:
        hc.note(
            f"the full tier can take up to {bound['total_s']:.0f}s, over the hook limit "
            f"of {args.hook_limit}s (its deadline is {deadline}s); not started, NOT verified"
        )
        return hc.finish(None)

    out_dir = Path(args.output_dir or tempfile.mkdtemp(prefix="verifyctl-hook-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    output = out_dir / f"{hc.safe_name(payload.get('session_id'))}-full.json"
    code, out = hc.call(
        args.verifyctl,
        ["--tree", tree, "decide", *flags, "--deadline", f"{deadline}s", "--output", str(output)],
        budget.left(args.hook_limit),
    )
    return hc.finish(hc.parse_decision(out) if code == 0 else None)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
