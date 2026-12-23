"""The step runner (interface.md, Step execution and Step environment).

Every process a step starts here announces its pid and start time on the shared pipe, and the
test records it in the tracker while it runs. All of them sleep for a bounded time only.
"""

import os
import signal
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest

from tests.fake_gateway import FakeGateway, FakeResult
from tests.proc_util import Tracker, alive, needs_proc, needs_subreaper, needs_waitid, proc_stat
from verifyctl import gateway as gateway_module
from verifyctl.gateway import ChildSpec, Stderr, SubprocessGateway, SystemClock
from verifyctl.runner import (
    Interrupts,
    Step,
    StepCause,
    StepContext,
    StepProcess,
    StepResult,
    StepRunner,
    StepStatus,
    step_environment,
)

pytestmark = [needs_proc, needs_waitid]

GRACE = 0.5

# What every scripted process starts with.
ANNOUNCE = """\
import os, signal, subprocess, sys, time
def announce(tag='proc'):
    with open('/proc/self/stat', 'rb') as f:
        start = f.read().rsplit(b')', 1)[1].split()[19].decode()
    os.write(1, f'{tag} {os.getpid()} {start}\\n'.encode())
def spawn(code, **kw):
    return subprocess.Popen([sys.executable, '-S', '-c', code], **kw)
"""
SLEEPER = ANNOUNCE + "announce()\ntime.sleep(60)\n"
STUBBORN = ANNOUNCE + "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nannounce()\ntime.sleep(60)\n"


def py(code: str, *args: str) -> tuple[str, ...]:
    return (sys.executable, "-S", "-c", code, *args)


class Output:
    """The sink: collects the output and records each announced process."""

    def __init__(self, tracker: Tracker) -> None:
        self.tracker = tracker
        self.data = bytearray()
        self.procs: list[tuple[str, int, int]] = []  # tag, pid, start time
        self.hooks: list[Callable[[], None]] = []
        self._seen = 0

    def __call__(self, chunk: bytes) -> None:
        self.data += chunk
        while (end := self.data.find(b"\n", self._seen)) >= 0:
            words = bytes(self.data[self._seen : end]).split()
            self._seen = end + 1
            if len(words) == 3 and words[1].isdigit():
                tag, pid, start = words[0].decode(), int(words[1]), int(words[2])
                self.procs.append((tag, pid, start))
                self.tracker.track_pid(pid)
        for hook in self.hooks:
            hook()

    def running(self) -> list[tuple[str, int, int]]:
        return [p for p in self.procs if alive(p[1], p[2])]

    def on(self, tag: str, count: int, action: Callable[[], None]) -> None:
        """Do ``action`` once, when ``count`` processes have announced ``tag``."""
        done = []

        def hook() -> None:
            if not done and sum(p[0] == tag for p in self.procs) >= count:
                done.append(True)
                action()

        self.hooks.append(hook)


class Observer:
    def __init__(self) -> None:
        self.events: list[object] = []

    def started(self, process: StepProcess) -> None:
        self.events.append(process)

    def stopped(self) -> None:
        self.events.append("stopped")


def send(signum: int) -> Callable[[], None]:
    def action() -> None:
        # Without the handler the signal would end pytest itself.
        assert signal.getsignal(signum) not in (signal.SIG_DFL, signal.default_int_handler)
        signal.raise_signal(signum)

    return action


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    return path


@pytest.fixture
def output(tracker: Tracker) -> Output:
    return Output(tracker)


@pytest.fixture
def interrupts() -> Iterator[Interrupts]:
    with Interrupts() as found:
        yield found


def context(tree: Path, **changes: object) -> StepContext:
    values: dict[str, object] = {
        "tree": str(tree),
        "run_id": "20260101T000000Z-aaaaaa",
        "tier": "lite",
        "base_commit": "a" * 40,
        "changed_files": str(tree / "changed"),
        "packages": ("core", "api"),
    }
    values.update(changes)
    return StepContext(**values)  # pyright: ignore[reportArgumentType]


def make_runner(
    interrupts: Interrupts,
    env: dict[str, str] | None = None,
    *,
    drain_s: float = 5.0,
    kill_grace: float = GRACE,
) -> StepRunner:
    return StepRunner(
        SubprocessGateway(),
        SystemClock(),
        interrupts,
        env=dict(os.environ) if env is None else env,
        kill_grace=kill_grace,
        drain_s=drain_s,
    )


def step(argv: Sequence[str], *, timeout: float = 60, directory: str = ".") -> Step:
    return Step(name="step-1", argv=tuple(argv), timeout_s=timeout, dir=directory)


# --- results ---


@pytest.mark.parametrize(
    ("code", "status", "exit_code", "signum"),
    [
        ("pass", StepStatus.PASS, 0, None),
        ("raise SystemExit(3)", StepStatus.FAIL, 3, None),
        ("import os; os.kill(os.getpid(), 9)", StepStatus.FAIL, None, 9),
    ],
)
def test_the_status_follows_the_exit(
    tree: Path,
    interrupts: Interrupts,
    code: str,
    status: StepStatus,
    exit_code: int | None,
    signum: int | None,
) -> None:
    result = make_runner(interrupts).run(step(py(code)), context(tree))
    assert (result.status, result.exit_code, result.signal) == (status, exit_code, signum)
    assert result.cause is None  # a plain exit has no cause beyond its status
    assert result.duration_s is not None and result.duration_s >= 0


def test_streams_are_joined_stdin_is_empty_and_argv_is_not_a_shell_line(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    code = (
        "import os,sys\n"
        "os.write(1, repr(sys.stdin.read()).encode())\n"
        "os.write(2, sys.argv[1].encode() + bytes([0, 255]))\n"
    )
    hostile = "$(id); * é"
    result = make_runner(interrupts).run(step(py(code, hostile)), context(tree), output)
    assert result.status is StepStatus.PASS
    assert bytes(output.data) == b"''" + hostile.encode() + bytes([0, 255])


def test_large_output_arrives_whole(tree: Path, interrupts: Interrupts, output: Output) -> None:
    code = "import os; [os.write(1, b'x' * 65536) for _ in range(48)]; os.write(1, b'END')"
    result = make_runner(interrupts).run(step(py(code)), context(tree), output)
    assert result.status is StepStatus.PASS
    assert len(output.data) == 48 * 65536 + 3 and output.data.endswith(b"END")


def test_the_step_has_its_own_session_and_the_observer_learns_it(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    observer = Observer()
    code = "import os; print(os.getpid(), os.getsid(0), os.getpgrp())"
    make_runner(interrupts).run(step(py(code)), context(tree), output, observer)
    pid, sid, group = (int(word) for word in output.data.split())
    assert pid == sid == group != os.getpgrp()
    process = observer.events[0]
    assert isinstance(process, StepProcess)
    assert process.session_id == pid
    assert process.start_time is not None and process.start_time > 0
    assert observer.events[1:] == ["stopped"]


@pytest.mark.usefixtures("interrupts")
def test_the_status_survives_an_ignored_sigchld(tree: Path, interrupts: Interrupts) -> None:
    previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        result = make_runner(interrupts).run(step(py("raise SystemExit(3)")), context(tree))
    finally:
        signal.signal(signal.SIGCHLD, previous)
    assert (result.status, result.exit_code) == (StepStatus.FAIL, 3)


# --- timeout and leftovers ---


def test_a_hung_step_times_out_and_its_tree_is_gone(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    middle = ANNOUNCE + f"spawn({SLEEPER!r})\nannounce()\ntime.sleep(60)\n"
    code = ANNOUNCE + f"spawn({middle!r})\nannounce()\ntime.sleep(60)\n"
    observer = Observer()
    result = make_runner(interrupts).run(step(py(code), timeout=3), context(tree), output, observer)
    assert (result.status, result.signal) == (StepStatus.TIMEOUT, signal.SIGTERM)
    assert result.cause is None
    assert len(output.procs) == 3 and output.running() == []
    assert observer.events[-1] == "stopped"


def test_a_step_that_ignores_sigterm_is_killed_after_the_grace(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    code = ANNOUNCE + (
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"spawn({STUBBORN!r})\nannounce()\ntime.sleep(60)\n"
    )
    began = time.monotonic()
    # A long drain: only the SIGKILL right after the grace ends this in time.
    runner = make_runner(interrupts, drain_s=45)
    result = runner.run(step(py(code), timeout=2), context(tree), output)
    assert (result.status, result.signal) == (StepStatus.TIMEOUT, signal.SIGKILL)
    assert 2 + GRACE <= time.monotonic() - began < 30
    assert len(output.procs) == 2 and output.running() == []


def test_a_timeout_is_a_timeout_whatever_the_step_exits_with(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    code = ANNOUNCE + (
        "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\nannounce()\ntime.sleep(60)\n"
    )
    result = make_runner(interrupts).run(step(py(code), timeout=2), context(tree), output)
    assert (result.status, result.exit_code) == (StepStatus.TIMEOUT, 0)


def test_a_step_that_floods_its_output_still_times_out(tree: Path, interrupts: Interrupts) -> None:
    code = "import os,time\nfor _ in range(30000): os.write(1, b'y' * 4096); time.sleep(0.002)\n"
    result = make_runner(interrupts).run(step(py(code), timeout=1), context(tree))
    assert result.status is StepStatus.TIMEOUT


@pytest.mark.parametrize(
    ("child", "keeps_pipe"),
    [(SLEEPER, True), (STUBBORN, True), (SLEEPER, False)],
    ids=["holds-the-pipe", "ignores-sigterm", "closed-the-pipe"],
)
def test_a_background_child_left_by_a_finished_step_is_stopped(
    tree: Path, interrupts: Interrupts, output: Output, child: str, keeps_pipe: bool
) -> None:
    if not keeps_pipe:
        # It reports through a file, since it has no pipe.
        child = child.replace("announce()\n", "announce()\nos.close(1); os.close(2)\n")
    code = ANNOUNCE + f"spawn({child!r})\ntime.sleep(1.5)\nannounce('leader')\n"
    began = time.monotonic()
    result = make_runner(interrupts, drain_s=45).run(step(py(code)), context(tree), output)
    assert result.status is StepStatus.PASS
    assert [p[0] for p in output.procs] == ["proc", "leader"]
    assert output.running() == []
    assert time.monotonic() - began < 30


@needs_subreaper
def test_a_setsid_escapee_survives_and_the_drain_gives_up(
    tree: Path, interrupts: Interrupts, output: Output, tracker: Tracker
) -> None:
    """The documented limit: it left the group, so it is not signalled; reading stops."""
    escapee = ANNOUNCE + "os.setsid()\nannounce('escaped')\ntime.sleep(60)\n"
    code = ANNOUNCE + f"spawn({escapee!r})\ntime.sleep(1.5)\n"
    output.on("escaped", 1, lambda: tracker.expect_survivor(output.procs[0][1]))
    began = time.monotonic()
    result = make_runner(interrupts, drain_s=1).run(step(py(code)), context(tree), output)
    took = time.monotonic() - began
    assert result.status is StepStatus.PASS
    assert [p[0] for p in output.running()] == ["escaped"]
    assert 1.5 + GRACE + 1 <= took < 30


def test_no_process_outside_the_step_group_is_signalled(tree: Path, interrupts: Interrupts) -> None:
    bystander = SubprocessGateway().start(
        ChildSpec(py("import time; time.sleep(60)"), env=os.environ, stderr=Stderr.DEVNULL)
    )
    try:
        make_runner(interrupts).run(step(py(SLEEPER), timeout=0.5), context(tree))
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(10)
        assert bystander.stdout is not None
        bystander.stdout.close()


def test_a_child_reaped_elsewhere_is_never_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    child = SubprocessGateway().start(
        ChildSpec(py("pass"), env=os.environ, stderr=Stderr.DEVNULL, new_session=True)
    )
    os.waitpid(child.pid, 0)  # its pid and group id are free for anyone now
    sent: list[int] = []
    monkeypatch.setattr(os, "killpg", lambda group, sig: sent.append(group))
    child.signal_group(signal.SIGKILL)
    assert sent == [] and child.lost and not child.group_alive()
    assert child.stdout is not None
    child.stdout.close()


def test_a_failing_sink_still_stops_the_step(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    def fail() -> None:
        raise RuntimeError("disk full")

    output.on("proc", 1, fail)
    observer = Observer()
    with pytest.raises(RuntimeError, match="disk full"):
        make_runner(interrupts).run(step(py(SLEEPER)), context(tree), output, observer)
    assert output.running() == []
    assert observer.events[-1] == "stopped"


def run_fake(
    interrupts: Interrupts, tree: Path, result: FakeResult
) -> tuple[StepResult, list[object], list[int]]:
    """Run one step on the fake gateway; its result, what was observed and what was sent."""
    gateway = FakeGateway(lambda spec: result)
    runner = StepRunner(gateway, SystemClock(), interrupts, env=dict(os.environ), kill_grace=0.05)
    observer = Observer()
    found = runner.run(step(py("pass")), context(tree), observer=observer)
    return found, observer.events, gateway.children[0].signals


@pytest.mark.parametrize(
    ("code", "status"), [(0, StepStatus.ERROR), (3, StepStatus.FAIL)], ids=["pass", "fail"]
)
def test_a_step_that_cannot_be_stopped_is_not_a_pass(
    tree: Path, interrupts: Interrupts, code: int, status: StepStatus
) -> None:
    scripted = FakeResult(returncode=code, leftovers=True, stopped_by=())
    result, events, sent = run_fake(interrupts, tree, scripted)
    assert (result.status, result.exit_code) == (status, code)
    assert result.error == "processes of the step could not be stopped"
    assert result.cause is StepCause.NOT_STOPPED  # also when the status is fail
    assert result.left_behind  # the run must not go on to another step
    assert "stopped" not in events
    # SIGKILL again for as long as something is left.
    assert sent[0] == signal.SIGTERM and sent[1:].count(signal.SIGKILL) == len(sent) - 1 > 10


def test_a_blind_first_process_that_survives_sigkill_is_not_stopped(
    tree: Path, interrupts: Interrupts
) -> None:
    """Without /proc the leftovers cannot be seen, but a first process that did not exit is
    known not to be stopped (D34: cause is never null on an error)."""
    scripted = FakeResult(running=True, unkillable=True, blind=True)
    gateway = FakeGateway(lambda spec: scripted)
    runner = StepRunner(gateway, SystemClock(), interrupts, env=dict(os.environ), kill_grace=0.05)
    result = runner.run(step(py("pass"), timeout=0.05), context(tree))
    assert result.status is StepStatus.TIMEOUT
    assert result.left_behind
    assert result.cause is StepCause.NOT_STOPPED


def test_leftovers_that_end_on_sigterm_leave_a_pass(tree: Path, interrupts: Interrupts) -> None:
    scripted = FakeResult(leftovers=True, stopped_by=(signal.SIGTERM,))
    result, events, sent = run_fake(interrupts, tree, scripted)
    assert (result.status, result.error, result.cause) == (StepStatus.PASS, None, None)
    assert not result.left_behind
    assert events[-1] == "stopped"
    assert sent == [signal.SIGTERM, signal.SIGKILL, signal.SIGKILL]


def test_without_proc_only_the_group_is_known(
    tree: Path, interrupts: Interrupts, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As on macOS (#18): whether it was stopped cannot be told, so the exit status stands."""
    monkeypatch.setattr(gateway_module, "_session_groups", lambda session: None)
    observer = Observer()
    result = make_runner(interrupts).run(step(py("pass")), context(tree), observer=observer)
    assert (result.status, result.error) == (StepStatus.PASS, None)
    assert "stopped" not in observer.events


def test_a_lost_first_process_is_not_reported_stopped(
    tree: Path,
    interrupts: Interrupts,
    output: Output,
    tracker: Tracker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left = ANNOUNCE + "announce('left')\nos.close(1); os.close(2)\ntime.sleep(60)\n"
    code = ANNOUNCE + f"spawn({left!r})\nraise SystemExit(3)\n"
    sent: list[int] = []
    monkeypatch.setattr(os, "killpg", lambda group, sig: sent.append(group))

    class Reaps(Observer):
        def started(self, process: StepProcess) -> None:
            os.waitpid(process.session_id, 0)
            super().started(process)

    observer = Reaps()
    result = make_runner(interrupts).run(step(py(code)), context(tree), output, observer)
    assert (result.status, result.exit_code, result.signal) == (StepStatus.ERROR, None, None)
    assert result.cause is StepCause.NOT_STOPPED  # the leftovers win over the lost status
    assert "stopped" not in observer.events
    assert sent == []
    [(_, pid, _)] = output.running()
    tracker.expect_survivor(pid)  # killed by the harness through its recorded handle


# --- other process groups in the step's session ---

MOVED = ANNOUNCE + "os.setpgid(0, 0)\nannounce('moved')\ntime.sleep(60)\n"


@pytest.mark.parametrize(
    ("rest", "timeout", "status"),
    [("", 60, StepStatus.PASS), ("time.sleep(60)\n", 3, StepStatus.TIMEOUT)],
    ids=["leftover", "timeout"],
)
def test_a_process_group_made_inside_the_step_is_stopped(
    tree: Path,
    interrupts: Interrupts,
    output: Output,
    rest: str,
    timeout: float,
    status: StepStatus,
) -> None:
    code = ANNOUNCE + f"spawn({MOVED!r})\ntime.sleep(1.5)\nannounce('leader')\n" + rest
    observer = Observer()
    result = make_runner(interrupts).run(
        step(py(code), timeout=timeout), context(tree), output, observer
    )
    assert result.status is status
    assert [p[0] for p in output.procs] == ["moved", "leader"]
    assert output.running() == []
    assert observer.events[-1] == "stopped"


def test_only_groups_of_the_step_session_are_signalled(
    tree: Path, interrupts: Interrupts, output: Output, monkeypatch: pytest.MonkeyPatch
) -> None:
    bystander = SubprocessGateway().start(
        ChildSpec(
            py("import time; time.sleep(60)"),
            env=os.environ,
            stderr=Stderr.DEVNULL,
            new_session=True,
        )
    )
    sent: set[int] = set()
    real = os.killpg

    def killpg(group: int, sig: int) -> None:
        sent.add(group)
        real(group, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    code = ANNOUNCE + f"spawn({MOVED!r})\ntime.sleep(1.5)\nannounce('leader')\n"
    observer = Observer()
    try:
        make_runner(interrupts).run(step(py(code)), context(tree), output, observer)
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait(10)
        assert bystander.stdout is not None
        bystander.stdout.close()
    process = observer.events[0]
    assert isinstance(process, StepProcess)
    moved = next(p[1] for p in output.procs if p[0] == "moved")
    assert sent == {process.session_id, moved}


# --- signals ---


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_stops_the_step_and_the_rest_do_not_run(
    tree: Path, interrupts: Interrupts, output: Output, signum: int
) -> None:
    code = ANNOUNCE + f"spawn({SLEEPER!r})\nannounce()\ntime.sleep(60)\n"
    output.on("proc", 2, send(signum))
    runner = make_runner(interrupts)
    result = runner.run(step(py(code)), context(tree), output)
    assert (result.status, result.signal) == (StepStatus.INTERRUPTED, signal.SIGTERM)
    assert interrupts.count == 1
    assert output.running() == []
    after = runner.run(step(py(code)), context(tree), output)
    assert after == StepResult(StepStatus.NOT_RUN)
    assert len(output.procs) == 2


def test_a_signal_counts_before_an_exit_seen_with_it(tree: Path, interrupts: Interrupts) -> None:
    class ExitedThenSignalled(Observer):
        def started(self, process: StepProcess) -> None:
            flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
            deadline = time.monotonic() + 30
            while os.waitid(os.P_PID, process.session_id, flags) is None:
                assert time.monotonic() < deadline
                time.sleep(0.005)
            send(signal.SIGINT)()

    observer = ExitedThenSignalled()
    result = make_runner(interrupts).run(step(py("pass")), context(tree), observer=observer)
    assert result.status is StepStatus.INTERRUPTED


def test_a_second_signal_kills_at_once(tree: Path, interrupts: Interrupts, output: Output) -> None:
    code = ANNOUNCE + (
        "signal.signal(signal.SIGTERM, lambda *a: announce('term'))\n"
        "announce()\ntime.sleep(60)\ntime.sleep(60)\n"
    )
    output.on("proc", 1, send(signal.SIGINT))
    output.on("term", 1, send(signal.SIGINT))
    began = time.monotonic()
    result = make_runner(interrupts, kill_grace=45).run(step(py(code)), context(tree), output)
    assert (result.status, result.signal) == (StepStatus.INTERRUPTED, signal.SIGKILL)
    assert time.monotonic() - began < 30
    assert output.running() == []


@needs_subreaper
def test_a_second_signal_does_not_wait_for_an_escapee(
    tree: Path, interrupts: Interrupts, output: Output, tracker: Tracker
) -> None:
    escapee = ANNOUNCE + "os.setsid()\nannounce('escaped')\ntime.sleep(60)\n"
    code = ANNOUNCE + f"spawn({escapee!r})\nannounce()\ntime.sleep(60)\n"

    def twice() -> None:
        tracker.expect_survivor(next(p[1] for p in output.procs if p[0] == "escaped"))
        send(signal.SIGINT)()
        send(signal.SIGTERM)()

    output.on("escaped", 1, twice)
    began = time.monotonic()
    result = make_runner(interrupts, drain_s=45).run(step(py(code)), context(tree), output)
    assert result.status is StepStatus.INTERRUPTED
    assert time.monotonic() - began < 30


def test_an_ignored_sighup_stays_ignored_and_handlers_are_restored() -> None:
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    term = signal.getsignal(signal.SIGTERM)
    try:
        with Interrupts() as found:
            signal.raise_signal(signal.SIGHUP)
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
            assert found.count == 0
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) == term
    finally:
        signal.signal(signal.SIGHUP, previous)


@needs_subreaper
def test_the_step_is_terminated_when_the_tool_is_killed(tree: Path, tracker: Tracker) -> None:
    """PR_SET_PDEATHSIG: SIGKILL of the tool cannot be handled, the kernel signals the step."""
    driver = (
        "import os, sys\n"
        "from verifyctl.gateway import SubprocessGateway, SystemClock\n"
        "from verifyctl.runner import Interrupts, Step, StepContext, StepRunner\n"
        "with Interrupts() as interrupts:\n"
        "    runner = StepRunner(SubprocessGateway(), SystemClock(), interrupts,\n"
        "                        env=dict(os.environ), kill_grace=1)\n"
        "    step = Step('s', (sys.executable, '-S', '-c', sys.argv[1]), 60)\n"
        "    context = StepContext(sys.argv[2], 'r', 'lite', '', 'c', ())\n"
        "    runner.run(step, context, lambda data: os.write(1, data))\n"
    )
    tool = SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-c", driver, SLEEPER, str(tree)),
            env=os.environ,
            stderr=Stderr.STDOUT,
            new_session=True,
        )
    )
    assert tool.stdout is not None
    line = tool.stdout.readline()
    words = line.split()
    assert words[0] == b"proc", line + tool.stdout.read()
    pid, start = int(words[1]), int(words[2])
    tracker.track_pid(pid)
    assert alive(pid, start)
    tool.kill()
    tool.wait(10)
    deadline = time.monotonic() + 10
    while alive(pid, start) and time.monotonic() < deadline:
        time.sleep(0.01)
    tool.stdout.close()
    assert not alive(pid, start), proc_stat(pid)


# --- commands, directories and PATH ---


def script(path: Path, body: str = "echo ran", mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="ascii")
    path.chmod(mode)
    return path


@pytest.mark.parametrize(
    "argv",
    [
        ("verifyctl-no-such-command",),
        ("./missing",),
        ("./plain",),
        ("./no-shebang",),
        ("..",),
        ("bad\0name",),
        ("true", "a\0b"),
        ("true", "\ud800"),
        ("x" * 5000,),
    ],
    ids=[
        "unknown",
        "missing",
        "not-executable",
        "no-shebang",
        "dots",
        "nul",
        "nul-arg",
        "surrogate",
        "long",
    ],
)
def test_a_command_that_cannot_start_is_an_error(
    tree: Path, interrupts: Interrupts, argv: tuple[str, ...]
) -> None:
    script(tree / "plain", mode=0o644)
    (tree / "no-shebang").write_text("echo ran\n", encoding="ascii")
    (tree / "no-shebang").chmod(0o755)
    observer = Observer()
    result = make_runner(interrupts).run(step(argv), context(tree), observer=observer)
    assert (result.status, result.exit_code, result.signal) == (StepStatus.ERROR, None, None)
    assert result.error
    assert result.cause is StepCause.NOT_STARTED
    assert observer.events == []


def test_a_name_with_a_slash_is_resolved_from_the_step_dir(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    script(tree / "sub" / "tool", "echo $0; pwd")
    result = make_runner(interrupts).run(step(("./tool",), directory="sub"), context(tree), output)
    assert result.status is StepStatus.PASS
    assert output.data.decode().splitlines()[1] == str((tree / "sub").resolve())


def test_relative_and_empty_path_entries_are_dropped(
    tree: Path, tmp_path: Path, interrupts: Interrupts, output: Output
) -> None:
    script(tree / "tool", "echo planted")
    script(tree / "bin" / "tool", "echo planted")
    good = tmp_path / "good"
    script(good / "tool", 'echo "$PATH"')
    env = {"PATH": f":.:bin:{good}::relative"}
    result = make_runner(interrupts, env).run(step(("tool",)), context(tree), output)
    assert result.status is StepStatus.PASS
    assert output.data.decode() == f"{good}\n"


@pytest.mark.parametrize("path", [None, "", ".", "::"])
def test_without_a_usable_path_a_bare_name_is_not_found(
    tree: Path, interrupts: Interrupts, path: str | None
) -> None:
    script(tree / "tool")
    env = {} if path is None else {"PATH": path}
    result = make_runner(interrupts, env).run(step(("tool",)), context(tree))
    assert result.status is StepStatus.ERROR
    assert "PATH" not in step_environment(env, [], context(tree), None)


@pytest.mark.parametrize(
    "directory", ["..", "/", "out", "missing", "file", "a\0b", "loop", "nothere/..", "file/.."]
)
def test_a_dir_that_is_not_a_directory_in_the_tree_is_an_error(
    tree: Path, tmp_path: Path, interrupts: Interrupts, directory: str
) -> None:
    (tree / "out").symlink_to(tmp_path)
    (tree / "loop").symlink_to(tree / "loop")
    (tree / "file").write_text("", encoding="ascii")
    result = make_runner(interrupts).run(step(py("pass"), directory=directory), context(tree))
    assert result.status is StepStatus.ERROR
    assert result.cause is StepCause.NOT_STARTED


# --- environment ---


def test_the_step_environment(tree: Path) -> None:
    removed = [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_12",
        "SECRET",
    ]
    kept = {"GIT_AUTHOR_NAME": "a", "GIT_CONFIG_GLOBAL": "g", "GIT_CONFIG_KEY_X": "k", "É": "é"}
    caller = {name: "x" for name in removed} | kept
    caller |= {"VERIFYCTL_PACKAGE": "stale", "PATH": "/usr/bin:rel:/bin"}
    env = step_environment(caller, ["SECRET", "ABSENT"], context(tree), "core")
    assert env == kept | {
        "PATH": "/usr/bin:/bin",
        "VERIFYCTL_RUN_ID": "20260101T000000Z-aaaaaa",
        "VERIFYCTL_TIER": "lite",
        "VERIFYCTL_TREE": str(tree),
        "VERIFYCTL_PACKAGE": "core",
        "VERIFYCTL_PACKAGES": "core api",
        "VERIFYCTL_BASE": "a" * 40,
        "VERIFYCTL_CHANGED_FILES": str(tree / "changed"),
    }
    bare = step_environment({}, [], context(tree, base_commit="", packages=()), None)
    assert (bare["VERIFYCTL_PACKAGE"], bare["VERIFYCTL_PACKAGES"], bare["VERIFYCTL_BASE"]) == (
        "",
        "",
        "",
    )


def test_an_entry_without_a_name_is_dropped(tree: Path, interrupts: Interrupts) -> None:
    env = dict(os.environ) | {"": "x"}
    assert "" not in step_environment(env, [], context(tree), None)
    result = make_runner(interrupts, env).run(step(py("pass")), context(tree))
    assert result.status is StepStatus.PASS


def test_repository_variables_do_not_reach_a_step(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    env = dict(os.environ) | {"GIT_DIR": "/elsewhere", "GIT_CONFIG_COUNT": "1", "DROPPED": "1"}
    runner = StepRunner(
        SubprocessGateway(),
        SystemClock(),
        interrupts,
        env=env,
        drop_env=["DROPPED"],
        kill_grace=GRACE,
    )
    code = (
        "import os; print([n for n in ('GIT_DIR','GIT_CONFIG_COUNT','DROPPED') if n in os.environ])"
    )
    runner.run(step(py(code)), context(tree), output)
    assert output.data == b"[]\n"


def test_a_step_inherits_the_config_variable_unless_drop_env_names_it(tree: Path) -> None:
    # #78: verifyctl never sets VERIFYCTL_CONFIG for a step; the caller's own passes like any
    # other variable (a nested verifyctl then uses the same config), and drop_env removes it.
    caller = {"VERIFYCTL_CONFIG": "/abs/c.yaml"}
    assert step_environment(caller, [], context(tree), None)["VERIFYCTL_CONFIG"] == "/abs/c.yaml"
    assert "VERIFYCTL_CONFIG" not in step_environment(
        caller, ["VERIFYCTL_CONFIG"], context(tree), None
    )
    assert "VERIFYCTL_CONFIG" not in step_environment({}, [], context(tree), None)
