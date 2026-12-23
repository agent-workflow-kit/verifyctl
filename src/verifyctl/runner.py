"""Run one declared step (interface.md, Step execution and Step environment).

Each step has its own session and process group. What is stopped is the session: only process
groups with a member in it are ever signalled, while the step's unreaped first process still
holds the session id. A process that starts its own session escapes and is not stopped: a
documented limit. Without ``/proc`` (macOS, #18) only the step's first group is stopped.

Order of one step: watch for the first process to exit (or a timeout or signal), stop what is
left in the session, read what is left in the pipe, reap.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import signal
import time
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import IO, Any, Literal, Protocol

from verifyctl.gateway import (
    Child,
    ChildSpec,
    Clock,
    Gateway,
    Stderr,
    boot_id,
    signal_handlers,
)

_TICK = 0.02  # how often the exit, the timeout and signals are looked at
_GROUP_CHECK = 0.05  # asking whether the session still runs reads all of /proc
_AFTER_EOF = 0.005
_CHUNK = 64 * 1024
DRAIN_S = 5.0  # for the output to close, on top of kill_grace (interface.md, Output after exit)
KILL_WAIT = 2.0  # for processes to go after SIGKILL; also the most that releasing can wait again
_LAST_READ = 0.2  # for output still in the pipe after a second signal
_STUCK = "processes of the step could not be stopped"

_GIT_VARIABLES = re.compile(
    r"GIT_(DIR|WORK_TREE|INDEX_FILE|COMMON_DIR|OBJECT_DIRECTORY|ALTERNATE_OBJECT_DIRECTORIES"
    r"|QUARANTINE_PATH|NAMESPACE|PREFIX|CONFIG|CONFIG_PARAMETERS|CONFIG_COUNT"
    r"|CONFIG_KEY_[0-9]+|CONFIG_VALUE_[0-9]+)"
)


class StepStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    TIMEOUT = "timeout"
    ERROR = "error"
    INTERRUPTED = "interrupted"
    NOT_RUN = "not_run"


# ``run.py`` converts ``declschema.Step`` to this, fills in the defaults and checks ``dir`` again
# with ``declaration.resolve_dir`` when the step starts (the runner's own check allows ``.git``).
@dataclass(frozen=True)
class Step:
    name: str
    argv: Sequence[str]
    timeout_s: float
    dir: str = "."  # relative to the tree root
    package: str | None = None  # None: a repo-wide step


@dataclass(frozen=True)
class StepContext:
    """What one run tells its steps."""

    tree: str
    run_id: str
    tier: Literal["lite", "full"]
    base_commit: str  # the merge base; empty when there is no commit
    changed_files: str
    packages: Sequence[str]  # the selected ones, in run order


@dataclass(frozen=True)
class StepProcess:
    """What the lock records while a step runs (interface.md, Locking)."""

    session_id: int  # also the process group id
    start_time: int | None  # of the first process, from /proc; None without it (#18)
    boot_id: str | None = None  # None without /proc


class StepObserver(Protocol):
    def started(self, process: StepProcess) -> None: ...

    def stopped(self) -> None:
        """The session is empty. Not called when that is not known to be so."""
        ...


class StepCause(StrEnum):
    """Why a step ended other than by its own exit, timeout or interruption (interface.md,
    Step execution). Machine-readable; ``StepResult.error`` stays the human text."""

    NOT_STARTED = "not_started"  # the command or its dir could not be used
    NOT_STOPPED = "not_stopped"  # processes of the step are left; the next run is `stale_step`


@dataclass(frozen=True)
class StepResult:
    status: StepStatus
    exit_code: int | None = None
    signal: int | None = None
    duration_s: float | None = None
    # Why it is ``error``, or that it could not be stopped; holds no environment value.
    error: str | None = None
    # Processes of the step are known to be left, so its lock entry stays and no step follows.
    left_behind: bool = False
    cause: StepCause | None = None


class Interrupts:
    """Counts SIGINT, SIGTERM and SIGHUP inside the block. Main thread only.

    One instance covers a whole run, so a signal between two steps counts too. A SIGHUP that
    was ignored on entry (as under ``nohup``) stays ignored.

    With ``deadline_at`` (a time of ``clock``) the deadline counts as one more signal, the first,
    from the moment it is looked at and found past (``count`` is read all the time). A signal that
    came first keeps the reason a signal; one that comes after is a second signal.
    ``stop_deadline`` ends it for a run that has nothing left to stop.
    """

    def __init__(self, clock: Clock | None = None, deadline_at: float | None = None) -> None:
        self._signals = 0
        self._clock = clock
        self._deadline_at = deadline_at
        self._deadline_hit = False
        self._deadline_off = False
        self._handlers: AbstractContextManager[None] | None = None

    @property
    def count(self) -> int:
        self._look()
        return self._signals + (1 if self._deadline_hit else 0)

    @property
    def deadline_hit(self) -> bool:
        """Whether the deadline is what stopped the run (a signal that came first says no)."""
        self._look()
        return self._deadline_hit

    def _look(self) -> None:
        if (
            self._deadline_at is None
            or self._clock is None
            or self._deadline_hit
            or self._deadline_off
            or self._signals
        ):
            return
        if self._clock.monotonic() >= self._deadline_at:
            self._deadline_hit = True

    def stop_deadline(self) -> None:
        """No later expiry counts (the last step ended): one that was already seen stays."""
        self._deadline_off = True

    def resume_deadline(self) -> None:
        """For a hook that runs after the result is final: the deadline counts again, and one that
        is past is a signal that came first (so the hook does not start)."""
        self._deadline_off = False

    def _note(self, _signum: int) -> None:
        self._look()
        self._signals += 1

    def __enter__(self) -> Interrupts:
        signums = [signal.SIGINT, signal.SIGTERM]
        if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
            signums.append(signal.SIGHUP)
        self._handlers = signal_handlers(signums, self._note)
        self._handlers.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._handlers is not None
        self._handlers.__exit__(None, None, None)


def _search_path(env: Mapping[str, str]) -> list[str]:
    return [entry for entry in env.get("PATH", "").split(os.pathsep) if entry.startswith("/")]


def search_path(caller: Mapping[str, str], drop_env: Iterable[str]) -> list[str]:
    """The ``PATH`` entries a step would search: those of ``caller`` unless ``drop_env`` names
    ``PATH``, and only absolute ones (``validate --probe`` reads the same rule)."""
    return [] if "PATH" in set(drop_env) else _search_path(caller)


def step_environment(
    caller: Mapping[str, str], drop_env: Iterable[str], context: StepContext, package: str | None
) -> dict[str, str]:
    """The environment of a step (interface.md, Step environment)."""
    dropped = set(drop_env)
    env = {
        name: value
        for name, value in caller.items()
        if name and name not in dropped and not _GIT_VARIABLES.fullmatch(name)
    }
    # An empty PATH would mean the current directory, so with no entry left there is none.
    entries = _search_path(env)
    env.pop("PATH", None)
    if entries:
        env["PATH"] = os.pathsep.join(entries)
    env["VERIFYCTL_RUN_ID"] = context.run_id
    env["VERIFYCTL_TIER"] = context.tier
    env["VERIFYCTL_TREE"] = context.tree
    env["VERIFYCTL_PACKAGE"] = package or ""
    env["VERIFYCTL_PACKAGES"] = " ".join(context.packages)
    env["VERIFYCTL_BASE"] = context.base_commit
    env["VERIFYCTL_CHANGED_FILES"] = context.changed_files
    return env


@dataclass(frozen=True)
class HookRun:
    """What a hook is told, besides the run (interface.md, Hooks)."""

    name: Literal["pre_run", "post_run"]
    repo: str | None
    result: str = ""  # post_run only
    reason: str = ""


def hook_environment(
    caller: Mapping[str, str], drop_env: Iterable[str], context: StepContext, hook: HookRun
) -> dict[str, str]:
    """The environment of a hook: a step's, without any inherited ``VERIFYCTL_*`` variable
    (``VERIFYCTL_CONFIG`` and those of an enclosing run) and with the fixed set of the hook."""
    inherited = {name: v for name, v in caller.items() if not name.startswith("VERIFYCTL_")}
    env = step_environment(inherited, drop_env, context, None)
    for name in ("VERIFYCTL_PACKAGE", "VERIFYCTL_PACKAGES", "VERIFYCTL_CHANGED_FILES"):
        del env[name]
    env["VERIFYCTL_HOOK"] = hook.name
    env["VERIFYCTL_REPO"] = hook.repo or ""
    if hook.name == "post_run":
        env["VERIFYCTL_RESULT"] = hook.result
        env["VERIFYCTL_REASON"] = hook.reason
    return env


def _step_dir(tree: str, directory: str) -> str:
    """The real path of ``dir``; ``OSError`` unless it is a directory inside the tree."""
    if os.path.isabs(directory):
        raise OSError("dir must be relative to the tree root")
    root = os.path.realpath(tree, strict=True)
    joined = os.path.join(root, directory)
    os.stat(joined)  # as the kernel reads it: realpath takes ``file/..`` for the parent
    found = os.path.realpath(joined, strict=True)
    if os.path.commonpath([root, found]) != root:
        raise OSError("dir leads outside the tree")
    if not os.path.isdir(found):
        raise OSError("dir is not a directory")
    return found


def _executable(name: str, env: Mapping[str, str]) -> str:
    """What to execute for ``argv[0]``. A name with a slash is resolved from the step's dir."""
    if "/" in name:
        return name
    for entry in _search_path(env):
        candidate = os.path.join(entry, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise OSError("command not found on PATH")


class _Output:
    """The step's one pipe, read a chunk at a time so that no amount of output holds us up."""

    def __init__(self, stream: IO[bytes], sink: Callable[[bytes], object]) -> None:
        self._fd = stream.fileno()
        os.set_blocking(self._fd, False)
        self._sink = sink
        self.eof = False

    def waiting(self, seconds: float) -> Wait:
        """What to wait for before ``read``: output, up to ``seconds`` (a closed pipe only
        sleeps, and briefly, so that the caller looks at the exit again)."""
        if self.eof:
            return Wait(None, min(max(seconds, 0.0), _AFTER_EOF))
        return Wait(self._fd, max(seconds, 0.0))  # a negative poll timeout would wait for ever

    def read(self) -> bool:
        """Pass one chunk on if there is one; whether there was."""
        if self.eof:
            return False
        try:
            chunk = os.read(self._fd, _CHUNK)
        except BlockingIOError:
            return False
        if not chunk:
            self.eof = True
            return False
        self._sink(chunk)
        return True


@dataclass(frozen=True)
class Wait:
    """What a step task waits for before it is resumed: output on ``fd`` (``None``: none) or
    ``seconds`` going by, whichever comes first."""

    fd: int | None
    seconds: float


type Task = Generator[Wait, None, Any]  # what a ``Loop`` runs; a step's is a ``StepResult``
type StepTask = Generator[Wait, None, StepResult]


class Loop:
    """Supervises step tasks from one thread (``PR_SET_PDEATHSIG`` set in the preexec function is
    safe only then): every task is a generator that yields a ``Wait`` where it would sleep or
    poll, and ``step`` waits for all of them at once. A task that is resumed finds the pipe
    readable or the time gone by; it reads and looks at its clock itself, so a task resumed early
    does no harm."""

    def __init__(self, closing: Callable[[], AbstractContextManager[None]] | None = None) -> None:
        # ``closing``: entered around ``close``; the runner's one kills every step at once first.
        self._closing = closing
        self._tasks: dict[int, tuple[Task, Wait, float]] = {}
        self._next = 0

    def __len__(self) -> int:
        return len(self._tasks)

    def add(self, task: Task) -> int:
        """Add ``task``, which first runs at the next ``step``; its number."""
        number, self._next = self._next, self._next + 1
        self._tasks[number] = (task, Wait(None, 0.0), 0.0)
        return number

    def _resume(self, number: int) -> tuple[int, Any] | None:
        task = self._tasks[number][0]
        try:
            wait = task.send(None)
        except StopIteration as stop:
            del self._tasks[number]
            return number, stop.value
        except BaseException:
            del self._tasks[number]
            raise
        self._tasks[number] = (task, wait, time.monotonic() + wait.seconds)
        return None

    def step(self) -> list[tuple[int, Any]]:
        """Wait until a task has output or its time has come, and resume every such task once.
        Returns the tasks that ended, with their results."""
        now = time.monotonic()
        due = {n for n, (_, _, at) in self._tasks.items() if at <= now}
        if not due:
            poll = select.poll()
            by_fd: dict[int, list[int]] = {}
            for number, (_, wait, _) in self._tasks.items():
                if wait.fd is not None:
                    by_fd.setdefault(wait.fd, []).append(number)
            for fd in by_fd:
                poll.register(fd, select.POLLIN)
            soonest = min(at for _, _, at in self._tasks.values())
            for fd, _ in poll.poll(max(soonest - now, 0.0) * 1000):
                due.update(by_fd.get(fd, ()))
            now = time.monotonic()
            due.update(n for n, (_, _, at) in self._tasks.items() if at <= now)
        ended = []
        for number in sorted(due):
            if number in self._tasks and (found := self._resume(number)) is not None:
                ended.append(found)
        return ended

    def close(self) -> None:
        """End every task that is left: each kills its step's session (the ``finally`` of the
        task). Every one is closed even if another raises; the first error is raised."""
        error: BaseException | None = None
        with self._closing() if self._closing is not None else contextlib.nullcontext():
            for number in list(self._tasks):
                task = self._tasks.pop(number)[0]
                try:
                    task.close()
                except BaseException as raised:
                    error = error or raised
        if error is not None:
            raise error


def _discard(_chunk: bytes) -> None:
    pass


class StepRunner:
    """Runs steps. Call inside ``interrupts``; after a signal the rest are ``not_run``.

    ``run`` runs one step to its end. ``task`` is the same step as a generator for a ``Loop``,
    which supervises several at once from one thread."""

    def __init__(
        self,
        gateway: Gateway,
        clock: Clock,
        interrupts: Interrupts,
        *,
        env: Mapping[str, str],
        kill_grace: float,
        drop_env: Iterable[str] = (),
        drain_s: float = DRAIN_S,
        wrapper: Sequence[str] = (),
    ) -> None:
        self._gateway = gateway
        self._clock = clock
        self._interrupts = interrupts
        self._env = dict(env)
        self._drop_env = tuple(drop_env)
        self._kill_grace = kill_grace
        self._drain_s = drain_s
        # interface.md, Step wrapper: an absolute first entry, put in front of every step.
        self._wrapper = tuple(wrapper)
        self._running: set[Child] = set()  # the steps of ``task`` that have started, not released
        self._hurry_until: float | None = None  # set while a ``Loop`` closes: one wait for all

    @contextlib.contextmanager
    def closing(self) -> Iterator[None]:
        """Around ``Loop.close``: SIGKILL every running step's session at once, and let releasing
        them wait ``KILL_WAIT`` in all, not for each (interface.md: not per step)."""
        for child in tuple(self._running):
            child.signal_group(signal.SIGKILL)
        self._hurry_until = self._clock.monotonic() + KILL_WAIT
        try:
            yield
        finally:
            self._hurry_until = None

    def run(
        self,
        step: Step,
        context: StepContext,
        # TODO(#11): the log writer (bounded buffer, cleaning, masking) is this sink.
        sink: Callable[[bytes], object] = _discard,
        observer: StepObserver | None = None,
        *,
        last: bool | Callable[[], bool] = False,
        hook: HookRun | None = None,
    ) -> StepResult:
        """Run ``step`` and return once its processes are stopped. ``sink`` gets the raw output,
        stdout and stderr joined. If it raises, the step is killed and the error propagates.

        ``last``: nothing follows this step, so a ``--deadline`` that expires after its first
        process exited on its own counts for nothing (the clean-up reads must not latch it). A
        function is asked when the first process has exited (other steps may still be running).

        ``hook``: ``step`` is a hook of the user, run in ``/`` with the hook environment and never
        through the wrapper."""
        loop = Loop()
        loop.add(self.task(step, context, sink, observer, last=last, hook=hook))
        try:
            while True:
                if ended := loop.step():
                    result: StepResult = ended[0][1]
                    return result
        finally:
            loop.close()

    def task(
        self,
        step: Step,
        context: StepContext,
        sink: Callable[[bytes], object] = _discard,
        observer: StepObserver | None = None,
        *,
        last: bool | Callable[[], bool] = False,
        hook: HookRun | None = None,
    ) -> StepTask:
        """``run`` as a generator: it starts when first resumed, yields where it waits and returns
        the result. Closing it kills the step's session and reaps it, as every way out does."""
        if self._interrupts.count:
            return StepResult(StepStatus.NOT_RUN)
        began = self._clock.monotonic()
        try:
            child = self._start(step, context, hook)
        except OSError as error:
            return self._not_started(began, error.strerror or str(error))
        except ValueError:  # NUL, or a character that cannot be passed to a program
            return self._not_started(began, "the command holds text that cannot be passed on")

        ended: StepStatus | None = None
        self._running.add(child)
        try:
            if observer is not None:
                observer.started(StepProcess(child.pid, child.start_time(), boot_id()))
            assert child.stdout is not None
            output = _Output(child.stdout, sink)
            ended = yield from self._watch(child, output, began + step.timeout_s)
            if ended is None and (last() if callable(last) else last):
                self._interrupts.stop_deadline()
            # Counted from here, where the first process exited or was told to.
            drain_by = self._clock.monotonic() + self._kill_grace + self._drain_s
            yield from self._stop(child, output)
            yield from self._drain(output, drain_by)
        finally:
            code, gone = self._release(child, observer)
            self._running.discard(child)

        duration = self._clock.monotonic() - began
        exit_code = code if code is not None and code >= 0 else None
        signum = -code if code is not None and code < 0 else None
        # Without /proc it cannot be told whether something is left (#18).
        # A first process that did not exit (and is not a lost status) is known to be left.
        known_exit = code is not None or child.lost
        error = None if gone or (child.blind and known_exit) else _STUCK
        left = error is not None
        if ended is None:
            if child.lost:
                return StepResult(
                    StepStatus.ERROR,
                    duration_s=duration,
                    error="the exit status was lost",
                    left_behind=left,
                    cause=StepCause.NOT_STOPPED,  # a lost status is never known to be stopped
                )
            if code is None:
                ended = StepStatus.ERROR
            elif code != 0:
                ended = StepStatus.FAIL
            else:
                ended = StepStatus.PASS if error is None else StepStatus.ERROR
        cause = StepCause.NOT_STOPPED if left else None
        return StepResult(ended, exit_code, signum, duration, error, left, cause)

    def _not_started(self, began: float, reason: str) -> StepResult:
        duration = self._clock.monotonic() - began
        return StepResult(
            StepStatus.ERROR, duration_s=duration, error=reason, cause=StepCause.NOT_STARTED
        )

    def _start(self, step: Step, context: StepContext, hook: HookRun | None) -> Child:
        wrapper = () if hook is not None else self._wrapper
        if hook is None:
            cwd = _step_dir(context.tree, step.dir)
            env = step_environment(self._env, self._drop_env, context, step.package)
        else:
            cwd = "/"
            env = hook_environment(self._env, self._drop_env, context, hook)
        spec = ChildSpec(
            (*wrapper, *step.argv),
            env=env,
            cwd=cwd,
            stderr=Stderr.STDOUT,
            new_session=True,
            die_with_parent=True,
        )
        # The wrapper's path is absolute and never looked up; it looks the command up itself.
        executable = wrapper[0] if wrapper else _executable(spec.argv[0], env)
        return self._gateway.start(replace(spec, executable=executable))

    def _watch(
        self, child: Child, output: _Output, deadline: float
    ) -> Generator[Wait, None, StepStatus | None]:
        """Read until the first process exits (``None``), or a signal or the timeout."""
        while True:
            # A signal first: an exit seen in the same look may be its doing.
            if self._interrupts.count:
                return StepStatus.INTERRUPTED
            if child.wait_exited(0):
                return None
            left = deadline - self._clock.monotonic()
            if left <= 0:
                return StepStatus.TIMEOUT
            yield output.waiting(min(_TICK, left))
            output.read()

    def _wait_for_group(
        self,
        child: Child,
        output: _Output,
        seconds: float,
        *,
        until_signals: int | None = None,
        resend: int | None = None,
    ) -> Generator[Wait, None, None]:
        """Read while the step still runs; ``resend`` is sent again for as long as it does, to
        reach groups made since the last look."""
        deadline = self._clock.monotonic() + seconds
        next_check = 0.0
        while (now := self._clock.monotonic()) < deadline:
            if until_signals is not None and self._interrupts.count >= until_signals:
                return
            if now >= next_check:
                if child.wait_exited(0) and not child.group_alive():
                    return
                if resend is not None:
                    child.signal_group(resend)
                next_check = now + _GROUP_CHECK
            yield output.waiting(_TICK)
            output.read()

    def _stop(self, child: Child, output: _Output) -> Generator[Wait, None, None]:
        """SIGTERM, the grace, SIGKILL: for a timeout, a signal and leftovers alike."""
        if child.group_alive():
            child.signal_group(signal.SIGTERM)
            # A second signal ends the grace.
            yield from self._wait_for_group(child, output, self._kill_grace, until_signals=2)
        # Also when nothing was seen: a fork can slip past a look at /proc.
        child.signal_group(signal.SIGKILL)
        yield from self._wait_for_group(child, output, KILL_WAIT, resend=signal.SIGKILL)

    def _drain(self, output: _Output, deadline: float) -> Generator[Wait, None, None]:
        """Read until the pipe closes; something outside the session may hold it open."""
        hurried: float | None = None
        while not output.eof:
            now = self._clock.monotonic()
            if self._interrupts.count >= 2 and hurried is None:
                hurried = now + _LAST_READ
            end = deadline if hurried is None else min(deadline, hurried)
            if now >= end:
                return
            yield output.waiting(min(_TICK, end - now))
            output.read()

    def _release(self, child: Child, observer: StepObserver | None) -> tuple[int | None, bool]:
        """Make sure of the session and reap the first process; its status, and whether nothing
        of the step is known to be left.

        Runs on every way out. A first process that survives SIGKILL is not waited for.
        """
        child.signal_group(signal.SIGKILL)
        deadline = self._clock.monotonic() + KILL_WAIT
        if self._hurry_until is not None:
            deadline = min(deadline, self._hurry_until)
        while (not child.wait_exited(0) or child.group_alive()) and (
            self._clock.monotonic() < deadline
        ):
            time.sleep(_GROUP_CHECK)
            child.signal_group(signal.SIGKILL)
        exited = child.wait_exited(0)
        # Asked before reaping frees the session id. A lost child is never "gone", and only
        # group_alive() may find out that it is lost, so that comes first.
        gone = exited and not child.group_alive() and not child.lost
        code = child.wait(5) if exited else None
        if child.stdout is not None:
            child.stdout.close()
        if gone and observer is not None:
            observer.stopped()
        return (None if child.lost else code), gone
