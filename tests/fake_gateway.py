"""Fakes for the gateway and the clock, passed in by dependency injection.

``FakeGateway`` records every spec and answers from ``script``. A spec is validated by
``ChildSpec`` itself, so both gateways refuse the same arguments, environment and directory
strings. Whether the program and the directory exist is scripted, not checked.
"""

from __future__ import annotations

import io
import os
import signal
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import IO

from verifyctl.gateway import ChildSpec, Completed, Stderr


@dataclass
class FakeResult:
    stdout: bytes = b""
    stderr: bytes = b""
    returncode: int = 0
    running: bool = False  # True: it does not end until it is killed
    leftovers: bool = False  # True: it leaves processes behind in its session
    stopped_by: Collection[int] = (signal.SIGKILL,)  # what ends them; () for nothing
    unkillable: bool = False  # True: the first process ignores SIGKILL (stuck, e.g. in the kernel)
    blind: bool = False  # True: no /proc, so nothing can be said about the session


def _pipe(data: bytes) -> IO[bytes]:
    """A real pipe holding ``data``, closed for writing: the step runner polls a descriptor."""
    read_end, write_end = os.pipe()
    with os.fdopen(write_end, "wb", buffering=0) as writer:
        os.set_blocking(write_end, False)
        if data and writer.write(data) != len(data):
            raise ValueError("scripted output does not fit in a pipe")
    return os.fdopen(read_end, "rb")


class FakeChild:
    def __init__(self, spec: ChildSpec, result: FakeResult, pid: int) -> None:
        self.pid = pid
        self.new_session = spec.new_session
        joined = result.stderr if spec.stderr is Stderr.STDOUT else b""
        data = result.stdout + joined
        self.stdout: IO[bytes] | None = _pipe(data) if spec.new_session else io.BytesIO(data)
        self.stderr: IO[bytes] | None = (
            io.BytesIO(result.stderr) if spec.stderr is Stderr.PIPE else None
        )
        self.signals: list[int] = []
        self.lost = False
        self.blind = result.blind
        self._unkillable = result.unkillable
        self._leftovers = result.leftovers
        self._stopped_by = result.stopped_by
        self.reaped = False
        self._code = None if result.running else result.returncode

    def start_time(self) -> int | None:
        return None

    def group_alive(self) -> bool:
        if not self.new_session:
            raise ValueError("child has no process group of its own")
        if self.blind:
            return False
        return not self.reaped and (self._code is None or self._leftovers)

    def poll(self) -> int | None:
        self.reaped = self._code is not None
        return self._code

    def wait(self, timeout: float | None = None) -> int:
        code = self.poll()
        if code is None:
            raise TimeoutError(f"fake child {self.pid} still running")
        return code

    def wait_exited(self, timeout: float) -> bool:
        return self._code is not None

    def signal_group(self, sig: int) -> None:
        if not self.new_session:
            raise ValueError("child has no process group of its own")
        if not self.reaped:
            self.signals.append(sig)
            if sig in self._stopped_by:
                self._leftovers = False
            if sig == signal.SIGKILL and self._code is None and not self._unkillable:
                self._code = -sig

    def kill(self) -> None:  # like the real one, never reaps
        if self._code is None:
            self._code = -signal.SIGKILL


@dataclass
class FakeGateway:
    script: Callable[[ChildSpec], FakeResult] = lambda spec: FakeResult()
    calls: list[ChildSpec] = field(default_factory=list)
    children: list[FakeChild] = field(default_factory=list)

    def start(self, spec: ChildSpec) -> FakeChild:
        self.calls.append(spec)
        child = FakeChild(spec, self.script(spec), 1000 + len(self.children))
        self.children.append(child)
        return child

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
        cwd: str | None = None,
        new_session: bool = False,
    ) -> Completed:
        child = self.start(ChildSpec(argv, env=env, cwd=cwd, new_session=new_session))
        code = child.poll()
        if code is None:
            child.kill()
            raise TimeoutError(f"fake child {child.pid} did not finish")
        assert child.stdout is not None and child.stderr is not None
        return Completed(code, child.stdout.read(), child.stderr.read())


@dataclass
class FakeClock:
    """Moves only when a test says so."""

    moment: datetime = datetime(2026, 1, 1, tzinfo=UTC)
    seconds: float = 0.0

    def now(self) -> datetime:
        return self.moment

    def monotonic(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        self.seconds += seconds
        self.moment += timedelta(seconds=seconds)
