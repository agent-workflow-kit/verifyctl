"""The retry counter of ``decide`` (interface.md, decide, The counter; design.md D38).

One small JSON file per working tree and tier, ``counters/<key>.json`` in the state directory.
Every counter is changed under one exclusive ``flock`` on the ``counters/`` directory, which is
held only for a read-modify-write (or a deletion) and never while a step runs. A file is replaced
atomically. A file that cannot be trusted (a symlink, a foreign owner, another link, a damaged or
out-of-range content) makes the counter *unusable*: ``decide`` then never blocks, since it could
not cap the retries. Nothing in a counter comes from the repository except the declaration digest,
which is checked against its form.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from verifyctl.errors import VerifyctlError
from verifyctl.gateway import Clock
from verifyctl.records import _replace, timestamp
from verifyctl.statedir import open_existing_dir, open_state_dir

COUNTERS = "counters"
MAX_BYTES = 4096
MAX_COUNT = 1_000_000
LOCK_WAIT_S = 5.0
CEILING_FACTOR = 3  # `total` may not pass this many times the cap
_POLL = 0.02
_FILE_NAME = re.compile(r"[0-9a-f]{32}\.json")
# What ``records._replace`` leaves if it is killed between create and replace.
_TEMPORARY_NAME = re.compile(r"\.verifyctl-[0-9a-f]{16}\.tmp")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_KEYS = {"v", "tier", "tree_dev", "tree_ino", "digest", "count", "total", "updated"}
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK  # a FIFO must not hang


class Unusable(Exception):
    """The counter cannot be read or changed. The text is for stderr, with no repository text."""


def key(tree_real_path: str, tier: str) -> str:
    """The first 32 hex digits of the SHA-256 of the real path of the tree, a NUL and the tier."""
    data = tree_real_path.encode("utf-8", "surrogateescape") + b"\0" + tier.encode("ascii")
    return hashlib.sha256(data).hexdigest()[:32]


@dataclass(frozen=True)
class TreeId:
    """Which tree a counter is of: its real path and the device and inode of its root, so that a
    worktree recreated at the same path starts fresh."""

    path: str
    dev: int
    ino: int

    @staticmethod
    def of(root: str) -> TreeId:
        real = os.path.realpath(root)
        info = os.stat(real)
        return TreeId(real, info.st_dev, info.st_ino)


@dataclass(frozen=True)
class Stored:
    digest: str
    count: int
    total: int


@dataclass(frozen=True)
class Verdict:
    """What the counter says about a counted non-pass: ``attempt`` is ``count`` plus one; it
    blocks when no limit was reached, else it is ``exhausted``."""

    attempt: int
    exhausted: bool
    limit: str | None = None  # when exhausted: ``"count"`` (the per-digest cap) or ``"total"``


def judge(stored: Stored | None, digest: str, cap: int) -> Verdict:
    """The attempt of a counted non-pass under ``digest`` given the stored counter. A changed
    digest restarts ``count`` and keeps ``total``."""
    count = total = 0
    if stored is not None:
        count, total = (stored.count if stored.digest == digest else 0), stored.total
    if count >= cap:
        return Verdict(count + 1, True, "count")
    if total >= CEILING_FACTOR * cap:
        return Verdict(count + 1, True, "total")
    return Verdict(count + 1, False)


def _unusable(why: str) -> Unusable:
    return Unusable(f"the retry counter cannot be used: {why}")


@dataclass(frozen=True)
class _Doc:
    dev: int
    ino: int
    stored: Stored
    updated: str


def _parse(data: bytes, tier: str | None) -> _Doc:
    """A counter file's content, or ``Unusable`` for anything else. ``tier`` is the one the file
    must be of (``None``: any, for ``prune``, which knows a file only by its name)."""
    try:
        doc = json.loads(data.decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _unusable("the file is not valid JSON") from None
    if not isinstance(doc, dict) or set(doc) != _KEYS:
        raise _unusable("the file does not have the shape of a counter")

    def whole(name: str, high: int) -> int:
        value = doc[name]
        if type(value) is not int or not 0 <= value <= high:
            raise _unusable(f"{name} is out of range")
        return value

    count, total = whole("count", MAX_COUNT), whole("total", MAX_COUNT)
    dev, ino = whole("tree_dev", 2**64), whole("tree_ino", 2**64)
    digest, updated = doc["digest"], doc["updated"]
    ok = (
        doc["v"] == 1
        and type(doc["v"]) is int
        and doc["tier"] in (("lite", "full") if tier is None else (tier,))
        and count <= total
        and isinstance(digest, str)
        and _DIGEST.fullmatch(digest) is not None
        and isinstance(updated, str)
        and _TIME.fullmatch(updated) is not None
    )
    if not ok:
        raise _unusable("the file has a value that is not valid")
    return _Doc(dev, ino, Stored(digest, count, total), updated)


def _open_file(dir_fd: int, name: str) -> int | None:
    """The file, opened as the lock file is: no symlink followed, a regular file of this user
    with one link. ``None`` if there is none."""
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _unusable(f"cannot open the file: {error.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _unusable("the file is not a regular file")
        if info.st_uid != os.geteuid():
            raise _unusable("the file is owned by another user")
        if info.st_nlink != 1:
            raise _unusable("the file has other links")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(dir_fd: int, tree: TreeId, tier: str) -> Stored | None:
    """The stored counter of this tree and tier; ``None`` if there is none or if it is of another
    tree (another device or inode: a fresh start)."""
    fd = _open_file(dir_fd, f"{key(tree.path, tier)}.json")
    if fd is None:
        return None
    try:
        data = os.read(fd, MAX_BYTES + 1)
    except OSError as error:
        raise _unusable(f"cannot read the file: {error.strerror}") from None
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise _unusable("the file is too large")
    found = _parse(data, tier)
    return found.stored if (found.dev, found.ino) == (tree.dev, tree.ino) else None


class Counters:
    """The ``counters/`` directory of a state directory, for one tree and tier.

    ``create`` makes the directory when it is missing (only a write needs it)."""

    def __init__(self, state: str, tree: TreeId, tier: str, clock: Clock) -> None:
        self._state, self._tree, self._tier, self._clock = state, tree, tier, clock

    @contextlib.contextmanager
    def _directory(self, *, create: bool, locked: bool, wait_s: float) -> Iterator[int | None]:
        try:
            if create:
                fd: int | None = open_state_dir(self._state, COUNTERS)
            else:
                root = open_existing_dir(self._state, self._state, None, tighten=False)
                if root is None:
                    fd = None
                else:
                    try:
                        fd = open_existing_dir(
                            f"{self._state}/{COUNTERS}", COUNTERS, root, tighten=False
                        )
                    finally:
                        os.close(root)
        except (VerifyctlError, OSError) as error:
            detail = error.message if isinstance(error, VerifyctlError) else error.strerror
            raise _unusable(f"the directory cannot be used ({detail})") from None
        try:
            if fd is not None and locked:
                self._flock(fd, wait_s)
            yield fd
        finally:
            if fd is not None:
                os.close(fd)  # drops the flock

    def _flock(self, fd: int, wait_s: float) -> None:
        end = self._clock.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as error:
                if error.errno not in (11, 4):  # EAGAIN (EWOULDBLOCK), EINTR
                    raise _unusable(f"the directory cannot be locked ({error.strerror})") from None
            left = end - self._clock.monotonic()
            if left <= 0:
                raise _unusable("the lock of the counters was not obtained in time")
            time.sleep(min(_POLL, left))

    def peek(self) -> Stored | None:
        """What is stored, changing nothing and creating nothing. No lock: a file is replaced
        whole, so a read sees an old or a new one."""
        with self._directory(create=False, locked=False, wait_s=0) as fd:
            return None if fd is None else _read(fd, self._tree, self._tier)

    def count(self, digest: str, cap: int, wait_s: float = LOCK_WAIT_S) -> Verdict:
        """One counted non-pass: the read-modify-write, under the lock. Blocking attempts are
        written; an exhausted one rewrites nothing, not even the time."""
        with self._directory(create=True, locked=True, wait_s=wait_s) as fd:
            assert fd is not None
            stored = _read(fd, self._tree, self._tier)
            verdict = judge(stored, digest, cap)
            if verdict.exhausted:
                return verdict
            count = (stored.count if stored and stored.digest == digest else 0) + 1
            total = (stored.total if stored else 0) + 1
            self._write(fd, digest, count, total)
            return verdict

    def clear(self, wait_s: float = LOCK_WAIT_S) -> None:
        """Delete the counter (a pass, ``--reset``). Nothing to delete is not an error, and the
        directory is not created. A file that cannot be deleted is ``Unusable``."""
        with self._directory(create=False, locked=True, wait_s=wait_s) as fd:
            if fd is None:
                return
            try:
                os.unlink(f"{key(self._tree.path, self._tier)}.json", dir_fd=fd)
            except FileNotFoundError:
                return
            except OSError as error:
                raise _unusable(f"the file cannot be deleted ({error.strerror})") from None

    def _write(self, dir_fd: int, digest: str, count: int, total: int) -> None:
        document = {
            "v": 1,
            "tier": self._tier,
            "tree_dev": self._tree.dev,
            "tree_ino": self._tree.ino,
            "digest": digest,
            "count": count,
            "total": total,
            "updated": timestamp(self._clock.now()),
        }
        data = json.dumps(document, separators=(",", ":")).encode("ascii")
        try:
            _replace(dir_fd, f"{key(self._tree.path, self._tier)}.json", data)
        except OSError as error:
            raise _unusable(f"the file cannot be written ({error.strerror})") from None


# --- prune ---


def prune(state: str, older_than: timedelta, now: datetime, *, dry_run: bool = False) -> int | None:
    """Remove the counters whose ``updated`` is older than ``older_than`` (a file that is not a
    valid counter, by its modification time), under the lock of ``counters/``, taken without
    blocking. The number removed (or that would be); ``None`` if there is no ``counters/``
    directory or it is locked or not usable. Names that are not counter keys are left alone, but
    a stale ``.verifyctl-<hex>.tmp`` (by its modification time) is removed too; it is not a
    counter and is not counted."""
    try:
        root = open_existing_dir(state, state, None, tighten=False)
        if root is None:
            return None
        try:
            fd = open_existing_dir(f"{state}/{COUNTERS}", COUNTERS, root, tighten=False)
        finally:
            os.close(root)
    except VerifyctlError:
        return None
    if fd is None:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None  # locked: no counter is removed
        removed = 0
        for name in sorted(os.listdir(fd)):
            if _FILE_NAME.fullmatch(name) and _expired(fd, name, older_than, now):
                if not dry_run:
                    try:
                        os.unlink(name, dir_fd=fd)
                    except OSError:
                        continue
                removed += 1
            elif not dry_run and _TEMPORARY_NAME.fullmatch(name):
                if _stale_temporary(fd, name, older_than, now):
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=fd)
        return removed
    finally:
        os.close(fd)


def _stale_temporary(dir_fd: int, name: str, older_than: timedelta, now: datetime) -> bool:
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        return False
    return now - datetime.fromtimestamp(info.st_mtime, tz=now.tzinfo) > older_than


def _expired(dir_fd: int, name: str, older_than: timedelta, now: datetime) -> bool:
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        return False  # not ours to judge
    updated: datetime | None = None
    with contextlib.suppress(Unusable, OSError):
        fd = _open_file(dir_fd, name)
        if fd is not None:
            try:
                data = os.read(fd, MAX_BYTES + 1)
            finally:
                os.close(fd)
            if len(data) <= MAX_BYTES:
                updated = datetime.strptime(
                    _parse(data, None).updated, "%Y-%m-%dT%H:%M:%SZ"
                ).replace(tzinfo=now.tzinfo)
    if updated is None:  # invalid: by its modification time
        updated = datetime.fromtimestamp(info.st_mtime, tz=now.tzinfo)
    return now - updated > older_than
