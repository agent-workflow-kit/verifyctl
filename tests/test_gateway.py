import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.fake_gateway import FakeClock, FakeGateway, FakeResult
from tests.proc_util import Tracker, alive, needs_proc, needs_waitid, proc_stat
from verifyctl import gateway as gateway_module
from verifyctl.gateway import ChildSpec, Stderr, SubprocessGateway, SystemClock, signal_handlers


def py(code: str, *args: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code, *args)


def test_run_captures_streams_and_status(tmp_path: Path) -> None:
    code = "import os,sys; print(os.getcwd()); sys.stderr.write(os.environ['X']); sys.exit(3)"
    done = SubprocessGateway().run(py(code), env={"X": "é"}, cwd=str(tmp_path), timeout=60)
    assert done.returncode == 3
    assert done.stdout.decode().strip() == str(tmp_path.resolve())
    assert done.stderr == "é".encode()


def test_stdin_is_devnull_and_argv_is_not_a_shell_line() -> None:
    code = "import sys; print(repr(sys.stdin.read()), sys.argv[1])"
    done = SubprocessGateway().run(py(code, "$(id); *"), env=os.environ, timeout=60)
    assert done.stdout == b"'' $(id); *\n"


def test_run_timeout_kills_the_child() -> None:
    with pytest.raises(TimeoutError):
        SubprocessGateway().run(py("import time; time.sleep(60)"), env=os.environ, timeout=0.2)
    # The tracker fixture fails this test if the child is still running.


def test_a_program_that_cannot_start_is_an_oserror(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        SubprocessGateway().run((str(tmp_path / "missing"),), env={}, timeout=5)


@pytest.mark.parametrize("argv", ["ls -l", (), ("",), ("a", "b\0c"), ("a", 1)])
def test_invalid_argv_is_refused(argv: object) -> None:
    with pytest.raises(ValueError):
        ChildSpec(argv, env={})  # pyright: ignore[reportArgumentType]


def test_spec_repr_hides_the_environment() -> None:
    assert "hunter2" not in repr(ChildSpec(("a",), env={"TOKEN": "hunter2"}))


@pytest.fixture
def ignored_sigchld() -> Iterator[None]:
    """The disposition a parent can leave behind: the kernel then reaps children itself."""
    previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    yield
    signal.signal(signal.SIGCHLD, previous)


@pytest.mark.usefixtures("ignored_sigchld")
def test_run_reports_the_status_when_sigchld_was_ignored() -> None:
    done = SubprocessGateway().run(py("raise SystemExit(3)"), env=os.environ, timeout=60)
    assert done.returncode == 3


@pytest.mark.usefixtures("ignored_sigchld")
def test_start_reports_the_status_when_sigchld_was_ignored() -> None:
    spec = ChildSpec(py("raise SystemExit(3)"), env=os.environ, stderr=Stderr.DEVNULL)
    child = SubprocessGateway().start(spec)
    assert child.wait(60) == 3
    assert child.stdout is not None
    child.stdout.close()


@pytest.mark.usefixtures("ignored_sigchld")
def test_nothing_is_spawned_off_the_main_thread_while_sigchld_is_ignored(tracker: Tracker) -> None:
    errors: list[BaseException] = []

    def attempt() -> None:
        try:
            SubprocessGateway().run(py("pass"), env=os.environ, timeout=60)
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=attempt)
    thread.start()
    thread.join(60)
    assert [type(e) for e in errors] == [OSError]
    assert tracker.children == []


@needs_proc
def test_run_returns_the_status_of_an_exited_child_whose_grandchild_holds_the_pipe(
    tracker: Tracker,
) -> None:
    code = (
        "import subprocess,sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(p.pid, flush=True)\n"
        "sys.stderr.write('err')\n"
        "sys.exit(3)\n"
    )
    done = SubprocessGateway().run(py(code), env=os.environ, timeout=3)
    grandchild = int(done.stdout)
    # Not killed by run(), by design: this test ends it through the harness.
    tracker.track_pid(grandchild)
    tracker.expect_survivor(grandchild)
    assert (done.returncode, done.stderr) == (3, b"err")


@needs_proc
@needs_waitid
def test_kill_does_not_reap_so_the_group_can_still_be_signalled(tracker: Tracker) -> None:
    code = (
        "import subprocess,sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdout=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
    )
    spec = ChildSpec(py(code), env=os.environ, stderr=Stderr.DEVNULL, new_session=True)
    child = SubprocessGateway().start(spec)
    assert child.stdout is not None
    left = int(child.stdout.readline())
    child.stdout.close()
    tracker.track_pid(left)
    stat = proc_stat(left)
    assert stat is not None
    assert child.wait_exited(30)
    child.kill()
    child.signal_group(signal.SIGKILL)
    deadline = time.monotonic() + 10
    while alive(left, stat[2]) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not alive(left, stat[2])
    assert child.wait(30) == 0


def test_fake_kill_does_not_reap_either() -> None:
    fake = FakeGateway()
    child = fake.start(ChildSpec(("x",), env={}, new_session=True))
    assert child.wait_exited(0)
    child.kill()
    child.signal_group(signal.SIGKILL)
    assert child.wait() == 0
    child.signal_group(signal.SIGTERM)  # reaped: a no-op
    assert child.signals == [signal.SIGKILL]
    assert child.stdout is not None
    child.stdout.close()


@pytest.mark.parametrize(
    ("env", "cwd"),
    [
        ({"A\0": "v"}, None),
        ({"A": "v\0"}, None),
        ({"A=B": "v"}, None),
        ({"": "v"}, None),
        ({}, "/tmp\0x"),
    ],
)
def test_invalid_env_or_cwd_is_refused_by_both_gateways(
    env: dict[str, str], cwd: str | None
) -> None:
    for gateway in (FakeGateway(), SubprocessGateway()):
        with pytest.raises(ValueError):
            gateway.run(("true",), env=env, cwd=cwd, timeout=5)


@needs_waitid
def test_new_session_child_is_signalled_as_a_group_until_reaped() -> None:
    spec = ChildSpec(
        py("import os,time; print(os.getsid(0), flush=True); time.sleep(60)"),
        env=os.environ,
        stderr=Stderr.STDOUT,
        new_session=True,
    )
    child = SubprocessGateway().start(spec)
    assert child.stdout is not None
    assert int(child.stdout.readline()) == child.pid
    assert not child.wait_exited(0.05)
    with pytest.raises(TimeoutError):
        child.wait(0.05)
    child.signal_group(signal.SIGTERM)
    assert child.wait_exited(30)
    child.signal_group(signal.SIGKILL)  # exited but unreaped: still allowed
    assert child.wait(30) == -signal.SIGTERM
    child.signal_group(signal.SIGKILL)  # reaped: a no-op
    child.stdout.close()


def test_signal_group_refuses_a_child_without_its_own_group() -> None:
    child = SubprocessGateway().start(ChildSpec(py("pass"), env=os.environ, stderr=Stderr.DEVNULL))
    with pytest.raises(ValueError):
        child.signal_group(signal.SIGKILL)
    child.wait(60)
    assert child.stdout is not None
    child.stdout.close()


@needs_proc
@needs_waitid
def test_only_groups_other_than_the_callers_are_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever the scan says: never group 0 or 1, never the caller's own."""
    spec = ChildSpec(py("pass"), env=os.environ, stderr=Stderr.DEVNULL, new_session=True)
    child = SubprocessGateway().start(spec)
    assert child.wait_exited(30)
    sent: list[int] = []
    found = {0, 1, -5, os.getpgrp(), 999_999_999}
    with monkeypatch.context() as patched:
        patched.setattr(os, "killpg", lambda group, sig: sent.append(group))
        patched.setattr(gateway_module, "_session_groups", lambda session: set(found))
        child.signal_group(signal.SIGKILL)
    assert sent == sorted({child.pid, 999_999_999})
    child.wait(30)
    assert child.stdout is not None
    child.stdout.close()


@needs_proc
@needs_waitid
def test_a_process_whose_main_thread_exited_still_runs() -> None:
    code = (
        "import ctypes,threading,time\n"
        "threading.Thread(target=time.sleep, args=(30,)).start()\n"
        "ctypes.CDLL(None).pthread_exit(None)\n"
    )
    spec = ChildSpec(py(code), env=os.environ, stderr=Stderr.DEVNULL, new_session=True)
    child = SubprocessGateway().start(spec)
    try:
        deadline = time.monotonic() + 20
        while (stat := proc_stat(child.pid)) is not None and stat[0] != "Z":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert not child.wait_exited(0)
        assert child.group_alive()
    finally:
        child.signal_group(signal.SIGKILL)
        child.kill()
        child.wait(30)
        assert child.stdout is not None
        child.stdout.close()


@needs_waitid
@pytest.mark.skipif(sys.platform != "linux", reason="needs PR_SET_PDEATHSIG")
def test_sigterm_before_exec_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The forked child still has the caller's handlers until exec."""
    real = gateway_module._parent_death_hook  # pyright: ignore[reportPrivateUsage]

    def hook() -> Callable[[], None]:
        arm = real()
        assert arm is not None

        def armed_then_told_to_end() -> None:
            arm()
            os.kill(os.getpid(), signal.SIGTERM)

        return armed_then_told_to_end

    monkeypatch.setattr(gateway_module, "_parent_death_hook", hook)
    spec = ChildSpec(py("pass"), env=os.environ, stderr=Stderr.DEVNULL, die_with_parent=True)
    with signal_handlers([signal.SIGTERM], lambda number: None):
        child = SubprocessGateway().start(spec)
    assert child.wait(30) == -signal.SIGTERM
    assert child.stdout is not None
    child.stdout.close()


@pytest.mark.skipif(sys.platform != "linux", reason="needs PR_SET_PDEATHSIG")
def test_an_ignored_sighup_stays_ignored_in_the_child() -> None:
    code = "import signal; print(signal.getsignal(signal.SIGHUP) is signal.SIG_IGN)"
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        spec = ChildSpec(py(code), env=os.environ, die_with_parent=True)
        done = SubprocessGateway().start(spec).communicate(30)
    finally:
        signal.signal(signal.SIGHUP, previous)
    assert done.stdout == b"True\n"


def test_signal_handlers_are_called_then_restored() -> None:
    before = signal.getsignal(signal.SIGUSR1)
    seen: list[int] = []
    with signal_handlers([signal.SIGUSR1], seen.append):
        signal.raise_signal(signal.SIGUSR1)
    assert seen == [signal.SIGUSR1]
    assert signal.getsignal(signal.SIGUSR1) == before


def test_system_clock_is_aware_utc() -> None:
    offset = SystemClock().now().utcoffset()
    assert offset is not None and offset.total_seconds() == 0


def test_fakes_record_and_script() -> None:
    fake = FakeGateway(lambda spec: FakeResult(stdout=b"out", returncode=1))
    done = fake.run(("git", "version"), env={}, timeout=1)
    assert (done.returncode, done.stdout, fake.calls[0].argv) == (1, b"out", ("git", "version"))
    fake.script = lambda spec: FakeResult(running=True)
    with pytest.raises(TimeoutError):
        fake.run(("x",), env={}, timeout=1)
    clock = FakeClock()
    start = clock.now()
    clock.advance(2)
    assert (clock.monotonic(), (clock.now() - start).total_seconds()) == (2, 2)
