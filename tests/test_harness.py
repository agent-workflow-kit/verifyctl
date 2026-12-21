"""The harness itself: isolation and the process tracker."""

import os
import signal
import sys
import time
from pathlib import Path
from typing import NoReturn

import pytest

from tests import proc_util
from tests.git_util import commit_all, git, make_repo
from tests.proc_util import Tracker, alive, needs_proc, needs_subreaper, proc_stat
from verifyctl.gateway import ChildSpec, Stderr, SubprocessGateway


def test_environment_is_private(isolated_env: Path, tmp_path: Path) -> None:
    assert os.environ["HOME"] == str(isolated_env)
    assert isolated_env.is_relative_to(tmp_path)
    assert os.environ["XDG_CONFIG_HOME"].startswith(str(isolated_env))
    assert os.environ["XDG_STATE_HOME"].startswith(str(isolated_env))
    assert [n for n in os.environ if n.startswith("GIT_")] == ["GIT_CONFIG_NOSYSTEM"]


def test_git_sees_only_the_private_config(tmp_path: Path, isolated_env: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    sha = commit_all(repo)
    assert len(sha) == 40
    origins = git(repo, "config", "--list", "--show-origin").decode().splitlines()
    allowed = (f"file:{isolated_env}/.gitconfig\t", "file:.git/config\t")
    assert origins and all(line.startswith(allowed) for line in origins)


def test_tracker_records_gateway_children(tracker: Tracker) -> None:
    done = SubprocessGateway().run((sys.executable, "-c", "pass"), env=os.environ, timeout=60)
    assert done.returncode == 0
    assert len(tracker.children) == 1


@needs_proc
def test_teardown_kills_a_leader_and_what_it_left_in_its_session(tracker: Tracker) -> None:
    # The leader starts a child in a process group of its own, then either stays or exits.
    code = (
        "import subprocess,sys,time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " process_group=0, stdout=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(float(sys.argv[1]))\n"
    )
    for linger in ("60", "0"):
        spec = ChildSpec(
            (sys.executable, "-c", code, linger),
            env=os.environ,
            stderr=Stderr.DEVNULL,
            new_session=True,
        )
        child = SubprocessGateway().start(spec)
        assert child.stdout is not None
        grandchild = int(child.stdout.readline())
        child.stdout.close()
        stat = proc_stat(grandchild)
        assert stat is not None
        if linger == "0":
            assert child.wait(60) == 0  # reaped before teardown
        leaked = tracker.teardown()
        assert grandchild in leaked
        assert (child.pid in leaked) == (linger == "60")
        assert not alive(grandchild, stat[2])


def test_expected_survivor_is_killed_but_not_reported(tracker: Tracker) -> None:
    spec = ChildSpec(
        (sys.executable, "-c", "import time; time.sleep(60)"), env=os.environ, stderr=Stderr.DEVNULL
    )
    child = SubprocessGateway().start(spec)
    tracker.expect_survivor(child.pid)
    assert tracker.teardown() == []
    assert child.poll() is not None
    assert child.stdout is not None
    child.stdout.close()


SLEEP = "import time; time.sleep(60)"


@needs_proc
@needs_subreaper
@pytest.mark.parametrize("setsid", [False, True], ids=["same-session", "setsid"])
def test_teardown_reports_and_kills_an_untracked_descendant(tracker: Tracker, setsid: bool) -> None:
    code = (
        "import subprocess,sys\n"
        f"p = subprocess.Popen([sys.executable, '-c', {SLEEP!r}],"
        f" start_new_session={setsid}, stdout=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
    )
    child = SubprocessGateway().start(
        ChildSpec((sys.executable, "-c", code), env=os.environ, stderr=Stderr.DEVNULL)
    )
    assert child.stdout is not None
    grandchild = int(child.stdout.readline())
    child.stdout.close()
    stat = proc_stat(grandchild)
    assert stat is not None
    try:
        assert child.wait(60) == 0
        assert tracker.teardown() == [grandchild]
        assert proc_stat(grandchild) is None  # killed, and the adopted zombie reaped
    finally:
        if alive(grandchild, stat[2]):
            tracker.track_pid(grandchild)


@needs_proc
def test_teardown_rescans_the_session_after_killing_the_leader(
    tracker: Tracker, tmp_path: Path
) -> None:
    go, out = tmp_path / "go", tmp_path / "pid"
    code = (
        "import os,subprocess,sys,time\n"
        "print(flush=True)\n"
        "while not os.path.exists(sys.argv[1]): time.sleep(0.01)\n"
        f"p = subprocess.Popen([sys.executable, '-c', {SLEEP!r}], stdout=subprocess.DEVNULL)\n"
        "open(sys.argv[2] + '.tmp', 'w').write(str(p.pid))\n"
        "os.rename(sys.argv[2] + '.tmp', sys.argv[2])\n"
        "time.sleep(60)\n"
    )
    spec = ChildSpec(
        (sys.executable, "-c", code, str(go), str(out)),
        env=os.environ,
        stderr=Stderr.DEVNULL,
        new_session=True,
    )
    child = SubprocessGateway().start(spec)
    assert child.stdout is not None
    child.stdout.readline()
    child.stdout.close()
    late: list[tuple[int, int]] = []
    real_kill = child.kill

    def kill_after_a_late_fork() -> None:
        go.touch()
        deadline = time.monotonic() + 30
        while not out.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        pid = int(out.read_text())
        stat = proc_stat(pid)
        assert stat is not None
        late.append((pid, stat[2]))
        real_kill()

    child.kill = kill_after_a_late_fork  # type: ignore[method-assign]
    tracker.sweep = False  # the session rescan alone must find it
    try:
        leaked = tracker.teardown()
        ((pid, start),) = late
        assert leaked == sorted([child.pid, pid])
        assert not alive(pid, start)
    finally:
        tracker.sweep = proc_util.SUBREAPER
        if late and alive(*late[0]):
            tracker.track_pid(late[0][0])


@needs_proc
def test_a_stale_scan_result_is_never_signalled(
    tracker: Tracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    def start(new_session: bool):
        spec = ChildSpec(
            (sys.executable, "-c", SLEEP),
            env=os.environ,
            stderr=Stderr.DEVNULL,
            new_session=new_session,
        )
        return SubprocessGateway().start(spec)

    leader, bystander = start(True), start(False)
    stat = proc_stat(bystander.pid)
    assert stat is not None
    own = Tracker(sweep=False)
    own.track_child(leader)
    signalled: list[int] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda fd, sig: signalled.append(fd), raising=False
    )
    real_kill = os.kill

    def kill(pid: int, sig: int) -> None:
        if pid == leader.pid:
            real_kill(pid, sig)
        else:
            signalled.append(pid)

    monkeypatch.setattr(os, "kill", kill)
    # One entry whose pid was reused since the scan, one that is not in the leader's session.
    stale = [(bystander.pid, stat[2] - 1), (bystander.pid, stat[2])]
    scans = iter([stale])
    monkeypatch.setattr(own, "_session_members", lambda pid, start: next(scans, []))
    assert own.teardown() == [leader.pid]
    assert signalled == []
    assert own.pids == []
    monkeypatch.undo()
    for child in (leader, bystander):
        assert child.stdout is not None
        child.stdout.close()
    tracker.expect_survivor(bystander.pid)


@needs_proc
def test_track_pid_refuses_processes_the_test_did_not_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object) -> None:
        raise AssertionError("signalled")

    # A tracker of its own that is never torn down, and no signal can leave this test.
    monkeypatch.setattr(os, "kill", refuse)
    monkeypatch.setattr(signal, "pidfd_send_signal", refuse, raising=False)
    own = Tracker(sweep=False)
    ancestors = []
    pid = os.getpid()
    while pid > 1:
        stat = proc_stat(pid)
        assert stat is not None
        pid = stat[3]
        ancestors.append(pid)
    for bad in (-1, 0, 1, os.getpid(), os.getppid(), *ancestors):
        with pytest.raises(ValueError):
            own.track_pid(bad)
    me = proc_stat(os.getpid())
    assert me is not None
    older = ("S", 0, me[2] - 1, 1)  # not an ancestor, but running before pytest was
    monkeypatch.setattr(proc_util, "proc_stat", lambda p: older if p == 999999 else proc_stat(p))
    with pytest.raises(ValueError):
        own.track_pid(999999)
    assert own.pids == []


def test_track_pid_fails_loudly_without_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_util, "HAS_PROC", False)
    with pytest.raises(RuntimeError, match="#18"):
        Tracker(sweep=False).track_pid(999999)


def _stat(parent: int, state: str = "S") -> tuple[str, int, int, int]:
    return state, 0, 0, parent


@pytest.mark.parametrize(
    ("pid", "scan", "reason"),
    [
        (50, [(50, _stat(1)), (51, _stat(50))], "already has a child"),
        (50, [(50, _stat(1)), (51, _stat(50, "Z"))], "already has a child"),
        (1, [(1, _stat(0))], "pid 1"),
        (50, [], "/proc"),  # unavailable: nothing to scan
        (50, [(51, _stat(1))], "/proc"),  # does not even show pytest itself
    ],
    ids=["live-child", "zombie-child", "pid-1", "no-proc", "partial-scan"],
)
def test_the_sweep_is_off_when_a_child_of_pytest_need_not_be_from_a_test(
    pid: int, scan: list[tuple[int, tuple[str, int, int, int]]], reason: str
) -> None:
    found = proc_util.sweep_off_reason(pid, lambda: iter(scan))
    assert found is not None and reason in found


def test_the_sweep_is_off_when_the_scan_fails() -> None:
    def scan() -> NoReturn:
        raise PermissionError("/proc")

    found = proc_util.sweep_off_reason(50, scan)
    assert found is not None and "/proc" in found


def test_the_sweep_stays_on_without_children() -> None:
    scan = [(1, _stat(0)), (50, _stat(1)), (51, _stat(1)), (52, _stat(51))]
    assert proc_util.sweep_off_reason(50, lambda: iter(scan)) is None


def test_a_disabled_sweep_signals_nothing_untracked(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object) -> None:
        raise AssertionError("signalled or reaped")

    me = os.getpid()
    with monkeypatch.context() as patched:  # undone before the fixture's own teardown
        patched.setattr(proc_util, "_processes", lambda: iter([(999999, _stat(me))]))
        patched.setattr(proc_util, "_record", refuse)
        patched.setattr(os, "kill", refuse)
        patched.setattr(os, "waitpid", refuse)
        patched.setattr(signal, "pidfd_send_signal", refuse, raising=False)
        assert Tracker(sweep=False).teardown() == []


@needs_proc
def test_importing_with_a_child_already_running_turns_the_sweep_off() -> None:
    # The child ends by itself when its stdin closes, so nothing has to be signalled.
    code = (
        "import subprocess,sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'],"
        " stdin=subprocess.PIPE)\n"
        "from tests import proc_util\n"
        "print(proc_util.SUBREAPER, proc_util.SWEEP_OFF)\n"
        "p.communicate()\n"
    )
    root = Path(__file__).resolve().parent.parent
    done = SubprocessGateway().run(
        (sys.executable, "-c", code), env={**os.environ, "PYTHONPATH": str(root)}, timeout=60
    )
    assert done.returncode == 0
    assert done.stdout.startswith(b"False ") and b"already has a child" in done.stdout
