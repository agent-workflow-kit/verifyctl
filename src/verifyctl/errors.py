"""The errors of interface.md, Errors. Any module raises ``VerifyctlError``; the CLI reports it."""

from __future__ import annotations

from enum import StrEnum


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


class VerifyctlError(Exception):
    """A command that has no result. ``reason`` is given exactly when ``code`` is ``refused``."""

    # TODO(#4): the exit code of each code and the JSON error envelope.

    def __init__(self, code: ErrorCode, message: str, reason: RefusalReason | None = None) -> None:
        if (code is ErrorCode.REFUSED) != (reason is not None):
            raise ValueError(f"a reason goes with 'refused' and only with it, not {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason
