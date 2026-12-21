"""Record every process a test starts and kill exactly those on teardown; never by pattern.

A direct child is killed through its own handle, which refuses once it was reaped. Any other
process (a member of a recorded child's session, or a pid a script reported) is signalled only
through a pidfd, or after its ``/proc`` start time still matches the recorded one.
"""

from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass, field

import pytest

from verifyctl.gateway import Child, ChildSpec, SubprocessGateway


def proc_stat(pid: int) -> tuple[str, int, int] | None:
    """``(state, session id, start time)`` from ``/proc``, or ``None``."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
    except OSError:
        return None
    rest = data[data.rindex(b")") + 2 :].split()
    return rest[0].decode(), int(rest[3]), int(rest[19])


def alive(pid: int, start: int) -> bool:
    """True while the process that had ``pid`` at ``start`` runs (a zombie is dead)."""
    stat = proc_stat(pid)
    return stat is not None and stat[0] != "Z" and stat[2] == start


@dataclass
class _Pid:
    pid: int
    start: int
    pidfd: int | None

    def kill(self) -> None:
        try:
            if self.pidfd is not None:
                signal.pidfd_send_signal(self.pidfd, signal.SIGKILL)
            elif alive(self.pid, self.start):
                os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _record(pid: int) -> _Pid | None:
    pidfd = None
    if hasattr(os, "pidfd_open"):
        try:
            pidfd = os.pidfd_open(pid)
        except OSError:
            pass
    stat = proc_stat(pid)  # after the pidfd, so both name the same process
    if stat is None:
        if pidfd is not None:
            os.close(pidfd)
        return None
    return _Pid(pid, stat[2], pidfd)


@dataclass
class Tracker:
    children: list[tuple[Child, int | None]] = field(default_factory=list)  # with start time
    pids: list[_Pid] = field(default_factory=list)
    survivors: set[int] = field(default_factory=set)

    def track_child(self, child: Child) -> None:
        stat = proc_stat(child.pid)
        self.children.append((child, None if stat is None else stat[2]))

    def track_pid(self, pid: int) -> None:
        """Record a descendant while it runs, for example one whose pid a script wrote down."""
        item = _record(pid)
        if item is not None:
            self.pids.append(item)

    def expect_survivor(self, pid: int) -> None:
        """A recorded process that is meant to outlive the test body (still killed)."""
        self.survivors.add(pid)

    def _session_members(self, leader: int, start: int) -> list[int]:
        stat = proc_stat(leader)
        if stat is not None and stat[2] != start:
            return []  # the leader's pid was reused: the session is not ours
        members = []
        for name in os.listdir("/proc") if os.path.isdir("/proc") else []:
            if name.isdigit() and int(name) != leader:
                other = proc_stat(int(name))
                if other is not None and other[1] == leader and other[2] >= start:
                    members.append(int(name))
        return members

    def teardown(self) -> list[int]:
        """Kill every recorded process still running; return those not expected to be."""
        leaked: list[int] = []
        for child, start in self.children:
            if child.new_session and start is not None:
                for pid in self._session_members(child.pid, start):
                    self.track_pid(pid)
            if child.poll() is None:
                leaked.append(child.pid)
                child.kill()
                child.wait(5)
        for item in self.pids:
            if alive(item.pid, item.start):
                leaked.append(item.pid)
                item.kill()
        deadline = time.monotonic() + 5
        for item in self.pids:
            while alive(item.pid, item.start) and time.monotonic() < deadline:
                time.sleep(0.02)
            if item.pidfd is not None:
                os.close(item.pidfd)
        self.children.clear()
        self.pids.clear()
        return sorted(set(leaked) - self.survivors)


def track_gateway(tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every ``SubprocessGateway`` record its children in ``tracker``."""
    real = SubprocessGateway.start

    def start(gateway: SubprocessGateway, spec: ChildSpec):
        child = real(gateway, spec)
        tracker.track_child(child)
        return child

    monkeypatch.setattr(SubprocessGateway, "start", start)
