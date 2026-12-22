"""The single boundary to the outside: child processes, the clock and signal handlers.

No other module spawns or signals a process (``tests/test_import_boundary.py``). Commands are
argv sequences, never a shell string, a child's environment is always given explicitly, and its
standard input is always ``/dev/null``. Tests substitute ``tests/fake_gateway.py``.

A ``new_session`` child is stopped and checked as its whole session, so that a process group made
inside it (``setpgid``, as ``timeout`` and ``set -m`` do) is covered. While the child is unreaped
its pid is reserved as the session id, so the members can only be its descendants. A process
group lies within one session, so signalling the group of a member reaches no other session.
Reading the session needs ``/proc``; without it only the child's own group is known.
"""

from __future__ import annotations

import ctypes
import enum
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import IO, Protocol


class Stderr(enum.Enum):
    DEVNULL = subprocess.DEVNULL
    PIPE = subprocess.PIPE
    STDOUT = subprocess.STDOUT  # joined into the stdout pipe


@dataclass(frozen=True)
class ChildSpec:
    """Everything needed to start one child; standard output is always a pipe."""

    argv: Sequence[str]
    env: Mapping[str, str] = field(repr=False)  # may hold secrets
    cwd: str | None = None
    stderr: Stderr = Stderr.PIPE
    # Its own session and process group (required by ``Child.signal_group``).
    new_session: bool = False
    # The file to execute when it is not ``argv[0]``; the child still sees ``argv`` as given.
    executable: str | None = None
    # Linux, best effort: the child gets SIGTERM if this process dies (PR_SET_PDEATHSIG).
    die_with_parent: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.argv, str | bytes) or not self.argv or not self.argv[0]:
            raise ValueError("argv must be a non-empty list of strings with a program name")
        if any(not isinstance(a, str) or "\0" in a for a in self.argv):
            raise ValueError("argv entries must be strings without NUL")
        if self.cwd is not None and "\0" in self.cwd:
            raise ValueError("cwd must not contain NUL")
        if self.executable is not None and "\0" in self.executable:
            raise ValueError("executable must not contain NUL")
        # The messages never name a value: the environment may hold secrets.
        if any(not k or "=" in k or "\0" in k for k in self.env):
            raise ValueError("env names must be non-empty, without '=' or NUL")
        if any("\0" in v for v in self.env.values()):
            raise ValueError("env values must not contain NUL")


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: bytes
    stderr: bytes


class Child(Protocol):
    pid: int
    new_session: bool
    stdout: IO[bytes] | None
    stderr: IO[bytes] | None
    # Something else reaped the child: its exit status is unknown and must not be trusted.
    lost: bool
    # ``group_alive`` had no usable ``/proc`` to look in, so its ``True`` says nothing.
    blind: bool

    def start_time(self) -> int | None:
        """The start time from ``/proc`` (clock ticks after boot); ``None`` if unknown."""
        ...

    def group_alive(self) -> bool:
        """Whether a process of a ``new_session`` child's session still runs.

        A zombie does not, unless only its main thread has exited. ``False`` once the child was
        reaped. Without ``/proc`` it cannot be told: ``True``, and ``blind`` is set.
        """
        ...

    def poll(self) -> int | None:
        """The exit status if the child ended (which reaps it), else ``None``."""
        ...

    def wait(self, timeout: float | None = None) -> int:
        """Wait for the child and reap it; ``TimeoutError`` after ``timeout`` seconds."""
        ...

    def wait_exited(self, timeout: float) -> bool:
        """Wait for the child to exit WITHOUT reaping it, so its group can still be signalled."""
        ...

    def signal_group(self, sig: int) -> None:
        """Signal every process group of a ``new_session`` child's session.

        Nothing once the child was reaped: it is the unreaped child that keeps the session and
        group ids from being reused. Without ``/proc`` only the child's own group is signalled.
        Never group 0 or 1, nor the caller's own.
        """
        ...

    def kill(self) -> None:
        """SIGKILL the child itself, without reaping it; nothing once it was reaped."""
        ...


class Gateway(Protocol):
    def start(self, spec: ChildSpec) -> Child:
        """Start a child without waiting. ``OSError`` if it cannot be started.

        An ignored SIGCHLD is reset to the default first, so the exit status is not lost; that
        takes the main thread, and elsewhere it is an ``OSError``.
        """
        ...

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
        cwd: str | None = None,
        new_session: bool = False,
    ) -> Completed:
        """Run to completion. ``TimeoutError`` (child killed) after ``timeout`` seconds.

        A child that has exited while something it started still holds a pipe returns its own
        status with the output read by then. That grandchild is not killed: the child is not
        given a process group of its own, so that a caller's group kill still reaches it.
        ``new_session`` gives it a session of its own, so that it has no controlling terminal.
        """
        ...


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time, aware, in UTC."""
        ...

    def monotonic(self) -> float: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class _Child:
    def __init__(self, popen: subprocess.Popen[bytes], new_session: bool) -> None:
        self._popen = popen
        self.pid = popen.pid
        self.new_session = new_session
        self.stdout = popen.stdout
        self.stderr = popen.stderr
        self.lost = False
        self.blind = False

    def start_time(self) -> int | None:
        if self._popen.returncode is not None:
            return None
        stat = _proc_stat(self.pid)
        return None if stat is None else stat.start_time

    def group_alive(self) -> bool:
        if not self.new_session:
            raise ValueError("child has no process group of its own")
        if not self._unreaped():
            return False
        groups = _session_groups(self.pid)
        if groups is None:
            self.blind = True  # TODO(#18): no /proc on macOS, so a stop takes the full grace
            return True
        return bool(groups)

    def _unreaped(self) -> bool:
        """The child is still ours to wait for, so its pid and group id name nothing else."""
        if self._popen.returncode is not None:
            return False
        if hasattr(os, "waitid"):
            try:
                os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            except ChildProcessError:
                self.lost = True
                self._popen.poll()  # marks it reaped; the status it makes up is not used
                return False
        return True

    def poll(self) -> int | None:
        return self._popen.poll()

    def wait(self, timeout: float | None = None) -> int:
        try:
            return self._popen.wait(timeout)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"pid {self.pid} still running after {timeout} s") from None

    def wait_exited(self, timeout: float) -> bool:
        # TODO(#18): os.waitid is missing on macOS before Python 3.13 (design.md, Spikes).
        deadline = time.monotonic() + timeout
        while self._popen.returncode is None:
            try:
                flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
                if os.waitid(os.P_PID, self.pid, flags) is not None:
                    break
            except ChildProcessError:  # reaped elsewhere
                self.lost = True
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def signal_group(self, sig: int) -> None:
        if not self.new_session:
            raise ValueError("child has no process group of its own")
        if not self._unreaped():
            return  # reaped: the group id may belong to someone else by now
        if self.pid <= 1 or self.pid == os.getpgrp():
            raise ValueError("refusing to signal a group that is not the child's own")
        own = os.getpgrp()
        # Looked up just before signalling: a group id is free again once its group is empty.
        for group in sorted({self.pid} | (_session_groups(self.pid) or set())):
            if group <= 1 or group == own:
                continue
            try:
                os.killpg(group, sig)
            except (ProcessLookupError, PermissionError):
                pass  # gone, or only another user's processes are left (a setuid program)

    def kill(self) -> None:
        # Not Popen.kill: it polls first, which reaps an exited child and frees its group id.
        if self._popen.returncode is None:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _close(self) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is not None:
                stream.close()

    def _after_exit(self) -> Completed:
        """The result of a child that exited while another process keeps a pipe open."""
        try:
            # Briefly: take what the child wrote that is still in the pipes.
            out, err = self._popen.communicate(timeout=0.1)
        except subprocess.TimeoutExpired as e:
            out, err = e.stdout, e.stderr
        self._close()
        return Completed(self._popen.returncode, out or b"", err or b"")

    def communicate(self, timeout: float) -> Completed:
        try:
            out, err = self._popen.communicate(timeout=timeout)
        except BaseException as e:
            if isinstance(e, subprocess.TimeoutExpired) and self._popen.poll() is not None:
                return self._after_exit()
            # Also on an interrupt: never leave the child behind.
            self.kill()
            self._popen.wait()
            self._close()
            if isinstance(e, subprocess.TimeoutExpired):
                raise TimeoutError(f"pid {self.pid} did not finish in {timeout} s") from None
            raise
        return Completed(self._popen.returncode, out or b"", err or b"")


@dataclass(frozen=True)
class _Stat:
    state: str
    group: int
    session: int
    start_time: int


def _proc_stat(pid: int) -> _Stat | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
        # The command name is in parentheses and may itself hold spaces and parentheses.
        fields = data[data.rindex(b")") + 2 :].split()
        return _Stat(fields[0].decode("ascii"), int(fields[2]), int(fields[3]), int(fields[19]))
    except (OSError, ValueError, IndexError):
        return None


def _runs(pid: int, stat: _Stat) -> bool:
    """Not dead. ``Z`` is also shown while threads run on after the main thread exited."""
    if stat.state != "Z":
        return stat.state != "X"
    try:
        return len(os.listdir(f"/proc/{pid}/task")) > 1
    except OSError:
        return False


def _session_groups(session: int) -> set[int] | None:
    """The process groups with a running process in ``session``; ``None`` without ``/proc``."""
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    if _proc_stat(os.getpid()) is None:
        return None
    groups: set[int] = set()
    for name in names:
        if name.isdigit():
            stat = _proc_stat(int(name))
            if stat is not None and stat.session == session and _runs(int(name), stat):
                groups.add(stat.group)
    return groups


def boot_id() -> str | None:
    """The id of this boot (Linux), so that a recorded process is never matched after a reboot
    that gave its numbers to others. ``None`` where the system has none."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            text = f.read(64).strip()
    except (OSError, ValueError):
        return None
    return text or None


def step_alive(session_id: int, start_time: int | None) -> bool:
    """Whether the step recorded as session ``session_id`` that began at ``start_time`` (its
    first process, in ``/proc`` clock ticks) is verifiably still there. Signals nothing.

    A live process with that id and that start time is the step. If that process is gone, a live
    process in the session that started no earlier is. A live process with that id but another
    start time is a reused id, which the kernel only hands out once the session is empty.
    Where the start time could not be read (``None``) but ``/proc`` can, a live process whose
    session is ``session_id`` counts as the step. Without ``/proc`` nothing can be verified:
    ``False``.
    TODO(#18): match the process group and start time from ``ps`` on macOS.
    """
    if session_id <= 1:
        return False
    leader = _proc_stat(session_id)
    if start_time is not None and leader is not None and _runs(session_id, leader):
        return leader.start_time == start_time and leader.session == session_id
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for name in names:
        if name.isdigit():
            stat = _proc_stat(int(name))
            if (
                stat is not None
                and stat.session == session_id
                and (start_time is None or stat.start_time >= start_time)
                and _runs(int(name), stat)
            ):
                return True
    return False


_PR_SET_PDEATHSIG = 1


def _parent_death_hook() -> Callable[[], None] | None:
    """What to run in a child between fork and exec so that it gets SIGTERM when we die."""
    if sys.platform != "linux":
        return None
    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl  # loaded before the fork
    except (OSError, AttributeError):
        return None
    parent = os.getpid()

    def arm() -> None:
        # Until exec the child has our handlers, which would swallow the SIGTERM.
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        prctl(_PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0)
        if os.getppid() != parent:  # it died before the request was in place
            os._exit(127)

    return arm


def _keep_exit_statuses() -> None:
    """With SIGCHLD ignored the kernel reaps children itself, and every status reads as 0."""
    if signal.getsignal(signal.SIGCHLD) is not signal.SIG_IGN:
        return
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    except ValueError:  # not the main thread
        raise OSError("SIGCHLD is ignored and only the main thread can reset it") from None


class SubprocessGateway:
    """The real gateway."""

    def start(self, spec: ChildSpec) -> _Child:
        _keep_exit_statuses()
        popen = subprocess.Popen(
            list(spec.argv),
            executable=spec.executable,
            preexec_fn=_parent_death_hook() if spec.die_with_parent else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=spec.stderr.value,
            cwd=spec.cwd,
            env=dict(spec.env),
            start_new_session=spec.new_session,
        )
        return _Child(popen, spec.new_session)

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
        cwd: str | None = None,
        new_session: bool = False,
    ) -> Completed:
        spec = ChildSpec(argv, env=env, cwd=cwd, new_session=new_session)
        return self.start(spec).communicate(timeout)


@contextmanager
def signal_handlers(signums: Iterable[int], handler: Callable[[int], None]) -> Iterator[None]:
    """Call ``handler(signum)`` for each of ``signums`` inside the block, then restore.

    Main thread only. Which signals, and leaving an ignored SIGHUP ignored, is the caller's
    decision.
    """
    previous = {}
    try:
        for signum in signums:
            previous[signum] = signal.signal(signum, lambda number, _frame: handler(number))
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, signal.SIG_DFL if old is None else old)
