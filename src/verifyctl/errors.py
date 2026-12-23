"""The errors of interface.md, Errors. Any module raises ``VerifyctlError``; the CLI reports it."""

from __future__ import annotations

from collections.abc import Mapping
from enum import IntEnum, StrEnum
from typing import Any

from verifyctl.output import SCHEMA_VERSION, well_formed


class ExitCode(IntEnum):
    """interface.md, Exit codes."""

    OK = 0
    INTERNAL = 1
    USAGE = 2
    NOT_FOUND = 10  # also run: nothing declared
    FAIL = 12
    REFUSED = 20
    NO_CHANGES = 22
    TIER_MISSING = 23


class ErrorCode(StrEnum):
    USAGE = "usage"
    INVALID_CONFIG = "invalid_config"
    INVALID_DECLARATION = "invalid_declaration"
    BAD_BASE = "bad_base"
    NOT_A_WORK_TREE = "not_a_work_tree"
    NOT_FOUND = "not_found"
    INTERRUPTED = "interrupted"
    REFUSED = "refused"
    GIT_UNAVAILABLE = "git_unavailable"
    INTERNAL = "internal"


class RefusalReason(StrEnum):
    BUSY = "busy"
    STALE_STEP = "stale_step"
    UNTRUSTED_TREE = "untrusted_tree"


_EXIT_CODES = {
    ErrorCode.USAGE: ExitCode.USAGE,
    ErrorCode.INVALID_CONFIG: ExitCode.USAGE,
    ErrorCode.INVALID_DECLARATION: ExitCode.USAGE,
    ErrorCode.BAD_BASE: ExitCode.USAGE,
    ErrorCode.NOT_A_WORK_TREE: ExitCode.USAGE,
    ErrorCode.NOT_FOUND: ExitCode.NOT_FOUND,
    ErrorCode.INTERRUPTED: ExitCode.FAIL,
    ErrorCode.REFUSED: ExitCode.REFUSED,
    ErrorCode.GIT_UNAVAILABLE: ExitCode.INTERNAL,
    ErrorCode.INTERNAL: ExitCode.INTERNAL,
}


class VerifyctlError(Exception):
    """A command that has no result. ``reason`` is given exactly when ``code`` is ``refused``.

    ``details`` is the machine-readable part of ``busy`` and ``stale_step`` (interface.md, Errors):
    only values the tool made (ids and numbers), never text a repository chose."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        reason: RefusalReason | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if (code is ErrorCode.REFUSED) != (reason is not None):
            raise ValueError(f"a reason goes with 'refused' and only with it, not {code!r}")
        if details is not None and reason not in (RefusalReason.BUSY, RefusalReason.STALE_STEP):
            raise ValueError("details go only with the refusals busy and stale_step")
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
        self.details = details

    @property
    def exit_code(self) -> ExitCode:
        return _EXIT_CODES[self.code]

    def envelope(self) -> dict[str, Any]:
        """The document of schemas/cli/error.json."""
        error: dict[str, Any] = {"code": self.code.value}
        if self.reason is not None:
            error["reason"] = self.reason.value
        error["message"] = well_formed(self.message)
        if self.details is not None:
            error["details"] = dict(self.details)
        return {"schema_version": SCHEMA_VERSION, "error": error}


class DeadlineExpired(VerifyctlError):
    """``--deadline`` ran out before any step started: the ``interrupted`` error, naming the
    deadline (interface.md, Deadline). It adds no code or reason; ``decide`` tells it apart."""

    def __init__(self) -> None:
        super().__init__(ErrorCode.INTERRUPTED, "interrupted: the --deadline expired")
