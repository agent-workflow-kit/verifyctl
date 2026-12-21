"""Record every process a test starts and kill exactly those on teardown; never by pattern.

A direct child is killed through its own handle, which refuses once it was reaped. Any other
process (a member of a recorded child's session, a pid a script reported, or an orphan adopted
by pytest) is signalled only through a pidfd, or after its ``/proc`` start time still matches the
recorded one. ``Tracker`` says what is detected.
"""

from __future__ import annotations

import ctypes
import os
import signal
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

import pytest

from verifyctl.gateway import Child, ChildSpec, SubprocessGateway

HAS_PROC = os.path.isfile("/proc/self/stat")
_PR_SET_CHILD_SUBREAPER = 36
_PASSES = 20  # bound on every rescan loop


def _become_subreaper() -> bool:
    """Make orphaned descendants children of this process (Linux; tests only)."""
    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
    except (OSError, AttributeError):
        return False
    return prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0


def proc_stat(pid: int) -> tuple[str, int, int, int] | None:
    """``(state, session id, start time, parent pid)`` from ``/proc``, or ``None``."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read()
    except OSError:
        return None
    rest = data[data.rindex(b")") + 2 :].split()
    return rest[0].decode(), int(rest[3]), int(rest[19]), int(rest[1])


def _processes() -> Iterator[tuple[int, tuple[str, int, int, int]]]:
    for name in os.listdir("/proc") if HAS_PROC else []:
        if name.isdigit():
            stat = proc_stat(int(name))
            if stat is not None:
                yield int(name), stat


def sweep_off_reason(
    pid: int, scan: Callable[[], Iterable[tuple[int, tuple[str, int, int, int]]]]
) -> str | None:
    """Why process ``pid`` must not sweep its descendants, or ``None`` when it may.

    The sweep kills every child of pytest, so it needs all of them to come from the tests. A
    process that execs into pytest keeps its children, and their later orphans would be adopted
    too, so leaving out a snapshot of pids is not enough.
    """
    if pid == 1:
        return "pytest is pid 1, so every orphan of the pid namespace becomes its child"
    try:
        processes = dict(scan())
    except OSError as error:
        return f"the /proc scan failed: {error}"
    if pid not in processes:
        return "/proc is unavailable or does not show pytest (macOS: #18)"
    if any(stat[3] == pid for stat in processes.values()):
        return "pytest already has a child that no test started"
    return None


def _setup_sweep() -> str | None:
    """Become a child subreaper if the sweep is safe; else say why it is off."""
    reason = sweep_off_reason(os.getpid(), _processes)
    if reason is None and not _become_subreaper():
        reason = "needs prctl child subreaper (#18)"
    return reason


# Decided once, at import. TODO(#18): without /proc and prctl (macOS) only direct children
# are recorded.
SWEEP_OFF = _setup_sweep()
SUBREAPER = SWEEP_OFF is None
needs_proc = pytest.mark.skipif(not HAS_PROC, reason="needs /proc (macOS: #18)")
needs_waitid = pytest.mark.skipif(not hasattr(os, "waitid"), reason="needs os.waitid (#18)")
needs_subreaper = pytest.mark.skipif(not SUBREAPER, reason=f"no sweep: {SWEEP_OFF}")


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

    def close(self) -> None:
        if self.pidfd is not None:
            os.close(self.pidfd)
            self.pidfd = None


def _record(
    pid: int, start: int, *, session: int | None = None, parent: int | None = None
) -> _Pid | None:
    """A handle on ``pid``, only while it is still the process that was looked at."""
    pidfd = None
    if hasattr(os, "pidfd_open"):
        try:
            pidfd = os.pidfd_open(pid)
        except OSError:
            pass
    stat = proc_stat(pid)  # after the pidfd, so both name the same process
    if (
        stat is None
        or stat[2] != start
        or (session is not None and stat[1] != session)
        or (parent is not None and stat[3] != parent)
    ):
        if pidfd is not None:
            os.close(pidfd)
        return None
    return _Pid(pid, start, pidfd)


def _wait_dead(items: list[_Pid]) -> None:
    deadline = time.monotonic() + 5
    for item in items:
        while alive(item.pid, item.start) and time.monotonic() < deadline:
            time.sleep(0.01)


def _ancestors() -> set[int]:
    found: set[int] = set()
    stat = proc_stat(os.getpid())
    while stat is not None and stat[3] > 0 and stat[3] not in found:
        found.add(stat[3])
        stat = proc_stat(stat[3])
    return found


@dataclass
class Tracker:
    """What teardown detects, kills and reports as a leak:

    - every child started through the real gateway that still runs;
    - with ``/proc``: what is left in the session of a ``new_session`` child, and every pid a
      test recorded with ``track_pid``;
    - with ``/proc`` and ``prctl`` (``sweep``): every other live descendant of pytest, including
      one of a child without its own session and one that called ``setsid``, because pytest
      adopts orphans. Anything that is then a child of pytest counts, so a process meant to
      outlive one test must not be started by a wider-scoped fixture.

    Without them (macOS, #18) only direct children are detected.

    The sweep is off (``SWEEP_OFF`` says why) when a child of pytest need not come from a test:
    pytest already had a child at import, it is pid 1, or ``/proc`` cannot be scanned. An
    untracked descendant is then neither detected nor signalled.
    """

    children: list[tuple[Child, int | None]] = field(default_factory=list)  # with start time
    pids: list[_Pid] = field(default_factory=list)
    survivors: set[int] = field(default_factory=set)
    sweep: bool = SUBREAPER
    # Direct children, whose exit status belongs to their own handle.
    direct: set[tuple[int, int]] = field(default_factory=set)

    def track_child(self, child: Child) -> None:
        stat = proc_stat(child.pid)
        self.children.append((child, None if stat is None else stat[2]))
        if stat is not None:
            self.direct.add((child.pid, stat[2]))

    def track_pid(self, pid: int) -> None:
        """Record a descendant while it runs, for example one whose pid a script wrote down.

        ``ValueError`` for a process the test cannot have started: it would be killed.
        """
        if pid <= 1 or pid == os.getpid():
            raise ValueError(f"refusing to track pid {pid}")
        if not HAS_PROC:
            raise RuntimeError("track_pid needs /proc; skip this test without it (#18)")
        stat, own = proc_stat(pid), proc_stat(os.getpid())
        if stat is None:
            return  # already gone
        assert own is not None
        if pid in _ancestors() or stat[2] < own[2]:
            raise ValueError(f"refusing to track pid {pid}: not started by this test run")
        item = _record(pid, stat[2])
        if item is not None:
            self.pids.append(item)

    def expect_survivor(self, pid: int) -> None:
        """A recorded process that is meant to outlive the test body (still killed)."""
        self.survivors.add(pid)

    def _session_members(self, leader: int, start: int) -> list[tuple[int, int]]:
        """``(pid, start time)`` of the live processes in the session ``leader`` started."""
        stat = proc_stat(leader)
        if stat is not None and stat[2] != start:
            return []  # the leader's pid was reused: the session is not ours
        return [
            (pid, other[2])
            for pid, other in _processes()
            if pid != leader and other[0] != "Z" and other[1] == leader and other[2] >= start
        ]

    def _end_session(self, child: Child, start: int) -> list[int]:
        """Kill the leader without reaping it, then its session until a scan finds nothing."""
        leaked: list[int] = []
        if alive(child.pid, start):
            leaked.append(child.pid)
            child.kill()
            deadline = time.monotonic() + 5
            while alive(child.pid, start) and time.monotonic() < deadline:
                time.sleep(0.01)
        for _ in range(_PASSES):
            found = [
                item
                for pid, began in self._session_members(child.pid, start)
                if (item := _record(pid, began, session=child.pid)) is not None
            ]
            if not found:
                break
            for item in found:
                leaked.append(item.pid)
                item.kill()
            _wait_dead(found)
            self.pids.extend(found)
        if child.poll() is None:
            child.wait(5)
        return leaked

    def _sweep(self) -> list[int]:
        """Kill the live children of pytest, and reap the orphans it adopted."""
        leaked: list[int] = []
        me = os.getpid()
        for _ in range(_PASSES):
            found = False
            for pid, (state, _sid, start, parent) in list(_processes()):
                if parent != me:
                    continue
                if state != "Z":
                    item = _record(pid, start, parent=me)
                    if item is None:
                        continue
                    found = True
                    leaked.append(pid)
                    item.kill()
                    _wait_dead([item])
                    item.close()
                if (pid, start) not in self.direct:
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass
            if not found:
                break
        return leaked

    def teardown(self) -> list[int]:
        """Kill every recorded or adopted process still running; return the unexpected ones."""
        leaked: list[int] = []
        for child, start in self.children:
            if child.new_session and start is not None:
                leaked += self._end_session(child, start)
            elif child.poll() is None:
                leaked.append(child.pid)
                child.kill()
                child.wait(5)
        for item in self.pids:
            if alive(item.pid, item.start):
                leaked.append(item.pid)
                item.kill()
        _wait_dead(self.pids)
        for item in self.pids:
            item.close()
        if self.sweep:
            leaked += self._sweep()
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
