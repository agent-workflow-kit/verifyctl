"""Shared helpers of the two example Stop-type hooks (stdlib only, no verifyctl import).

The hooks call the `verifyctl` command line and read its JSON; nothing else. See docs/hooks.md.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# What `verifyctl` needs after the deadline to stop the running step and finish: the default
# `kill_grace` (10s) plus 7s (docs/interface.md, Deadline), and a margin. Raise it if your
# config sets a larger `kill_grace`.
STOP_ALLOWANCE_S = 17
MARGIN_S = 13
# The largest `--hook-limit` the scripts accept (a day); anything else is "no decision".
MAX_LIMIT_S = 86400


def note(text: str) -> None:
    """A line for the person running the hook (stderr), never part of the answer."""
    print(f"verifyctl-hook: {text}", file=sys.stderr)


def read_payload(stream: Any) -> dict[str, Any]:
    """The hook input. ASSUMED shape (confirm it in a live session): one JSON object with
    `cwd`, `session_id` and `stop_hook_active`. Anything else is an empty payload."""
    try:
        payload = json.loads(stream.read())
    except (OSError, ValueError, RecursionError):  # invalid UTF-8 is a ValueError
        return {}
    return payload if isinstance(payload, dict) else {}


def tree_of(payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    try:
        if isinstance(cwd, str) and cwd and Path(cwd).is_dir():
            return cwd
    except (OSError, ValueError):  # a name too long for the file system, a NUL
        pass
    return None


def safe_name(session_id: object) -> str:
    """A file name for the `--output` file; a session id is not trusted to be one."""
    if isinstance(session_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
        return session_id
    return "session"


def valid_limit(limit_s: int) -> bool:
    return 1 <= limit_s <= MAX_LIMIT_S


def deadline_s(limit_s: float) -> int | None:
    """The `--deadline` for a hook that the harness stops after `limit_s` seconds."""
    value = int(limit_s) - STOP_ALLOWANCE_S - MARGIN_S
    return value if value >= 5 else None


class Budget:
    """The hook's time limit, counted from a monotonic start: what git, `last` and the dry run
    use up is not available to the run."""

    def __init__(self, limit_s: int) -> None:
        self.limit_s = limit_s
        self._start = time.monotonic()

    def remaining(self) -> float:
        return max(0.0, self.limit_s - (time.monotonic() - self._start))

    def left(self, cap_s: float) -> float:
        """The time for one call: `cap_s`, but never more than what remains (at least 1s)."""
        return max(1.0, min(cap_s, self.remaining()))


def call(exe: str, args: list[str], limit_s: float) -> tuple[int | None, str]:
    """Run `verifyctl`. Returns (exit code, stdout); the code is None if it had to be abandoned.

    Never SIGKILL: on our own timeout the child gets SIGTERM, which makes it stop the running
    step and record `interrupted`; a second wait (at most 30s, and at most `limit_s`) is all we
    do after that. A `verifyctl` that ignores SIGTERM is abandoned, not killed: it ends by its own
    `--deadline`.
    """
    try:
        child = subprocess.Popen(
            [exe, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",  # repository output may not be UTF-8
        )
    except (OSError, ValueError) as exc:
        note(f"cannot start {exe}: {getattr(exc, 'strerror', None) or exc}")
        return None, ""
    try:
        out, _ = child.communicate(timeout=limit_s)
    except subprocess.TimeoutExpired:
        child.terminate()
        try:
            out, _ = child.communicate(timeout=min(30.0, limit_s))
        except subprocess.TimeoutExpired:
            note("verifyctl did not stop after SIGTERM; abandoned, not verified")
            return None, ""
    return child.returncode, out


def parse_json(out: str) -> dict[str, Any] | None:
    """One JSON object of this major version, which is not an error envelope; else None."""
    try:
        doc = json.loads(out)
    except ValueError:
        return None
    if not isinstance(doc, dict) or "error" in doc:
        return None
    version = doc.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        return None
    return doc


def parse_decision(out: str) -> dict[str, Any] | None:
    """A `decide` document, or None: that is "no decision", which is not verified."""
    doc = parse_json(out)
    if doc is None or doc.get("decision") not in ("allow", "block"):
        return None
    if not isinstance(doc.get("verified"), bool):
        return None
    return doc


def block_text(doc: dict[str, Any]) -> str:
    """The reason to give the worker. `reason` is fixed words and numbers made by verifyctl;
    the `summary` is repository output, introduced by its own header line."""
    parts = [str(doc.get("reason", "the check did not pass"))]
    summary = doc.get("summary")
    if isinstance(summary, dict):
        parts.append(str(summary.get("header", "")))
        for step in summary.get("steps", []):
            label = step.get("name") or "step"
            parts.append(f"--- {label}: {step.get('status')} (exit {step.get('exit_code')})")
            parts.append(str(step.get("tail", "")))
    return "\n".join(p for p in parts if p)


def finish(doc: dict[str, Any] | None) -> int:
    """Turn a decision into the hook's answer. Always exit 0; a block is printed as JSON.

    ASSUMED about the harness (confirm it in a live session): a Stop-type hook blocks by
    printing {"decision": "block", "reason": ...} on stdout, or by exiting 2 with the reason
    on stderr. This example uses the first.
    """
    if doc is None:
        note("no decision from verifyctl; the work is NOT verified")
        return 0
    if doc["decision"] == "block":
        print(json.dumps({"decision": "block", "reason": block_text(doc)}))
        return 0
    if not doc["verified"]:
        note(f"allowed but NOT verified (code {doc.get('code')}): {doc.get('reason')}")
    return 0


def guarded(run: Callable[[], int]) -> int:
    """Run a hook; whatever goes wrong inside it is "no decision" (exit 0, NOT verified), never
    a traceback: a crashing hook must not look like a block or a pass."""
    try:
        return run()
    except Exception as exc:  # noqa: BLE001 - the hook must always answer
        note(f"internal error ({type(exc).__name__}); not verified")
        return finish(None)
