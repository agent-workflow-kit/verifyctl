"""The per-tree lock (interface.md, Locking; design.md D21).

One exclusive ``flock`` on ``locks/<tree key>.lock`` in the state directory. The kernel drops it
when the holder dies, so there is never a lock to clean up. While a step runs the file also holds
one JSON entry naming the step's session, so that the next run can refuse (``stale_step``) while
that step is verifiably still there. Nothing here ever signals a process.

A run that runs packages in parallel (#76, D51) has several steps at once and uses the other
form, which survives a kill at any point: one self-contained JSON line per entry, appended with
one write; an ended step is a further line that names its session, never an edit in place; when
nothing runs the file is truncated; a file that has grown is compacted by first appending a copy
of the live entries and only then overwriting the head and truncating, so that a live entry is
whole at every moment. A reader takes every whole line that parses strictly and ignores the rest,
so a torn last line (or a fragment that a kill left) is never read as something it is not.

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
_MAX_FILE = 1 << 20  # what a reader looks at of the lock file
_COMPACT_AT = 16 * 1024  # a file this long is rewritten (parallel form)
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
        except (UnicodeDecodeError, ValueError, RecursionError):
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


def _end_line(run_id: str, session_id: int) -> bytes:
    """The line that says the step of ``session_id`` has ended (parallel form)."""
    doc = {"run_id": run_id, "session_id": session_id, "ended": True}
    return json.dumps(doc, separators=(",", ":")).encode("ascii") + b"\n"


def _parse_end(data: bytes) -> int | None:
    """The session of an end line; ``None`` for anything that is not exactly one."""
    try:
        doc = json.loads(data.decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or set(doc) != {"run_id", "session_id", "ended"}:
        return None
    run_id, session, ended = doc["run_id"], doc["session_id"], doc["ended"]
    ok = (
        isinstance(run_id, str)
        and re.fullmatch(RUN_ID_PATTERN, run_id) is not None
        and type(session) is int
        and 1 < session <= MAX_SESSION_ID
        and ended is True
    )
    return session if ok else None


def parse_entries(data: bytes) -> list[Entry]:
    """The entries a lock file holds: the legacy single entry (no newline), or every whole line of
    the parallel form that parses strictly, an end line removing the entries of its session that
    come before it. Whatever else is there (a torn last line, a fragment) is ignored."""
    found: list[Entry] = []
    for line in data.split(b"\n"):
        if not line or len(line) > _MAX_ENTRY:
            continue  # one entry is short: a longer line is never one (and is not parsed)
        entry = Entry.parse(line)
        if entry is not None:
            found.append(entry)
            continue
        ended = _parse_end(line)
        if ended is not None:
            found = [e for e in found if e.session_id != ended]
    # An interrupted compaction leaves a live entry twice: each session once, the last copy.
    once: dict[int, Entry] = {}
    for e in found:
        once.pop(e.session_id, None)  # re-inserted below: it takes the place of the last copy
        once[e.session_id] = e
    return list(once.values())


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


def _read_entries(fd: int) -> list[Entry]:
    """The live entries of the lock file, in the order they were written."""
    data = os.pread(fd, _MAX_FILE + 1, 0)
    if not data or len(data) > _MAX_FILE:
        return []  # nothing, or not a file of ours: discarded, as an unreadable entry always was
    if b"\n" not in data.rstrip(b"\n") and len(data) > _MAX_ENTRY:
        return []  # one entry is short
    return parse_entries(data)


def _interrupted() -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERRUPTED, "interrupted")


def _holder(entries: list[Entry]) -> dict[str, Any]:
    """The ``details`` of a refusal (interface.md, Errors). Only a holder that is there gets
    one, so ``alive`` is always true: it is for callers that read every refusal alike. Run and
    session are null while the holder has no step running (the lock file then holds no entry), and
    also for an entry whose step is not verifiably there: it can be left by a dead earlier run
    in the window between the holder's flock and its truncate."""
    return _holder_of([e for e in entries if e.verifiably_alive()])


def _holder_of(entries: list[Entry]) -> dict[str, Any]:
    """``_holder`` for entries already judged: none of its own liveness check, so a refusal that
    rested on the entry being verifiably there names it even if its processes exit meanwhile.
    ``session_id`` is the lowest session; ``session_ids`` (sorted) is there only when more than
    one step is (the parallel form, #76)."""
    ordered = sorted(entries, key=lambda e: e.session_id)
    first = ordered[0] if ordered else None
    holder: dict[str, Any] = {
        "run_id": None if first is None else first.run_id,
        "session_id": None if first is None else first.session_id,
        "alive": True,
    }
    if len(ordered) > 1:
        holder["session_ids"] = [e.session_id for e in ordered]
    return {"holder": holder}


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
                details=_holder(_read_entries(fd)),
            )
        time.sleep(min(_POLL, left))


class Lease:
    """The held lock of one tree. Closing it (or dying) releases it."""

    def __init__(self, fd: int, key: str) -> None:
        self._fd: int | None = fd
        self.key = key
        # The parallel form (``several``), and the lines of the steps that are running.
        self._several = False
        self._live: dict[int, tuple[str, bytes]] = {}  # session: run id, line

    def several(self) -> None:
        """Use the append-only form for the rest of the run: several steps can run at once.
        Called before the first step (or hook), while the file is empty."""
        self._several = True

    def __enter__(self) -> Lease:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)  # drops the flock with the last descriptor of the open file

    def _append(self, data: bytes) -> None:
        """One write at the end. A failure takes back what may have been written, so that the
        next line does not join a torn one."""
        assert self._fd is not None
        size = os.fstat(self._fd).st_size
        try:
            if os.pwrite(self._fd, data, size) != len(data):
                raise OSError(errno.EIO, "short write")
        except OSError:
            with contextlib.suppress(OSError):
                os.ftruncate(self._fd, size)
            raise

    def _compact(self) -> None:
        """Make a long file short. A copy of the live entries goes to the end first and the
        head is overwritten after, so that every live entry is whole at every moment: in the head
        until it is overwritten (a partial overwrite only damages lines that have copies below),
        then in the copy. What is left between is ignored: whole lines of ended steps, or a
        fragment of a line."""
        assert self._fd is not None
        live = b"".join(line for _, line in self._live.values())
        self._append(live)
        if os.pwrite(self._fd, live, 0) != len(live):
            raise OSError(errno.EIO, "short write")
        os.ftruncate(self._fd, len(live))

    def record_step(self, run_id: str, process: StepProcess) -> None:
        assert self._fd is not None
        entry = Entry(run_id, process.session_id, process.start_time, process.boot_id)
        if self._several:
            line = entry.to_json() + b"\n"
            try:
                self._append(line)
                self._live[process.session_id] = (run_id, line)
                if os.fstat(self._fd).st_size > _COMPACT_AT:
                    self._compact()
            except OSError as error:
                raise _unusable(
                    "cannot record the step in the lock file", error.strerror or ""
                ) from None
            return
        data = entry.to_json()
        try:
            if os.pwrite(self._fd, data, 0) != len(data):
                raise OSError(errno.EIO, "short write")
            os.ftruncate(self._fd, len(data))
        except OSError as error:
            raise _unusable(
                "cannot record the step in the lock file", error.strerror or ""
            ) from None

    def clear_step(self, session_id: int) -> None:
        """Empty the entry if it is the one of ``session_id``; any other stays. In the parallel
        form: add the line that says the step ended, or empty the file when no step is left."""
        assert self._fd is not None
        with contextlib.suppress(OSError):  # best effort: the next run verifies what it finds
            if self._several:
                gone = self._live.pop(session_id, None)
                if gone is None:
                    return
                if not self._live:
                    os.ftruncate(self._fd, 0)
                else:
                    self._append(_end_line(gone[0], session_id))
                return
            entries = _read_entries(self._fd)
            if len(entries) == 1 and entries[0].session_id == session_id:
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
        alive = [e for e in _read_entries(fd) if e.verifiably_alive()]
        if alive:
            first = min(alive, key=lambda e: e.session_id)
            more = f" and {len(alive) - 1} more" if len(alive) > 1 else ""
            raise VerifyctlError(
                ErrorCode.REFUSED,
                f"a step of run {first.run_id} (session {first.session_id}{more}) is still "
                "running in this tree",
                RefusalReason.STALE_STEP,
                details=_holder_of(alive),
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
        return any(e.verifiably_alive() for e in _read_entries(fd))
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
