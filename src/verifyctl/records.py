"""Run records (interface.md, Records and logs, prune): one directory per run holding
``record.json`` and the step logs, the public ``log.jsonl``, pruning, and the ``--output``
file of ``run``.

Everything below the state directory is reached through descriptors opened without following
a symlink, so nothing outside it is read, written or deleted. A record is replaced by rename
and so is never half written.

``prune`` deletes only what it understands: a directory named as a run, holding plain
entries, whose record is a valid finished one of that directory, or that has no record and is
at least a day old. A record of a newer version or a damaged one is kept.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Self

from pydantic import ValidationError

from verifyctl import lock
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.output import render_json
from verifyctl.recordschema import RUN_ID_PATTERN, RunResult
from verifyctl.statedir import make_new_dir, open_existing_dir, open_state_dir

RECORD = "record.json"
LOG = "log.jsonl"
MAX_RECORD_BYTES = 16 * 1024 * 1024
# A run directory has no record only between its creation and its first write.
NO_RECORD_GRACE = timedelta(days=1)

_RUN_ID = re.compile(RUN_ID_PATTERN)
_KEY = re.compile(r"[0-9a-f]{16}")
_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
_ID_ATTEMPTS = 100
_ID_TIME = "%Y%m%dT%H%M%SZ"
_FAILED = ("fail", "timeout", "error", "interrupted")

Record = dict[str, Any]
# Whether the run of an ``incomplete`` record may still be going.
Running = Callable[[Record], bool]


def state_key(text: str) -> str:
    """The key of a repo id or tree root in the state directory."""
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def timestamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _internal(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERNAL, message)


def parse_record(data: bytes) -> Record | None:
    """The record in ``data``, or ``None`` if it is not a valid one of this version."""
    try:
        document = json.loads(data)
        if not isinstance(document, dict) or type(document.get("schema_version")) is not int:
            return None
        RunResult.model_validate(document)
    except (ValueError, RecursionError, ValidationError):
        return None
    return document


def recorded_digest(record: Mapping[str, Any]) -> str | None:
    """The declaration digest of a record; ``None`` for one written before it existed or for a
    run that had no declaration."""
    return record["declaration"].get("digest")


def is_clean_pass(record: Mapping[str, Any]) -> bool:
    """interface.md, last: the runs ``last`` reports and ``prune`` keeps. The result of
    ``last`` has the time of the end, so a pass without one is not a clean pass."""
    scope = record["scope"]
    return (
        record["result"] == "pass"
        and record["finished"] is not None
        and record["commit"] is not None
        and scope is not None
        and scope["coverage"] == "all"
        and record["dirty"] is False
        and record["changed_during_run"] is False
    )


# --- writing ---


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _replace(directory_fd: int | None, name: str, data: bytes) -> None:
    """``name`` in the directory holds its old content or ``data``, never part of either.
    Without a descriptor ``name`` is a path, and the directory is not synced."""
    # Not made from ``name``, which may be as long as a file name can be.
    temporary = os.path.join(os.path.dirname(name), f".verifyctl-{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
    try:
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary, dir_fd=directory_fd)
        raise
    if directory_fd is not None:
        os.fsync(directory_fd)


@dataclass
class RunDir:
    """The directory of one run. Step logs and the changed-file list go in ``fd``/``path``.

    ``run`` writes ``changed-files`` here before the first ``write``.
    """

    run_id: str
    path: str
    repo: str
    fd: int

    def write(self, result: Mapping[str, Any]) -> None:
        """Replace ``record.json`` with ``result``, which must be of this run."""
        if result.get("run_id") != self.run_id or result.get("repo") != self.repo:
            raise ValueError("the result is of another run")
        if not result.get("labels"):
            # Only written when there is one, so that an older reader still reads the record.
            result = {key: value for key, value in result.items() if key != "labels"}
        hooks = result.get("hooks")
        if hooks is not None and all(value is None for value in hooks.values()):
            # Only written when a hook is configured (#72), so an older reader still reads it.
            result = {key: value for key, value in result.items() if key != "hooks"}
        try:
            data = render_json(result).encode("ascii")
        except ValueError:  # NaN or infinity
            data = b""
        if len(data) > MAX_RECORD_BYTES or parse_record(data) is None:
            raise _internal("the run result does not have the shape of a record")
        try:
            _replace(self.fd, RECORD, data)
        except OSError as error:
            raise _internal(f"cannot write {self.path}/{RECORD}: {error.strerror}") from None

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _suffix() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(6))


def _after(suffix: str) -> str | None:
    """The suffix that follows ``suffix`` in id order; ``None`` after the last one."""
    order = "".join(sorted(_ALPHABET))  # the digits sort before the letters
    for i in range(len(suffix) - 1, -1, -1):
        if suffix[i] != order[-1]:
            step = order[order.index(suffix[i]) + 1]
            return suffix[:i] + step + order[0] * (len(suffix) - i - 1)
    return None


def new_run_id(now: datetime) -> str:
    """A run id for a run that is not recorded (it starts no step)."""
    return f"{now.astimezone(UTC).strftime(_ID_TIME)}-{_suffix()}"


def create_run(
    root: str | os.PathLike[str],
    repo: str,
    now: datetime,
    *,
    suffix: Callable[[], str] = _suffix,
) -> RunDir:
    """A new run directory, created exclusively: an id that is taken is never reused.

    The id of a run sorts after every id of the repo made in the same second: ids break the
    tie between runs that started in one second (``find_last``, ``prune``), and a random suffix
    alone would put a later run before an earlier one half of the time. A suffix that is not
    larger is replaced by the one after the largest."""
    key = state_key(repo)
    stamp = now.astimezone(UTC).strftime(_ID_TIME)
    parent = open_state_dir(root, "runs", key)
    try:
        try:
            taken = [name for name in os.listdir(parent) if name.startswith(f"{stamp}-")]
        except OSError as error:
            raise _internal(f"cannot read {root}/runs/{key}: {error.strerror}") from None
        latest = max(taken, default="")
        for _ in range(_ID_ATTEMPTS):
            run_id = f"{stamp}-{suffix()}"
            if run_id <= latest:
                # Not drawn again: the later the run in a busy second, the less likely a
                # random suffix is larger, and the ids are only an order.
                following = _after(latest[len(stamp) + 1 :])
                if following is None:
                    break
                run_id = f"{stamp}-{following}"
            path = os.path.join(os.fspath(root), "runs", key, run_id)
            try:
                fd = make_new_dir(parent, run_id, path)
            except FileExistsError:
                continue
            except OSError as error:
                raise _internal(f"cannot create {path}: {error.strerror}") from None
            return RunDir(run_id, path, repo, fd)
    finally:
        os.close(parent)
    raise _internal("cannot find a free run id")


# --- log.jsonl ---


def _append(root: str | os.PathLike[str], entry: Mapping[str, Any]) -> None:
    """One line with one ``write``, so that writers at the same time do not mix. A line that an
    earlier write left torn is ended first, in the same write."""
    data = render_json(entry).encode("ascii")
    path = os.path.join(os.fspath(root), LOG)
    directory = open_state_dir(root)
    try:
        # O_NONBLOCK: a FIFO of that name must not block.
        flags = os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        readable = True
        try:
            fd = os.open(LOG, flags | os.O_RDWR, 0o600, dir_fd=directory)
        except PermissionError:
            # A file without read permission is still appended to (and repaired below), but
            # its last byte cannot be checked.
            readable = False
            fd = os.open(LOG, flags | os.O_WRONLY, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise _internal(f"cannot use {path}: not a file of this user")
            os.fchmod(fd, 0o600)
            if readable and info.st_size and os.pread(fd, 1, info.st_size - 1) != b"\n":
                data = b"\n" + data
            if os.write(fd, data) != len(data):
                raise _internal(f"cannot write {path}: only part of the line was written")
        finally:
            os.close(fd)
    except OSError as error:
        raise _internal(f"cannot write {path}: {error.strerror}") from None
    finally:
        os.close(directory)


def log_run(root: str | os.PathLike[str], result: Mapping[str, Any], now: datetime) -> None:
    """The line of a finished, recorded run (schemas/log.json)."""
    steps = result["steps"]
    entry = {
        "ts": timestamp(now),
        "event": "run",
        **{k: result[k] for k in ("run_id", "repo", "tier", "result", "reason", "commit")},
        "coverage": result["scope"]["coverage"],
        "steps": len(steps),
        "failed": sum(step["status"] in _FAILED for step in steps),
        "duration_s": result["duration_s"],
    }
    _append(root, entry)


def log_prune(root: str | os.PathLike[str], removed: int, now: datetime) -> None:
    _append(root, {"ts": timestamp(now), "event": "prune", "removed": removed})


# --- reading and pruning ---


@dataclass
class Pruned:
    """What a prune removed (run id and repo id, ``None`` if unknown), how many runs stay and
    which of those could not be deleted (path and why)."""

    removed: list[tuple[str, str | None]] = field(default_factory=list)
    kept: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class _Run:
    run_id: str
    exists: bool  # there is something named record.json
    record: Record | None  # None with ``exists``: newer, damaged or not a plain file


def _read_record(run_fd: int, run_id: str, key: str) -> _Run:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(RECORD, flags, dir_fd=run_fd)
    except FileNotFoundError:
        return _Run(run_id, False, None)
    except OSError:
        return _Run(run_id, True, None)
    try:
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return _Run(run_id, True, None)
            data = file.read(MAX_RECORD_BYTES + 1)
    except OSError:
        return _Run(run_id, True, None)
    record = parse_record(data) if len(data) <= MAX_RECORD_BYTES else None
    # A record that was copied or moved here says nothing about this directory.
    if record is not None and (
        record["run_id"] != run_id or record["repo"] is None or state_key(record["repo"]) != key
    ):
        record = None
    return _Run(run_id, True, record)


@contextlib.contextmanager
def _directory(parent: int, name: str, path: str, *, tighten: bool) -> Iterator[int | None]:
    """A run directory; ``None`` if it is gone, a link or not safe to use."""
    try:
        fd = open_existing_dir(path, name, parent, tighten=tighten)
    except VerifyctlError:
        fd = None
    try:
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _exists(directory_fd: int, name: str) -> bool:
    try:
        os.lstat(name, dir_fd=directory_fd)
    except FileNotFoundError:
        return False
    return True


def _delete(parent: int, run: int, run_id: str) -> bool:
    """Remove a run directory, the record first. False if it stays or another removed it."""
    names = os.listdir(run)
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            if stat.S_ISDIR(os.lstat(name, dir_fd=run).st_mode):
                return False  # not something this tool made: leave all of it
    # Record first: a prune cut short leaves no record that names logs which are gone.
    for name in sorted(names, key=lambda n: n != RECORD):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=run)
    try:
        os.rmdir(run_id, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTEMPTY):
            return False  # another prune was first, or something is being written
        raise
    return True


def _started(run: _Run) -> datetime | None:
    """When the run started: from its record, else from its id."""
    try:
        if run.record is not None:
            return datetime.fromisoformat(run.record["started"])
        return datetime.strptime(run.run_id[:16], _ID_TIME).replace(tzinfo=UTC)
    except ValueError:
        return None


def _prune_repo(
    runs_fd: int,
    key: str,
    path: str,
    older_than: timedelta,
    now: datetime,
    dry_run: bool,
    running: Running,
    pruned: Pruned,
) -> None:
    repo_fd = open_existing_dir(path, key, runs_fd, tighten=not dry_run)
    if repo_fd is None:
        return
    try:
        found: list[_Run] = []
        for name in sorted(os.listdir(repo_fd)):
            if not _RUN_ID.fullmatch(name):
                continue
            with _directory(repo_fd, name, f"{path}/{name}", tighten=False) as run_fd:
                if run_fd is None:
                    pruned.kept += _exists(repo_fd, name)
                    continue
                run = _read_record(run_fd, name, key)
                if run.record is not None and run.record["reason"] == "incomplete":
                    if running(run.record):
                        pruned.kept += 1
                        continue
                    # It may have finished between the read and the question.
                    run = _read_record(run_fd, name, key)
                found.append(run)

        keep = _kept_passes(found)

        for run in found:
            started = _started(run)
            age = None if started is None else now - started
            expired = age is not None and age > older_than
            if run.exists:
                expired = expired and run.record is not None and run.run_id not in keep
            else:
                expired = expired and age is not None and age > NO_RECORD_GRACE
            run_path = f"{path}/{run.run_id}"
            try:
                gone = expired and _remove(repo_fd, run.run_id, run_path, dry_run)
            except OSError as error:
                pruned.failed.append((run_path, error.strerror or "error"))
                pruned.kept += 1
                continue
            if gone:
                repo = None if run.record is None else run.record["repo"]
                pruned.removed.append((run.run_id, repo))
            elif _exists(repo_fd, run.run_id):
                pruned.kept += 1
    finally:
        os.close(repo_fd)


# How many declarations keep a clean pass per repo and tier (interface.md, prune).
KEPT_DECLARATIONS = 3


def _kept_passes(found: list[_Run]) -> set[str]:
    """Run ids ``prune`` never removes for being old: per repo and tier the newest clean pass
    overall and the newest clean pass of each of the ``KEPT_DECLARATIONS`` declarations (digests)
    with the newest passes. A record without a digest is no declaration: ``last`` in a tree never
    reports it, so only the first rule can keep it."""
    passes: dict[tuple[str, str], list[tuple[datetime, str, str | None]]] = {}
    for run in found:
        record, started = run.record, _started(run)
        if record is not None and started is not None and is_clean_pass(record):
            group = (record["repo"], record["tier"])
            passes.setdefault(group, []).append((started, run.run_id, recorded_digest(record)))
    keep: set[str] = set()
    for group_passes in passes.values():
        group_passes.sort(reverse=True)  # newest first, the larger run id breaking a tie
        keep.add(group_passes[0][1])
        seen: set[str] = set()
        for _, run_id, digest in group_passes:
            if digest is not None and digest not in seen and len(seen) < KEPT_DECLARATIONS:
                seen.add(digest)
                keep.add(run_id)
    return keep


def _check_repo_dirs(runs_fd: int, root: str, keys: list[str]) -> None:
    """Refuse an unusable repo directory before anything is deleted, so that no removal goes
    unreported."""
    for key in keys:
        fd = open_existing_dir(f"{root}/runs/{key}", key, runs_fd, tighten=False)
        if fd is not None:
            os.close(fd)


def _remove(repo_fd: int, run_id: str, path: str, dry_run: bool) -> bool:
    """Remove one expired run, or with ``dry_run`` say whether it would be."""
    with _directory(repo_fd, run_id, path, tighten=not dry_run) as run_fd:
        if run_fd is None:
            return False
        try:
            if dry_run:
                return not any(
                    stat.S_ISDIR(os.lstat(n, dir_fd=run_fd).st_mode) for n in os.listdir(run_fd)
                )
            return _delete(repo_fd, run_fd, run_id)
        except FileNotFoundError:
            return False


def _clean_passes(root: str, repo: str, tier: str) -> list[tuple[datetime, str, Record]]:
    """The clean passes of ``repo`` and ``tier``, newest first. Nothing is created or changed;
    what is unsafe or not understood is skipped, as an unusable repo directory is an error."""
    key = state_key(repo)
    path = root
    try:
        root_fd = open_existing_dir(path, path, None, tighten=False)
        if root_fd is None:
            return []
        try:
            path = f"{root}/runs"
            runs_fd = open_existing_dir(path, "runs", root_fd, tighten=False)
        finally:
            os.close(root_fd)
        if runs_fd is None:
            return []
        try:
            path = f"{root}/runs/{key}"
            repo_fd = open_existing_dir(path, key, runs_fd, tighten=False)
        finally:
            os.close(runs_fd)
        if repo_fd is None:
            return []
        found: list[tuple[datetime, str, Record]] = []
        try:
            for name in os.listdir(repo_fd):
                if not _RUN_ID.fullmatch(name):
                    continue
                with _directory(repo_fd, name, f"{path}/{name}", tighten=False) as run_fd:
                    if run_fd is None:
                        continue
                    run = _read_record(run_fd, name, key)
                record = run.record
                started = _started(run)
                if (
                    record is not None
                    and started is not None
                    and record["repo"] == repo
                    and record["tier"] == tier
                    and is_clean_pass(record)
                ):
                    found.append((started, name, record))
        finally:
            os.close(repo_fd)
    except OSError as error:
        raise _internal(f"cannot read {path}: {error.strerror}") from None
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return found


def find_last(
    root: str | os.PathLike[str],
    repo: str,
    tier: str,
    *,
    on_branch: Callable[[str], bool] | None = None,
    digest: str | None = None,
) -> Record | None:
    """The newest clean pass of ``repo`` and ``tier`` (by start, then run id), of those whose
    commit ``on_branch`` accepts and, with ``digest``, that were recorded under that declaration
    (a record with another or no digest is skipped); all of them without. ``None`` if none."""
    for _, _, record in _clean_passes(os.fspath(root).rstrip("/"), repo, tier):
        if digest is not None and recorded_digest(record) != digest:
            continue
        if on_branch is None or on_branch(record["commit"]):
            return record
    return None


# --- show-run ---

# What ``show-run --log`` reads of a stored log: its end. A log is at most ``log_max_bytes``
# (user config) long when written, which this command does not read.
MAX_LOG_READ = 16 * 1024 * 1024
_NEWEST_VERSION = 1


@dataclass(frozen=True)
class StoredRun:
    """A run found by id: its validated record and its run directory, open as ``fd`` until
    ``close`` (or the end of a ``with`` block)."""

    record: Record
    fd: int
    path: str  # of the run directory, for messages

    def close(self) -> None:
        os.close(self.fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _stored_record(run_fd: int, run_id: str, path: str) -> Record | None:
    """The record of the run directory; ``None`` if there is none. ``not_found`` for one of a
    newer version, ``internal`` for one that is damaged or of another run."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(RECORD, flags, dir_fd=run_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _internal(f"cannot read {path}/{RECORD}: {error.strerror}") from None
    try:
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise _internal(f"cannot read {path}/{RECORD}: not a plain file of this user")
            data = file.read(MAX_RECORD_BYTES + 1)
    except OSError as error:
        raise _internal(f"cannot read {path}/{RECORD}: {error.strerror}") from None
    if len(data) <= MAX_RECORD_BYTES:
        try:
            document = json.loads(data)
        except (ValueError, RecursionError):
            document = None
        version = document.get("schema_version") if isinstance(document, dict) else None
        if type(version) is int and version > _NEWEST_VERSION:
            raise VerifyctlError(
                ErrorCode.NOT_FOUND,
                f"run {run_id} was recorded by a newer verifyctl (schema_version {version});"
                " upgrade to read it",
            )
        record = parse_record(data)
        if record is not None and record["run_id"] == run_id:
            return record
    raise _internal(f"the record {path}/{RECORD} is damaged or not of run {run_id}")


def find_run(
    root: str | os.PathLike[str], run_id: str, warn: Callable[[str], None]
) -> StoredRun | None:
    """The run ``run_id`` (a valid run id), looked up as ``runs/<key>/<run_id>`` in every repo key
    directory in key order; the first with a record wins. Creates and changes nothing. ``None``
    if there is none. A repo key directory that is not usable is skipped with a ``warn``; a run
    directory that is not usable, and a record that is damaged, are ``internal``. The caller
    closes the result."""
    root_path = os.fspath(root).rstrip("/")
    path = root_path
    try:
        root_fd = open_existing_dir(path, path, None, tighten=False)
        if root_fd is None:
            return None
        try:
            path = f"{root_path}/runs"
            runs_fd = open_existing_dir(path, "runs", root_fd, tighten=False)
        finally:
            os.close(root_fd)
        if runs_fd is None:
            return None
        try:
            for key in sorted(k for k in os.listdir(runs_fd) if _KEY.fullmatch(k)):
                path = f"{root_path}/runs/{key}"
                found = _find_in_key(runs_fd, key, path, run_id, warn)
                if found is not None:
                    return found
        finally:
            os.close(runs_fd)
    except OSError as error:
        raise _internal(f"cannot read {path}: {error.strerror}") from None
    return None


def _find_in_key(
    runs_fd: int, key: str, path: str, run_id: str, warn: Callable[[str], None]
) -> StoredRun | None:
    try:
        repo_fd = open_existing_dir(path, key, runs_fd, tighten=False)
    except VerifyctlError as error:
        warn(f"skipped {path}: {error.message}")
        return None
    if repo_fd is None:
        return None
    try:
        run_path = f"{path}/{run_id}"
        run_fd = open_existing_dir(run_path, run_id, repo_fd, tighten=False)
    finally:
        os.close(repo_fd)
    if run_fd is None:
        return None
    try:
        record = _stored_record(run_fd, run_id, run_path)
    except BaseException:
        os.close(run_fd)
        raise
    if record is None:
        os.close(run_fd)
        return None
    return StoredRun(record, run_fd, run_path)


def read_stored_log(run: StoredRun, name: str) -> bytes | None:
    """The end (at most ``MAX_LOG_READ`` bytes) of the file ``name`` of the run directory; ``None``
    if there is none. It is opened relative to the directory without following a link, and must
    be a regular file of this user with one link, else ``internal``."""
    path = run.path
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(name, flags, dir_fd=run.fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _internal(f"cannot read {path}/{name}: {error.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            raise _internal(f"cannot read {path}/{name}: not a plain file of this user")
        start = max(info.st_size - MAX_LOG_READ, 0)
        want = info.st_size - start
        data = bytearray()
        while len(data) < want:
            chunk = os.pread(fd, min(1024 * 1024, want - len(data)), start + len(data))
            if not chunk:
                break
            data += chunk
        return bytes(data)
    except OSError as error:
        raise _internal(f"cannot read {path}/{name}: {error.strerror}") from None
    finally:
        os.close(fd)


# --- runs ---

# At most this many run directories are opened by one listing, newest first.
MAX_LISTED_OPEN = 2000


@dataclass
class Scan:
    """What ``scan_runs`` found: the accepted records (in directory order, newest first), whether
    records were left unexamined or unlisted, and how many could not be used."""

    records: list[Record] = field(default_factory=list)
    truncated: bool = False
    skipped: int = 0


def _listed_record(run_fd: int, run_id: str, key: str) -> tuple[Record | None, bool]:
    """The record of a run directory and whether to count a skip: ``(None, False)`` if there is
    no record file, ``(None, True)`` if it is not usable (as ``show-run`` reads it: no link, a
    regular file of this user with one link, bounded, of this version, of this directory)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(RECORD, flags, dir_fd=run_fd)
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        # Checked on the descriptor before any read; closed here on every path.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
            return None, True
        chunks: list[bytes] = []
        size = 0
        while size <= MAX_RECORD_BYTES:
            chunk = os.read(fd, MAX_RECORD_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None, True
    finally:
        os.close(fd)
    if len(data) > MAX_RECORD_BYTES:
        return None, True
    record = parse_record(data)  # a newer schema_version is not valid here either
    if record is None:
        return None, True
    if record["run_id"] != run_id or record["repo"] is None or state_key(record["repo"]) != key:
        return None, True
    return record, False


def scan_runs(
    root: str | os.PathLike[str],
    repo: str,
    accept: Callable[[Record], bool],
    limit: int,
    warn: Callable[[str], None],
) -> Scan:
    """The records of ``repo`` that ``accept`` takes: at most ``limit`` of them, looked for in at
    most ``MAX_LISTED_OPEN`` run directories, newest directory first (run ids sort by time, so no
    record is opened to order them). Creates and changes nothing. ``truncated`` is set when a
    directory is left unexamined. A run directory or record that is not usable is counted in
    ``skipped``; a repo key directory that is not usable is a ``warn`` and an empty result; an
    unusable state or ``runs`` directory is ``internal``."""
    root_path = os.fspath(root).rstrip("/")
    path = root_path
    scan = Scan()
    try:
        root_fd = open_existing_dir(path, path, None, tighten=False)
        if root_fd is None:
            return scan
        try:
            path = f"{root_path}/runs"
            runs_fd = open_existing_dir(path, "runs", root_fd, tighten=False)
        finally:
            os.close(root_fd)
        if runs_fd is None:
            return scan
        key = state_key(repo)
        try:
            path = f"{root_path}/runs/{key}"
            try:
                repo_fd = open_existing_dir(path, key, runs_fd, tighten=False)
            except VerifyctlError as error:
                warn(f"skipped {path}: {error.message}")
                return scan
        finally:
            os.close(runs_fd)
        if repo_fd is None:
            return scan
        try:
            names = sorted((n for n in os.listdir(repo_fd) if _RUN_ID.fullmatch(n)), reverse=True)
            for opened, name in enumerate(names):
                if len(scan.records) == limit or opened == MAX_LISTED_OPEN:
                    scan.truncated = True
                    break
                run_path = f"{path}/{name}"
                try:
                    run_fd = open_existing_dir(run_path, name, repo_fd, tighten=False)
                except VerifyctlError:
                    scan.skipped += 1
                    continue
                if run_fd is None:
                    continue
                try:
                    record, bad = _listed_record(run_fd, name, key)
                finally:
                    os.close(run_fd)
                scan.skipped += bad
                if record is not None and record["repo"] == repo and accept(record):
                    scan.records.append(record)
        finally:
            os.close(repo_fd)
    except OSError as error:
        raise _internal(f"cannot read {path}: {error.strerror}") from None
    return scan


def prune(
    root: str | os.PathLike[str],
    older_than_s: float,
    now: datetime,
    *,
    dry_run: bool = False,
    repo: str | None = None,
    running: Running | None = None,
) -> Pruned:
    """Delete the runs that started more than ``older_than_s`` ago, of one repo or of all,
    keeping, per repo and tier, the newest clean pass and the newest of each of the
    ``KEPT_DECLARATIONS`` newest declarations. Creates nothing and logs nothing."""
    root = os.fspath(root).rstrip("/")
    if running is None:
        running = lock.running_check(root)
    pruned = Pruned()
    tighten = not dry_run
    older_than = timedelta(seconds=older_than_s)
    path = root
    try:
        root_fd = open_existing_dir(path, path, None, tighten=tighten)
        if root_fd is None:
            return pruned
        try:
            path = f"{root}/runs"
            runs_fd = open_existing_dir(path, "runs", root_fd, tighten=tighten)
        finally:
            os.close(root_fd)
        if runs_fd is None:
            return pruned
        try:
            keys = [state_key(repo)] if repo is not None else sorted(os.listdir(runs_fd))
            keys = [key for key in keys if _KEY.fullmatch(key)]
            _check_repo_dirs(runs_fd, root, keys)
            for key in keys:
                path = f"{root}/runs/{key}"
                _prune_repo(runs_fd, key, path, older_than, now, dry_run, running, pruned)
        finally:
            os.close(runs_fd)
    except OSError as error:
        raise _internal(f"cannot prune {path}: {error.strerror}") from None
    pruned.removed.sort(key=lambda item: item[0])
    return pruned


def prune_after_run(
    root: str | os.PathLike[str],
    repo: str,
    retention_s: float,
    now: datetime,
    held: lock.Lease | None = None,
) -> None:
    """Remove the repo's expired runs when a run finishes; ``run`` calls it after ``log_run``.

    ``held`` is the tree lock of this run, which is not read as another run in progress.
    Never an error: the run has its result, whatever becomes of old ones.
    """
    with contextlib.suppress(VerifyctlError, OSError):
        removed = len(
            prune(
                root,
                retention_s,
                now,
                repo=repo,
                running=lock.running_check(os.fspath(root).rstrip("/"), held),
            ).removed
        )
        if removed:
            log_prune(root, removed, now)


# --- --output ---


def clear_output(path: str) -> None:
    """Remove what an earlier run left at ``--output FILE``, so it is not read as this run's.
    Anything but a file or a link there, or that cannot be removed, is a usage error.

    ``run`` calls this as soon as the command line is accepted, and ``write_output`` with the
    result or the error envelope.
    """
    parent = os.path.dirname(path) or "."
    if not os.path.isdir(parent):
        # Found now, not after the steps ran and the result could no longer be delivered.
        raise VerifyctlError(ErrorCode.USAGE, f"--output directory does not exist: {parent}")
    try:
        mode = os.lstat(path).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise VerifyctlError(ErrorCode.USAGE, f"--output is not a file: {path}")
        os.unlink(path)
    except FileNotFoundError:
        return
    except OSError as error:
        raise VerifyctlError(
            ErrorCode.USAGE, f"--output cannot be removed: {path}: {error.strerror}"
        ) from None


def write_output(path: str, document: Mapping[str, Any]) -> None:
    """Write ``document`` to ``path`` by rename, mode 0600."""
    data = render_json(document).encode("ascii")
    directory, name = os.path.split(path)
    try:
        try:
            fd = os.open(directory or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError as error:
            if error.errno != errno.EACCES:
                raise
            fd, target = None, path  # writable but not readable: work by path
        else:
            target = name
        try:
            with contextlib.suppress(FileNotFoundError):
                mode = os.lstat(target, dir_fd=fd).st_mode
                # A rename would take the place of a device or a FIFO.
                if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                    raise _internal(f"cannot write {path}: not a file")
            _replace(fd, target, data)
        finally:
            if fd is not None:
                os.close(fd)
    except OSError as error:
        raise _internal(f"cannot write {path}: {error.strerror}") from None
