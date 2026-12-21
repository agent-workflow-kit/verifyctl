"""The single boundary to the outside: child processes, the clock and signal handlers.

No other module spawns or signals a process (``tests/test_import_boundary.py``). Commands are
argv sequences, never a shell string, a child's environment is always given explicitly, and its
standard input is always ``/dev/null``. Tests substitute ``tests/fake_gateway.py``.
"""

from __future__ import annotations

import enum
import os
import signal
import subprocess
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

    def __post_init__(self) -> None:
        if isinstance(self.argv, str | bytes) or not self.argv or not self.argv[0]:
            raise ValueError("argv must be a non-empty list of strings with a program name")
        if any(not isinstance(a, str) or "\0" in a for a in self.argv):
            raise ValueError("argv entries must be strings without NUL")
        if self.cwd is not None and "\0" in self.cwd:
            raise ValueError("cwd must not contain NUL")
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
        """Signal the group of a ``new_session`` child; nothing once it was reaped."""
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
        self, argv: Sequence[str], *, env: Mapping[str, str], timeout: float, cwd: str | None = None
    ) -> Completed:
        """Run to completion. ``TimeoutError`` (child killed) after ``timeout`` seconds.

        A child that has exited while something it started still holds a pipe returns its own
        status with the output read by then. That grandchild is not killed: the child is not
        given a process group of its own, so that a caller's group kill still reaches it.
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
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def signal_group(self, sig: int) -> None:
        if not self.new_session:
            raise ValueError("child has no process group of its own")
        if self._popen.returncode is not None:
            return  # reaped: the group id may belong to someone else by now
        try:
            os.killpg(self.pid, sig)
        except ProcessLookupError:
            pass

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
        # TODO(#10): PR_SET_PDEATHSIG for step processes (interface.md, Step execution).
        _keep_exit_statuses()
        popen = subprocess.Popen(
            list(spec.argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=spec.stderr.value,
            cwd=spec.cwd,
            env=dict(spec.env),
            start_new_session=spec.new_session,
        )
        return _Child(popen, spec.new_session)

    def run(
        self, argv: Sequence[str], *, env: Mapping[str, str], timeout: float, cwd: str | None = None
    ) -> Completed:
        return self.start(ChildSpec(argv, env=env, cwd=cwd)).communicate(timeout)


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
