import os
import signal
import sys
from pathlib import Path

import pytest

from tests.fake_gateway import FakeClock, FakeGateway, FakeResult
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
