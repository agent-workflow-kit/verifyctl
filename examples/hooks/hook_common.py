"""Shared helpers of the two example Stop-type hooks (stdlib only, no verifyctl import).

The hooks call the `verifyctl` command line and read its JSON; nothing else. See docs/hooks.md.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

# What `verifyctl` needs after the deadline to stop the running step and finish: the default
# `kill_grace` (10s) plus 7s (docs/interface.md, Deadline), and a margin. Raise it if your
# config sets a larger `kill_grace`.
STOP_ALLOWANCE_S = 17
MARGIN_S = 13


def note(text: str) -> None:
    """A line for the person running the hook (stderr), never part of the answer."""
    print(f"verifyctl-hook: {text}", file=sys.stderr)


def read_payload(stream: Any) -> dict[str, Any]:
    """The hook input. ASSUMED shape (confirm it in a live session): one JSON object with
    `cwd`, `session_id` and `stop_hook_active`. Anything else is an empty payload."""
    try:
        payload = json.loads(stream.read())
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def tree_of(payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd and Path(cwd).is_dir():
        return cwd
    return None


def safe_name(session_id: object) -> str:
    """A file name for the `--output` file; a session id is not trusted to be one."""
    if isinstance(session_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
        return session_id
    return "session"


def deadline_s(limit_s: int) -> int | None:
    """The `--deadline` for a hook that the harness stops after `limit_s` seconds."""
    value = limit_s - STOP_ALLOWANCE_S - MARGIN_S
    return value if value >= 5 else None


def call(exe: str, args: list[str], limit_s: int) -> tuple[int | None, str]:
    """Run `verifyctl`. Returns (exit code, stdout); the code is None if it had to be abandoned.

    Never SIGKILL: on our own timeout the child gets SIGTERM, which makes it stop the running
    step and record `interrupted`; a second wait is all we do after that.
    """
    try:
        child = subprocess.Popen(
            [exe, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        note(f"cannot start {exe}: {exc.strerror}")
        return None, ""
    try:
        out, _ = child.communicate(timeout=limit_s)
    except subprocess.TimeoutExpired:
        child.terminate()
        try:
            out, _ = child.communicate(timeout=30)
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
