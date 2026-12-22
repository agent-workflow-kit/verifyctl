"""The per-tree lock (interface.md, Locking; design.md D21).

One exclusive ``flock`` on ``locks/<tree key>.lock`` in the state directory. The kernel drops it
when the holder dies, so there is never a lock to clean up. While a step runs the file also holds
one JSON entry naming the step's session, so that the next run can refuse (``stale_step``) while
that step is verifiably still there. Nothing here ever signals a process.

The key is taken from the device and inode of the tree root, so that two paths to one directory
(a bind mount, a symlink) share a lock while two worktrees of one repo do not. If the root cannot
be read the key is taken from its path.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from verifyctl.errors import ErrorCode, RefusalReason, VerifyctlError
from verifyctl.gateway import boot_id, step_alive
from verifyctl.recordschema import RUN_ID_PATTERN
from verifyctl.runner import StepProcess
from verifyctl.statedir import open_existing_dir, open_state_dir

LOCKS = "locks"
_POLL = 0.05  # how often a waiting run looks at the lock and at signals
_MAX_ENTRY = 4096
_FILE_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK  # NONBLOCK: a FIFO must not hang us


def tree_key(tree_root: str) -> str:
    try:
        info = os.stat(tree_root)
        text = f"{info.st_dev}:{info.st_ino}"
    except OSError:
        text = tree_root
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


MAX_SESSION_ID = 2**22  # the largest process id Linux allows (pid_max); schema: holder.session_id


@dataclass(frozen=True)
class Entry:
    """The step a run recorded in the lock file."""

    run_id: str
    session_id: int
    start_time: int | None
    boot_id: str | None

    def to_json(self) -> bytes:
        return json.dumps(
            {
                "run_id": self.run_id,
                "session_id": self.session_id,
                "start_time": self.start_time,
                "boot_id": self.boot_id,
            },
            separators=(",", ":"),
        ).encode("ascii")

    @staticmethod
    def parse(data: bytes) -> Entry | None:
        """``None`` for anything that is not exactly an entry: it is then discarded."""
        try:
            doc = json.loads(data.decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(doc, dict) or set(doc) != {
            "run_id",
            "session_id",
            "start_time",
            "boot_id",
        }:
            return None
        run_id, session, started, boot = (
            doc[k] for k in ("run_id", "session_id", "start_time", "boot_id")
        )
        ok = (
            isinstance(run_id, str)
            and re.fullmatch(RUN_ID_PATTERN, run_id) is not None
            and type(session) is int
            and 1 < session <= MAX_SESSION_ID
            and (started is None or (type(started) is int and started >= 0))
            and (boot is None or (isinstance(boot, str) and len(boot) <= 64))
        )
        return Entry(run_id, session, started, boot) if ok else None

    def verifiably_alive(self) -> bool:
        """The same boot, and the step's processes verifiably still there."""
        current = boot_id()
        if self.boot_id is None or current is None or self.boot_id != current:
            return False
        return step_alive(self.session_id, self.start_time)


def _unusable(message: str, why: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERNAL, f"{message}: {why}")


def _check_file(fd: int, path: str) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise _unusable(f"cannot use the lock file {path}", "it is not a regular file")
    if info.st_uid != os.geteuid():
        raise _unusable(f"cannot use the lock file {path}", "it is owned by another user")
    if info.st_nlink != 1:
        raise _unusable(f"cannot use the lock file {path}", "it has other links")
    if stat.S_IMODE(info.st_mode) != 0o600:
        os.fchmod(fd, 0o600)


def _open_lock(state: str, key: str) -> int:
    path = f"{state}/{LOCKS}/{key}.lock"
    try:
        dir_fd = open_state_dir(state, LOCKS)
        try:
            fd = os.open(f"{key}.lock", os.O_RDWR | os.O_CREAT | _FILE_FLAGS, 0o600, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as error:
        raise _unusable(f"cannot open the lock file {path}", error.strerror or "error") from None
    try:
        _check_file(fd, path)
    except OSError as error:
        os.close(fd)
        raise _unusable(f"cannot use the lock file {path}", error.strerror or "error") from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_entry(fd: int) -> Entry | None:
    data = os.pread(fd, _MAX_ENTRY + 1, 0)
    if not data or len(data) > _MAX_ENTRY:
        return None
    return Entry.parse(data)


def _interrupted() -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERRUPTED, "interrupted")


def _holder(entry: Entry | None) -> dict[str, Any]:
    """The ``details`` of a refusal (interface.md, Errors). Only a holder that is there gets
    one, so ``alive`` is always true: it is for callers that read every refusal alike. Run and
    session are null while the holder has no step running (the lock file then holds no entry), and
    also for an entry whose step is not verifiably there: it can be left by a dead earlier run
    in the window between the holder's flock and its truncate."""
    if entry is not None and not entry.verifiably_alive():
        entry = None
    return _holder_of(entry)


def _holder_of(entry: Entry | None) -> dict[str, Any]:
    """``_holder`` for an entry already judged: none of its own liveness check, so a refusal that
    rested on the entry being verifiably there names it even if its processes exit meanwhile."""
    return {
        "holder": {
            "run_id": None if entry is None else entry.run_id,
            "session_id": None if entry is None else entry.session_id,
            "alive": True,
        }
    }


def _take(fd: int, wait_s: float, interrupted: Callable[[], bool]) -> None:
    """``flock`` in a polling loop: a signal is looked at every ``_POLL`` seconds and the wait is
    bounded. ``wait_s`` of zero tries once."""
    deadline = time.monotonic() + wait_s
    while True:
        if interrupted():
            raise _interrupted()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EINTR):
                raise _unusable("cannot lock the tree", error.strerror or "error") from None
        left = deadline - time.monotonic()
        if left <= 0:
            raise VerifyctlError(
                ErrorCode.REFUSED,
                "another run holds the lock of this tree",
                RefusalReason.BUSY,
                details=_holder(_read_entry(fd)),
            )
        time.sleep(min(_POLL, left))


class Lease:
    """The held lock of one tree. Closing it (or dying) releases it."""

    def __init__(self, fd: int, key: str) -> None:
        self._fd: int | None = fd
        self.key = key

    def __enter__(self) -> Lease:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)  # drops the flock with the last descriptor of the open file

    def record_step(self, run_id: str, process: StepProcess) -> None:
        assert self._fd is not None
        data = Entry(run_id, process.session_id, process.start_time, process.boot_id).to_json()
        try:
            if os.pwrite(self._fd, data, 0) != len(data):
                raise OSError(errno.EIO, "short write")
            os.ftruncate(self._fd, len(data))
        except OSError as error:
            raise _unusable(
                "cannot record the step in the lock file", error.strerror or ""
            ) from None

    def clear_step(self, session_id: int) -> None:
        """Empty the entry if it is the one of ``session_id``; any other stays."""
        assert self._fd is not None
        with contextlib.suppress(OSError):  # best effort: the next run verifies what it finds
            entry = _read_entry(self._fd)
            if entry is not None and entry.session_id == session_id:
                os.ftruncate(self._fd, 0)


def acquire(state: str, tree_root: str, wait_s: float, interrupted: Callable[[], bool]) -> Lease:
    """Take the lock of ``tree_root``, waiting up to ``wait_s``.

    ``VerifyctlError``: ``refused`` (``busy`` after the wait, ``stale_step`` if the step of an
    earlier run is verifiably still there), ``interrupted`` (``interrupted()`` became true while
    waiting), ``internal`` (the lock file cannot be used safely).
    """
    key = tree_key(tree_root)
    fd = _open_lock(state, key)
    try:
        _take(fd, wait_s, interrupted)
        entry = _read_entry(fd)
        if entry is not None and entry.verifiably_alive():
            raise VerifyctlError(
                ErrorCode.REFUSED,
                f"a step of run {entry.run_id} (session {entry.session_id}) is still running "
                "in this tree",
                RefusalReason.STALE_STEP,
                details=_holder_of(entry),
            )
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return Lease(fd, key)


class LeaseObserver:
    """A ``StepObserver`` that keeps the lock file's entry in step with the running step."""

    def __init__(self, lease: Lease, run_id: str) -> None:
        self._lease = lease
        self._run_id = run_id
        self._session: int | None = None

    def started(self, process: StepProcess) -> None:
        self._session = process.session_id
        self._lease.record_step(self._run_id, process)

    def stopped(self) -> None:
        if self._session is not None:
            self._lease.clear_step(self._session)


def in_use(state: str, tree_root: str, *, own: Lease | None = None) -> bool:
    """Whether a run may be going in ``tree_root``: its lock is held, or the step recorded in the
    lock file is verifiably still there. Creates and changes nothing. What cannot be read safely
    counts as in use. A tree whose lock is ``own`` (this process holds it) is not: whatever an
    earlier run left there was discarded or refused when the lock was taken."""
    key = tree_key(tree_root)
    if own is not None and own.key == key:
        return False
    try:
        state_fd = open_existing_dir(state, state, None, tighten=False)
        if state_fd is None:
            return False
        try:
            locks_fd = open_existing_dir(f"{state}/{LOCKS}", LOCKS, state_fd, tighten=False)
        finally:
            os.close(state_fd)
        if locks_fd is None:
            return False
        try:
            fd = os.open(f"{key}.lock", os.O_RDONLY | _FILE_FLAGS, dir_fd=locks_fd)
        finally:
            os.close(locks_fd)
    except FileNotFoundError:
        return False
    except (OSError, VerifyctlError):
        return True
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return True
        try:
            # Shared: probes do not block each other, and the holder's exclusive lock refuses it.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        entry = _read_entry(fd)
        return entry is not None and entry.verifiably_alive()
    except OSError:
        return True
    finally:
        os.close(fd)


def running_check(state: str, own: Lease | None = None) -> Callable[[Mapping[str, Any]], bool]:
    """The ``Running`` question of ``records.prune``: may the run of this ``incomplete`` record
    still be going?"""

    def running(record: Mapping[str, Any]) -> bool:
        tree = record.get("tree")
        if not isinstance(tree, str) or not tree.startswith("/"):
            return True  # not understood: kept
        return in_use(state, tree, own=own)

    return running
