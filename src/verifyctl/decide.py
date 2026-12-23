"""``decide``: run a tier and answer ``allow`` or ``block`` (interface.md, decide; design.md D37,
D38).

This holds no policy of its own beyond ``ROWS`` and ``ERRORS``, the mapping table of interface.md,
and the counter rule of ``counter``. A run is *counted* only when at least one step was started;
that single rule, with the table, decides every outcome. The command always has a document:
whatever ``run`` would refuse or fail with is a field of it, never an exit code.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from verifyctl import counter, labels, records, run, tree
from verifyctl.config import load_config
from verifyctl.counter import Counters, TreeId, Unusable
from verifyctl.errors import DeadlineExpired, ErrorCode, ExitCode, VerifyctlError
from verifyctl.gateway import SubprocessGateway, SystemClock
from verifyctl.hardgit import HardGit
from verifyctl.logs import secret_values
from verifyctl.output import SCHEMA_VERSION, printable
from verifyctl.statedir import state_root

DEFAULT_CAP = 3
DEFAULT_SUMMARY = 1500
MAX_REASON = 240
_TOKEN = re.compile(r"[a-z_]{1,32}")


class Count(Enum):
    """Whether an outcome is counted, given that a step was started."""

    NEVER = "never"
    IF_STARTED = "if_started"
    PARTIAL = "partial"  # as IF_STARTED, but only with ``--partial block``


@dataclass(frozen=True)
class Row:
    """One row of the mapping table. ``code`` is ``None`` where it is the run's own reason."""

    code: str | None
    counting: Count
    phrase: str  # fixed words: what happened, for a reason text


# Outcomes with a result: (``result``, ``reason``). ``fail`` with another reason is ``OTHER_FAIL``.
ROWS: dict[tuple[str, str | None], Row] = {
    ("pass", None): Row("pass", Count.NEVER, "the check passed"),
    ("fail", "step_failed"): Row("step_failed", Count.IF_STARTED, "a step failed"),
    ("fail", "hook_failed"): Row(
        "hook_failed", Count.IF_STARTED, "the pre-run hook did not pass; no step ran"
    ),
    ("fail", "interrupted"): Row("interrupted", Count.IF_STARTED, "the check was interrupted"),
    ("fail", "deadline"): Row("deadline", Count.IF_STARTED, "the check ran out of time"),
    ("not_declared", "no_declaration"): Row(
        "no_declaration", Count.NEVER, "nothing to run: no declaration for this tree"
    ),
    ("not_declared", "not_enabled"): Row(
        "not_enabled", Count.NEVER, "nothing to run: this repository is not enabled"
    ),
    ("not_declared", "no_steps"): Row(
        "no_steps", Count.NEVER, "nothing to run: the declaration has no steps for this tier"
    ),
    ("not_declared", "no_changes"): Row(
        "no_changes",
        Count.NEVER,
        "no changed files were found; the call lacked --base or --scope all",
    ),
    ("not_declared", "tier_missing"): Row(
        "tier_missing", Count.PARTIAL, "a selected package has no steps for this tier"
    ),
}
OTHER_FAIL = Row(None, Count.IF_STARTED, "the check did not pass")

# Outcomes with no result: the error code, or for a refusal its reason.
ERRORS: dict[str, Row] = {
    "busy": Row("busy", Count.NEVER, "the run was refused: the tree is busy"),
    "stale_step": Row(
        "stale_step", Count.NEVER, "the run was refused: a step of an earlier run is still there"
    ),
    "untrusted_tree": Row(
        "untrusted_tree", Count.NEVER, "the run was refused: the tree is not trusted"
    ),
    "usage": Row("usage", Count.NEVER, "the run could not start: a usage error"),
    "invalid_config": Row("invalid_config", Count.NEVER, "the run could not start: bad config"),
    "invalid_declaration": Row(
        "invalid_declaration", Count.NEVER, "the run could not start: the declaration is invalid"
    ),
    "bad_base": Row("bad_base", Count.NEVER, "the run could not start: the base is not usable"),
    "not_a_work_tree": Row(
        "not_a_work_tree", Count.NEVER, "the run could not start: not a working tree"
    ),
    "git_unavailable": Row(
        "git_unavailable", Count.NEVER, "the run could not start: git is not usable"
    ),
    "interrupted": Row("interrupted", Count.NEVER, "the check was interrupted before any step"),
    "deadline": Row("deadline", Count.NEVER, "the check ran out of time before any step"),
    "internal": Row("internal", Count.NEVER, "the run ended with an internal error"),
}
UNKNOWN_ERROR = ERRORS["internal"]

COUNTER_UNAVAILABLE = "counter_unavailable"
COUNTER_PHRASE = "the check did not pass and the retry counter cannot be used, so it is not blocked"


@dataclass(frozen=True)
class Facts:
    """What the run came to, as far as the table needs it."""

    result: str | None  # the run's result; ``None`` for an error
    reason: str | None  # the run's reason, or for an error its code or refusal reason
    started: bool  # at least one step was started


def row_of(facts: Facts) -> Row:
    """The row of the mapping table that ``facts`` falls in."""
    if facts.result is None:
        return ERRORS.get(facts.reason or "", UNKNOWN_ERROR)
    found = ROWS.get((facts.result, facts.reason))
    if found is not None:
        return found
    if facts.result == "fail":
        return OTHER_FAIL
    return Row(None, Count.NEVER, "not verified")  # a result this version does not know


def _token(text: str | None) -> str:
    return text if text is not None and _TOKEN.fullmatch(text) else "internal"


def counts(row: Row, facts: Facts, partial: str) -> bool:
    """Whether the outcome is counted (before the counter's own limits)."""
    if not facts.started or row.counting is Count.NEVER:
        return False
    return row.counting is Count.IF_STARTED or partial == "block"


@dataclass(frozen=True)
class Decision:
    decision: str
    verified: bool
    code: str
    reason: str
    attempt: int | None = None
    exhausted: bool = False
    counted: bool = False


def _block_text(row: Row, attempt: int, cap: int) -> str:
    return f"{row.phrase}; attempt {attempt} of {cap}; fix it and finish again"


def _exhausted_text(row: Row, verdict: counter.Verdict, cap: int) -> str:
    if verdict.limit == "total":
        limit = f"failed {counter.CEILING_FACTOR * cap} times in all, past the limit of "
        limit += f"{counter.CEILING_FACTOR} x {cap}"
    else:
        limit = f"attempt {verdict.attempt} is past the limit of {cap}"
    return f"{row.phrase}; {limit}; not verified; report this to a human"


def decision_for(
    facts: Facts, cap: int, partial: str, verdict: counter.Verdict | None, *, wrote: bool
) -> Decision:
    """The decision for ``facts``. ``verdict`` is the counter's answer, given exactly when the
    outcome is counted; ``wrote`` says the counter was written (not with ``--no-count``)."""
    row = row_of(facts)
    code = _token(row.code if row.code is not None else facts.reason)
    if facts.result == "pass":
        return Decision("allow", True, code, row.phrase)
    if verdict is None:
        return Decision("allow", False, code, row.phrase)
    if verdict.exhausted:
        text = _exhausted_text(row, verdict, cap)
        return Decision("allow", False, code, text, verdict.attempt, True, False)
    text = _block_text(row, verdict.attempt, cap)
    return Decision("block", False, code, text, verdict.attempt, False, wrote)


def unavailable() -> Decision:
    return Decision("allow", False, COUNTER_UNAVAILABLE, COUNTER_PHRASE)


# --- the run ---


def _cap(args: argparse.Namespace, config: Any) -> int:
    if args.max_attempts is not None:
        return int(args.max_attempts)
    return DEFAULT_CAP if config is None else int(config.max_attempts)


def _identify(args: argparse.Namespace, config: Any) -> TreeId | None:
    """The tree whose counter this is; ``None`` when it cannot be found (the run then reports
    why, and nothing is counted)."""
    if config is None:
        return None
    try:
        git = HardGit.find(SubprocessGateway(), os.environ, config.git_bin)
        found = tree.locate(args.tree or ".", git)
        return TreeId.of(found.root)
    except (VerifyctlError, OSError):
        return None


def _wait_s(args: argparse.Namespace) -> float:
    """How long the counter lock may be waited for: its own bound, or less when the deadline
    leaves less (interface.md, Deadline)."""
    at = run.deadline_at(args)
    if at is None:
        return counter.LOCK_WAIT_S
    return max(0.0, min(counter.LOCK_WAIT_S, at - SystemClock().monotonic()))


def _started(payload: dict[str, Any]) -> bool:
    return any(step["status"] != "not_run" for step in payload["steps"])


def _labels(args: argparse.Namespace, config: Any) -> dict[str, str]:
    """The labels as ``run`` stores them. With an unusable config no ``mask_env`` is known, so
    nothing is echoed: a secret could not be masked. A key that holds a secret is a usage error
    (``ValueError`` from ``labels.masked``), as for ``run``."""
    if config is None:
        return {}
    return labels.masked(
        getattr(args, "labels", None) or {}, secret_values(os.environ, config.mask_env)
    )


def _document(
    args: argparse.Namespace,
    cap: int,
    made: Decision,
    payload: dict[str, Any] | None,
    echo: dict[str, str],
) -> dict[str, Any]:
    payload = payload or {}
    base = payload.get("base")
    scope = payload.get("scope")
    result = payload.get("result")
    return {
        "schema_version": SCHEMA_VERSION,
        "decision": made.decision,
        "verified": made.verified,
        "code": made.code,
        "reason": made.reason,
        "result": result,
        "run_id": payload.get("run_id"),
        "tier": args.tier,
        "commit": payload.get("commit"),
        "base": None if base is None else base["commit"],
        "merge_base": None if base is None else base["merge_base"],
        "declaration_digest": (payload.get("declaration") or {}).get("digest"),
        "coverage": None if scope is None else scope["coverage"],
        "dirty": payload.get("dirty"),
        "changed_during_run": payload.get("changed_during_run"),
        "attempt": made.attempt,
        "cap": cap,
        "exhausted": made.exhausted,
        "counted": made.counted,
        "summary": payload.get("summary") if result == "fail" else None,
        "labels": echo,
    }


def _error_row(error: BaseException) -> str:
    if isinstance(error, DeadlineExpired):
        return "deadline"
    if isinstance(error, VerifyctlError):
        return error.reason.value if error.reason is not None else error.code.value
    if isinstance(error, KeyboardInterrupt):
        return ErrorCode.INTERRUPTED.value
    return "internal"


def _outcome(
    document: dict[str, Any],
    warnings: list[str],
    release: Any = None,
    post: Callable[[], run.PostRun] | None = None,
) -> run.Outcome:
    kwargs: dict[str, Any] = {} if release is None else {"release": release}
    return run.Outcome(document, "", ExitCode.OK, tuple(warnings), post=post, **kwargs)


def execute(args: argparse.Namespace) -> run.Outcome:
    """The ``decide`` command (``args`` as ``cli`` checked them)."""
    try:
        config = load_config(args.config)
    except VerifyctlError:
        config = None  # ``run`` reports it; the cap is then the default
    cap = _cap(args, config)
    try:
        echo = _labels(args, config)
    except ValueError as error:
        raise VerifyctlError(ErrorCode.USAGE, str(error)) from None
    warnings: list[str] = []

    if args.output is not None:
        try:
            records.clear_output(args.output)
        except VerifyctlError as error:
            args.output = None  # nothing to write to
            return _failed(args, cap, error, warnings, echo)

    ident = _identify(args, config)
    counters = Counters(state_root(), ident, args.tier, SystemClock()) if ident else None
    reset_failed = False
    if args.reset and counters is not None:
        try:
            counters.clear(_wait_s(args))
        except Unusable as error:
            warnings.append(f"--reset: {error}")
            reset_failed = True

    try:
        outcome = run.execute(args)
    except (Exception, KeyboardInterrupt) as error:  # a run that fails still has a document
        return _failed(args, cap, error, warnings, echo)

    # The counter is changed once, after the steps and before the tree lock is released.
    try:
        made = _count(args, outcome.payload, cap, counters, reset_failed, warnings)
        document = _document(args, cap, made, outcome.payload, echo)
    except BaseException:
        outcome.release()
        raise
    # The hook that follows the run is called by the command line, after ``--output``: the
    # document of ``decide`` has no field for it, and only its warnings matter.
    return _outcome(document, [*warnings, *outcome.warnings], outcome.release, outcome.post)


def _failed(
    args: argparse.Namespace,
    cap: int,
    error: BaseException,
    warnings: list[str],
    echo: dict[str, str],
) -> run.Outcome:
    facts = Facts(None, _error_row(error), False)
    made = decision_for(facts, cap, args.partial, None, wrote=False)
    if isinstance(error, VerifyctlError):
        warnings = [*warnings, f"{error.code.value}: {error.message}"]
    elif isinstance(error, Exception):
        # Its text can hold a secret: the type only, and with --verbose the frames.
        warnings = [*warnings, f"unexpected {type(error).__name__}"]
        if args.verbose:
            _show_traceback(error)
    return _outcome(_document(args, cap, made, None, echo), warnings)


def _show_traceback(error: BaseException) -> None:
    from verifyctl import cli  # here: ``cli`` imports this module

    for line in cli._traceback_without_messages(error).splitlines():  # noqa: SLF001
        cli._write(sys.stderr, printable(line) + "\n")  # noqa: SLF001


def _count(
    args: argparse.Namespace,
    payload: dict[str, Any],
    cap: int,
    counters: Counters | None,
    reset_failed: bool,
    warnings: list[str],
) -> Decision:
    facts = Facts(payload["result"], payload["reason"], _started(payload))
    row = row_of(facts)
    digest = (payload.get("declaration") or {}).get("digest")
    if facts.result == "pass":
        if counters is not None and not args.no_count:
            try:
                counters.clear(_wait_s(args))
            except Unusable as error:
                warnings.append(str(error))  # a pass is a pass; the counter is stale at worst
        return decision_for(facts, cap, args.partial, None, wrote=False)
    if not counts(row, facts, args.partial):
        return decision_for(facts, cap, args.partial, None, wrote=False)
    if counters is None or digest is None or reset_failed:
        return unavailable()
    try:
        if args.no_count:
            verdict = counter.judge(counters.peek(), digest, cap)
        else:
            verdict = counters.count(digest, cap, _wait_s(args))
    except Unusable as error:
        warnings.append(str(error))
        return unavailable()
    return decision_for(facts, cap, args.partial, verdict, wrote=not args.no_count)
