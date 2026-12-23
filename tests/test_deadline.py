"""``--deadline`` of ``run`` and ``decide`` (interface.md, Deadline; design.md D43).

The arithmetic runs on a clock that a test moves (``OffsetClock``: the real monotonic clock plus an
offset), so that no test waits for a deadline to pass. The stop path uses a real sleeping step.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import schema_util
from tests.run_util import (
    project,
    record_dirs,
    state_root,
    statuses,
    stored,
    touch,
    verify,
    without_empty_labels,
)
from verifyctl import cli, counter, errors, run
from verifyctl.gateway import SystemClock
from verifyctl.runner import Interrupts

TWO = (
    "version: 1\nlite:\n"
    "  - {name: a, run: [sh, -c, 'echo a > a.txt']}\n"
    "  - {name: b, run: [sh, -c, 'echo b > b.txt']}\n"
)
SLEEPY = (
    "version: 1\nlite:\n"
    "  - {name: a, run: [sh, -c, 'echo a > a.txt']}\n"
    "  - {name: sleeper, run: [sh, -c, 'echo up > up.txt; sleep 60'], timeout: 120s}\n"
    "  - {name: c, run: [sh, -c, 'echo c > c.txt']}\n"
)


class OffsetClock(SystemClock):
    """The real clock, shifted by ``offset`` seconds (shared by everything that asks the run)."""

    offset = 0.0

    def monotonic(self) -> float:
        return super().monotonic() + OffsetClock.offset


@pytest.fixture(autouse=True)
def offset_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    OffsetClock.offset = 0.0
    monkeypatch.setattr(run, "SystemClock", OffsetClock)


def jump(seconds: float = 1000.0) -> None:
    OffsetClock.offset += seconds


def after(
    target: Any, name: str, action: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Call ``action`` once ``target.name`` has returned."""
    real = getattr(target, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        action()
        return found

    monkeypatch.setattr(target, name, wrapped)


def after_task(
    target: Any, name: str, action: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``after`` for a method that is a generator (a step's phases): ``action`` runs once the
    generator has returned."""
    real = getattr(target, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        found = yield from real(*args, **kwargs)
        action()
        return found

    monkeypatch.setattr(target, name, wrapped)


# --- the Interrupts clock ---


def test_the_deadline_acts_as_a_first_signal_once_the_clock_reaches_it() -> None:
    clock = OffsetClock()
    interrupts = Interrupts(clock=clock, deadline_at=clock.monotonic() + 500)
    assert (interrupts.count, interrupts.deadline_hit) == (0, False)
    jump(499)
    assert interrupts.count == 0
    jump(2)
    assert (interrupts.count, interrupts.deadline_hit) == (1, True)
    interrupts._note(15)  # a real signal after it is a second one
    assert interrupts.count == 2


def test_a_signal_before_the_deadline_keeps_the_reason_interrupted() -> None:
    clock = OffsetClock()
    interrupts = Interrupts(clock=clock, deadline_at=clock.monotonic() + 500)
    interrupts._note(15)
    jump(1000)
    assert (interrupts.count, interrupts.deadline_hit) == (1, False)


def test_a_deadline_that_was_stopped_never_fires() -> None:
    clock = OffsetClock()
    interrupts = Interrupts(clock=clock, deadline_at=clock.monotonic() + 5)
    interrupts.stop_deadline()
    jump(1000)
    assert (interrupts.count, interrupts.deadline_hit) == (0, False)


def test_a_deadline_that_already_fired_survives_stop_deadline() -> None:
    clock = OffsetClock()
    interrupts = Interrupts(clock=clock, deadline_at=clock.monotonic() + 5)
    jump(1000)
    assert interrupts.count == 1
    interrupts.stop_deadline()
    assert (interrupts.count, interrupts.deadline_hit) == (1, True)


# --- the flag ---


@pytest.mark.parametrize("value", ["0", "0s", "-1", "abc", "", "1h", "1_0", "nan"])
def test_a_bad_deadline_is_a_usage_error(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, TWO)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", value, code=2)
    assert document["error"]["code"] == "usage"


@pytest.mark.parametrize("command", ["run", "decide"])
def test_a_second_deadline_flag_is_a_usage_error(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path, monkeypatch, TWO)
    argv = [command, "--tier", "lite", "--deadline", "5m", "--deadline", "6m"]
    assert cli.main(argv) == 2


def test_deadline_with_dry_run_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, TWO)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", "--deadline", "5m", code=2)
    assert document["error"]["code"] == "usage"
    assert "--deadline" in document["error"]["message"]


def test_a_deadline_that_does_not_expire_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", "5m")
    assert (document["result"], document["reason"]) == ("pass", None)
    assert statuses(document) == ["pass", "pass"]


def test_deadline_is_in_the_help_of_run_and_decide(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("run", "decide"):
        assert cli.main([command, "--help"]) == 0
        assert "--deadline" in capsys.readouterr().out


# --- run: the states ---


def test_the_deadline_between_two_steps_is_deadline_and_the_next_step_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(run, "_progress", jump, monkeypatch)  # written between the steps
    out = tmp_path / "result.json"
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--deadline", "5m", "--output", str(out), code=12
    )
    assert (document["result"], document["reason"]) == ("fail", "deadline")
    assert statuses(document) == ["pass", "not_run"]
    assert document["scope"]["coverage"] == "partial"
    assert (repo / "a.txt").exists() and not (repo / "b.txt").exists()
    document.pop("_exit")
    assert json.loads(out.read_text()) == document
    record = stored(document["run_id"])
    assert record == without_empty_labels(document) and record["finished"] is not None
    schema_util.assert_valid("cli/run", record)


def test_the_deadline_is_not_checked_after_the_last_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """It expires while the last step's log is saved: the run is decided as without a deadline."""
    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    calls: list[int] = []

    def jump_on_last(*_: Any, **__: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            jump()

    from verifyctl import logs

    after(logs.StepLog, "save", lambda: jump_on_last(), monkeypatch)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", "5m")
    assert (document["result"], document["reason"]) == ("pass", None)
    assert statuses(document) == ["pass", "pass"]
    assert (repo / "b.txt").exists()


def test_a_deadline_while_a_step_runs_stops_it_and_records_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, SLEEPY, kill_grace="1s")
    repo = Path.cwd()
    touch(repo)
    seen = []

    def jump_when_up() -> None:
        # the sleeping step (the second) has written its marker: the deadline passes now
        seen.append(0)
        if len(seen) < 2:
            return
        deadline = time.monotonic() + 30
        while not (repo / "up.txt").exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        jump()

    from verifyctl import lock

    after(lock.LeaseObserver, "started", jump_when_up, monkeypatch)
    out = tmp_path / "result.json"
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--deadline", "5m", "--output", str(out), code=12
    )
    assert seen
    assert (document["result"], document["reason"]) == ("fail", "deadline")
    assert statuses(document) == ["pass", "interrupted", "not_run"]
    assert not (repo / "c.txt").exists()
    document.pop("_exit")
    assert json.loads(out.read_text()) == document
    assert stored(document["run_id"])["reason"] == "deadline"


def test_the_deadline_during_change_detection_is_the_interrupted_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(changes, "detect", jump, monkeypatch)
    out = tmp_path / "result.json"
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--deadline", "5m", "--output", str(out), code=12
    )
    assert document["error"]["code"] == "interrupted"
    assert "deadline" in document["error"]["message"]
    assert "reason" not in document["error"]
    assert json.loads(out.read_text())["error"] == document["error"]
    assert not (repo / "a.txt").exists()
    assert not (state_root() / "runs").exists()


def test_a_deadline_during_the_lock_wait_is_interrupted_not_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import lock

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    real_sleep = time.sleep

    def sleep_then_jump(seconds: float) -> None:
        real_sleep(min(seconds, 0.01))
        jump()

    # Only the lock's own wait moves the clock (a global ``time.sleep`` patch would also fire
    # before the lock is asked for, and the wait itself would not be what the test sees).
    monkeypatch.setattr(
        lock, "time", SimpleNamespace(sleep=sleep_then_jump, monotonic=time.monotonic)
    )
    with lock.acquire(str(state_root()), str(repo), 0, lambda: False):
        document, _ = verify(
            capsys, "run", "--tier", "lite", "--wait", "5m", "--deadline", "5m", code=12
        )
    assert document["error"]["code"] == "interrupted"
    assert "deadline" in document["error"]["message"]
    assert document["error"]["message"] != "interrupted"


def test_decide_names_the_deadline_when_it_ends_the_lock_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import lock

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    real_sleep = time.sleep

    def sleep_then_jump(seconds: float) -> None:
        real_sleep(min(seconds, 0.01))
        jump()

    # Only the lock's own wait moves the clock (a global ``time.sleep`` patch would also fire
    # before the lock is asked for, and the wait itself would not be what the test sees).
    monkeypatch.setattr(
        lock, "time", SimpleNamespace(sleep=sleep_then_jump, monotonic=time.monotonic)
    )
    with lock.acquire(str(state_root()), str(repo), 0, lambda: False):
        document = decide_run(capsys, "--tier", "lite", "--wait", "5m", "--deadline", "5m")
    assert document["code"] == "deadline"


def test_a_lock_wait_shorter_than_the_deadline_is_still_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import lock

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    with lock.acquire(str(state_root()), str(repo), 0, lambda: False):
        document, _ = verify(
            capsys, "run", "--tier", "lite", "--wait", "0", "--deadline", "5m", code=20
        )
    assert document["error"]["reason"] == "busy"


def test_a_deadline_after_the_record_and_before_any_step_ends_the_record_as_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(changes, "write_changed_files", jump, monkeypatch)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", "5m", code=12)
    assert (document["result"], document["reason"]) == ("fail", "deadline")
    assert statuses(document) == ["not_run", "not_run"]
    assert document["run_id"] and document["scope"]["coverage"] == "partial"
    assert not (repo / "a.txt").exists()
    (directory,) = record_dirs()
    document.pop("_exit")
    assert json.loads((directory / "record.json").read_text()) == without_empty_labels(document)


def test_the_summary_of_a_deadline_before_any_step_is_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(changes, "write_changed_files", jump, monkeypatch)
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--deadline", "5m", "--summary", "256", code=12
    )
    assert document["summary"] is None


def test_the_deadline_counts_from_the_accepted_command_line_config_load_included(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The clock runs from the accepted command line: loading the config is already counted."""
    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    real = run.load_config

    def slow(*args: Any, **kwargs: Any) -> Any:
        jump()
        return real(*args, **kwargs)

    monkeypatch.setattr(run, "load_config", slow)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", "5m", code=12)
    assert document["error"]["code"] == "interrupted"


def test_a_real_signal_after_a_deadline_is_a_second_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)

    def jump_then_signal() -> None:
        jump()
        os.kill(os.getpid(), 15)

    after(changes, "detect", jump_then_signal, monkeypatch)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", "5m", code=12)
    assert document["error"]["code"] == "interrupted"
    assert not (state_root() / "runs").exists()


# --- decide ---


def decide_run(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["decide", *argv]) == code
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/decide" if code == 0 else "cli/error", document)
    return document


def counter_files() -> list[Path]:
    directory = state_root() / "counters"
    return sorted(directory.iterdir()) if directory.is_dir() else []


def test_decide_after_a_step_started_blocks_and_counts_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(run, "_progress", jump, monkeypatch)
    document = decide_run(capsys, "--tier", "lite", "--deadline", "5m")
    assert (document["decision"], document["code"], document["verified"]) == (
        "block",
        "deadline",
        False,
    )
    assert (document["result"], document["attempt"], document["counted"]) == ("fail", 1, True)
    assert document["run_id"] and len(counter_files()) == 1
    assert not (repo / "b.txt").exists()


def test_decide_with_a_record_and_no_step_started_allows_and_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(changes, "write_changed_files", jump, monkeypatch)
    document = decide_run(capsys, "--tier", "lite", "--deadline", "5m")
    assert (document["decision"], document["code"], document["counted"]) == (
        "allow",
        "deadline",
        False,
    )
    assert (document["verified"], document["result"], document["attempt"]) == (False, "fail", None)
    assert document["run_id"] and counter_files() == []


def test_decide_with_no_record_allows_with_code_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(changes, "detect", jump, monkeypatch)
    document = decide_run(capsys, "--tier", "lite", "--deadline", "5m")
    assert (document["decision"], document["code"], document["counted"]) == (
        "allow",
        "deadline",
        False,
    )
    assert (document["verified"], document["result"], document["run_id"]) == (False, None, None)
    assert counter_files() == []


def test_decide_still_reports_a_plain_signal_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    after(changes, "detect", lambda: os.kill(os.getpid(), 15), monkeypatch)
    document = decide_run(capsys, "--tier", "lite", "--deadline", "5m")
    assert document["code"] == "interrupted"


def test_decide_bounds_the_counter_lock_wait_by_the_remaining_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite:\n  - run: ['false']\n")
    touch(repo)
    waits: list[float] = []
    real = counter.Counters.count

    def watching(self: Any, digest: str, cap: int, wait_s: float = 5.0) -> Any:
        waits.append(wait_s)
        return real(self, digest, cap, wait_s)

    monkeypatch.setattr(counter.Counters, "count", watching)
    decide_run(capsys, "--tier", "lite", "--deadline", "2s")
    decide_run(capsys, "--tier", "lite")
    decide_run(capsys, "--tier", "lite", "--deadline", "60m")
    assert 0 <= waits[0] <= 2.0
    assert waits[1:] == [counter.LOCK_WAIT_S, counter.LOCK_WAIT_S]


def test_decide_with_an_expired_deadline_does_not_wait_for_the_counter_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite:\n  - run: ['false']\n")
    touch(repo)
    waits: list[float] = []
    real = counter.Counters.count

    def watching(self: Any, digest: str, cap: int, wait_s: float = 5.0) -> Any:
        waits.append(wait_s)
        return real(self, digest, cap, wait_s)

    monkeypatch.setattr(counter.Counters, "count", watching)

    def changed_after_jump(*_: Any, **__: Any) -> bool:
        jump()
        return False

    monkeypatch.setattr(run, "_changed_during_run", changed_after_jump)
    import verifyctl.decide as decide_module

    monkeypatch.setattr(decide_module, "SystemClock", OffsetClock)
    document = decide_run(capsys, "--tier", "lite", "--deadline", "5m")
    assert waits == [0.0]
    assert document["code"] == "step_failed"  # the step failed before the deadline


def test_the_error_class_of_a_deadline_is_an_interrupted_error() -> None:
    error = errors.DeadlineExpired()
    assert error.code is errors.ErrorCode.INTERRUPTED and error.reason is None
    assert error.exit_code is errors.ExitCode.FAIL
    assert "deadline" in error.message


def test_a_deadline_does_not_count_once_the_last_step_has_exited_even_with_a_child_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first process of the last step exits 0 and leaves a child that ignores TERM; the
    deadline passes while that is cleaned up. The step ended: the run passes (D43)."""
    declaration = (
        "version: 1\nlite:\n"
        "  - {name: only, run: [sh, -c, '(trap \"\" TERM; exec sleep 20) & exit 0']}\n"
    )
    repo = project(tmp_path, monkeypatch, declaration, kill_grace="1s")
    touch(repo)
    from verifyctl import runner

    # the first process has exited: the clock passes the deadline in the window before clean-up
    after_task(runner.StepRunner, "_watch", jump, monkeypatch)
    document, _ = verify(capsys, "run", "--tier", "lite", "--deadline", "5m")
    assert (document["result"], document["reason"]) == ("pass", None)
    assert statuses(document) == ["pass"]
