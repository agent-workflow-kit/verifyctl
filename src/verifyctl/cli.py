"""Command line entry point (interface.md, Commands)."""

from __future__ import annotations

import sys
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    # TODO(#4): parse the command line, the global flags, and map errors to exit codes.
    print("verifyctl: no command is implemented yet", file=sys.stderr)
    return 2
