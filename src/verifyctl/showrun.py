"""``show-run`` (interface.md, show-run; design D44): a stored record by run id, or a bounded
tail of one step's stored log.

The id is checked against the run id form by the command line before this module is called, so
no path can be built from it. No working tree and no config are used: the stored log was masked
when it was written, and its tail is cleaned again and masked with the built-in patterns only.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from verifyctl import records
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.logs import log_name, strip_dropped
from verifyctl.logtail import log_tail
from verifyctl.output import SCHEMA_VERSION
from verifyctl.recordschema import RUN_ID_PATTERN, RunResult
from verifyctl.statedir import state_root
from verifyctl.summary import HEADER, MAX_BYTES, MIN_BYTES

DEFAULT_BYTES = 1500
# More digits than any position: the number is not built, it is out of range.
_MAX_POSITION_DIGITS = 6
HOOK_SELECTORS = ("hook:pre_run", "hook:post_run")
_RUN_ID = re.compile(RUN_ID_PATTERN)


@dataclass(frozen=True)
class Shown:
    payload: Mapping[str, Any]  # the --json document
    human: str
    warnings: tuple[str, ...]


def valid_run_id(value: str) -> bool:
    return _RUN_ID.fullmatch(value) is not None


def _usage(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.USAGE, message)


def _step_position(steps: Sequence[Mapping[str, Any]], selector: str) -> int:
    """The 1-based position ``selector`` names: all (ASCII) digits is a position, anything else
    is the name of exactly one step."""
    count = len(steps)
    if selector.isascii() and selector.isdigit():
        digits = selector.lstrip("0")
        if len(digits) <= _MAX_POSITION_DIGITS and 1 <= int(digits or "0") <= count:
            return int(digits)
        raise _usage(f"--log: there is no step at position {selector[:20]}; the run has {count}")
    found = [i for i, step in enumerate(steps, 1) if step["name"] == selector]
    if len(found) == 1:
        return found[0]
    listing = ", ".join(f"{i} {step['name']}" for i, step in enumerate(steps, 1))
    if found:
        where = ", ".join(str(i) for i in found)
        raise _usage(f"--log: the name matches steps {where}; give a position ({listing})")
    raise _usage(f"--log: no step has that name; give a name or a position ({listing})")


def _record_text(record: Mapping[str, Any]) -> str:
    reason = f" ({record['reason']})" if record["reason"] else ""
    lines = [f"{record['run_id']} {record['tier']} {record['result']}{reason}"]
    lines.append(f"repo {record['repo']} commit {record['commit']}")
    lines.append(f"started {record['started']} finished {record['finished']}")
    lines += [f"{i} {s['name']} {s['status']}" for i, s in enumerate(record["steps"], 1)]
    return "\n".join(lines)


def execute(
    run_id: str,
    log: str | None,
    size: int | None,
    warn_now: Callable[[str], None] = lambda _message: None,
) -> Shown:
    """The record of ``run_id``, or with ``log`` the tail of that step's log (``size`` bytes,
    or the default). ``run_id`` is a valid run id. A result carries its warnings; an error cannot,
    so for an unknown id they go to ``warn_now`` before ``not_found`` is raised."""
    root = state_root()
    warnings: list[str] = []
    stored = records.find_run(root, run_id, warnings.append)
    if stored is None:
        for warning in warnings:
            warn_now(warning)
        raise VerifyctlError(ErrorCode.NOT_FOUND, f"no stored run {run_id}")
    with stored:
        # Re-serialised from the validated record, not copied from the file.
        model = RunResult.model_validate(stored.record)
        document: dict[str, Any] = model.model_dump(mode="json")
        if "wrapped" not in model.declaration.model_fields_set:
            # Unlike the other defaulted fields, the run schema allows no null here: the key is
            # present only when the record carried it.
            del document["declaration"]["wrapped"]
        if model.concurrency is None:
            # Only a run that opted into parallel packages has one (#76): absent, not null.
            del document["concurrency"]
        if log is None:
            return Shown(document, _record_text(document), tuple(warnings))
        position: int | None = None
        if log in HOOK_SELECTORS:
            # A hook has no position and no step name: the file name is built here (#72).
            hook = document["hooks"][log.removeprefix("hook:")]
            if hook is None or hook["log"] is None:
                raise VerifyctlError(ErrorCode.NOT_FOUND, f"{run_id} has no stored log for {log}")
            kind = log.removeprefix("hook:")
            what, name, shown = log, f"hook-{kind}.log", kind
        else:
            position = _step_position(document["steps"], log)
            step = document["steps"][position - 1]
            if step["log"] is None:
                raise VerifyctlError(
                    ErrorCode.NOT_FOUND, f"step {position} of {run_id} has no stored log"
                )
            what, shown = f"step {position}", step["name"]
            name = log_name(position, step["name"])
        data = records.read_stored_log(stored, name)
    if data is None:
        raise VerifyctlError(
            ErrorCode.NOT_FOUND, f"the log of {what} of {run_id} is gone (pruned?)"
        )
    limit = DEFAULT_BYTES if size is None else size
    assert MIN_BYTES <= limit <= MAX_BYTES
    tail = log_tail(strip_dropped(data), limit)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "position": position,
        "name": shown,
        "header": HEADER,
        "tail": tail,
        "bytes": len(tail.encode("utf-8")),
    }
    return Shown(payload, f"{HEADER}\n{tail}", tuple(warnings))
