"""``verifyctl run`` and the tree lock, with real processes."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git
from tests.proc_util import needs_proc
from tests.record_util import add_run, incomplete
from tests.run_util import ID, project, record_dirs, state_root, touch, verify
from verifyctl import lock
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import Child, ChildSpec, SubprocessGateway, step_alive
from verifyctl.runner import Step, StepCause, StepProcess, StepResult, StepRunner, StepStatus

# Waits for a file the test creates, and ignores SIGTERM so that it outlives a killed verifyctl.
HOLD = """\
version: 1
lite:
  - name: hold
    run:
      - sh
      - -c
      - 'trap "" TERM; echo up > {marks}/up; while [ ! -e {marks}/go ]; do sleep 0.1; done'
    timeout: 120s
"""
QUICK = "version: 1\nlite:\n  - {name: quick, run: ['true']}\n"


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


def wait_until_waiting(child: Child, repo: Path) -> None:
    """Until ``child`` has the lock file of ``repo`` open, which a run does only after its signal
    handlers are in and while it waits for the lock."""
    target = os.path.realpath(state_root() / "locks" / f"{lock.tree_key(str(repo))}.lock")
    deadline = time.monotonic() + 30
    while True:
        for name in os.listdir(f"/proc/{child.pid}/fd"):
            try:
                if os.path.realpath(os.readlink(f"/proc/{child.pid}/fd/{name}")) == target:
                    return
            except OSError:
                continue
        assert child.poll() is None, "the second run ended before it waited"
        assert time.monotonic() < deadline, "the second run never opened the lock file"
        time.sleep(0.05)


def start(cwd: Path, *argv: str) -> Child:
    return SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-m", "verifyctl", "--json", "run", "--tier", "lite", *argv),
            env=os.environ,
            cwd=str(cwd),
            new_session=True,
        )
    )


def finish(child: Child) -> tuple[int, dict[str, object]]:
    assert child.stdout is not None
    code = child.wait(60)
    return code, json.loads(child.stdout.read())


@pytest.fixture
def held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Child]:
    """A repo whose first run is in its step."""
    marks = tmp_path / "marks"
    marks.mkdir()
    repo = project(tmp_path, monkeypatch, HOLD.format(marks=marks), kill_grace="1s")
    touch(repo)
    child = start(repo)
    wait_for(marks / "up")
    return repo, marks, child


def test_a_second_run_is_refused_busy_after_its_wait_and_leaves_no_record(
    held: tuple[Path, Path, Child], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, marks, first = held
    (before,) = record_dirs(ID)
    began = time.monotonic()
    document, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0.5s", code=20)
    assert time.monotonic() - began < 20
    assert document["error"]["code"] == "refused" and document["error"]["reason"] == "busy"
    assert record_dirs(ID) == [before]
    holder = document["error"]["details"]["holder"]
    assert holder["run_id"] == before.name and holder["alive"] is True
    assert isinstance(holder["session_id"], int)
    (marks / "go").write_text("")
    assert finish(first)[0] == 0


def test_a_zero_wait_does_not_wait(
    held: tuple[Path, Path, Child], capsys: pytest.CaptureFixture[str]
) -> None:
    _, marks, first = held
    began = time.monotonic()
    document, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0", code=20)
    assert time.monotonic() - began < 5
    assert document["error"]["reason"] == "busy"
    (marks / "go").write_text("")
    finish(first)


def test_lock_wait_from_the_config_is_the_default(
    held: tuple[Path, Path, Child], capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.run_util import configure

    _, marks, first = held
    configure({ID: {"enabled": True}}, lock_wait="0")
    began = time.monotonic()
    verify(capsys, "run", "--tier", "lite", code=20)
    assert time.monotonic() - began < 5
    (marks / "go").write_text("")
    finish(first)


@needs_proc
def test_a_waiting_run_goes_on_when_the_first_finishes(
    held: tuple[Path, Path, Child],
) -> None:
    repo, marks, first = held
    second = start(repo, "--wait", "60s")
    wait_until_waiting(second, repo)
    assert second.poll() is None  # waiting, not refused
    (marks / "go").write_text("")
    assert finish(first)[0] == 0
    code, document = finish(second)
    assert code == 0 and document["result"] == "pass"
    assert len(record_dirs(ID)) == 2


@needs_proc
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_ends_the_wait_as_interrupted_with_no_record(
    signum: signal.Signals, held: tuple[Path, Path, Child]
) -> None:
    repo, marks, first = held
    (before,) = record_dirs(ID)
    second = start(repo, "--wait", "120s")
    wait_until_waiting(second, repo)
    assert second.poll() is None
    second.signal_group(signum)
    code, document = finish(second)
    assert code == 12
    schema_util.assert_valid("cli/error", document)
    assert document["error"]["code"] == "interrupted"  # type: ignore[index]
    assert record_dirs(ID) == [before]
    (marks / "go").write_text("")
    assert finish(first)[0] == 0  # the first run is not disturbed


def test_a_linked_worktree_runs_while_the_main_tree_is_busy(
    held: tuple[Path, Path, Child], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, marks, first = held
    commit_all(repo, "declaration and change")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-b", "side", str(linked))
    (marks / "go").write_text("")  # the linked tree's step does not wait
    second = start(linked, "--wait", "0", "--scope", "all")
    code, document = finish(second)
    assert code == 0 and document["tree"] == str(linked)
    finish(first)


def test_a_symlinked_path_to_the_tree_is_the_same_tree(
    held: tuple[Path, Path, Child], tmp_path: Path
) -> None:
    repo, marks, first = held
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    code, document = finish(start(alias, "--wait", "0"))
    assert code == 20 and document["error"]["reason"] == "busy"  # type: ignore[index]
    (marks / "go").write_text("")
    finish(first)


def test_the_tree_option_names_the_same_tree(
    held: tuple[Path, Path, Child], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, marks, first = held
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--wait", "0", "--tree", str(repo / "."), code=20
    )
    assert document["error"]["reason"] == "busy"
    (marks / "go").write_text("")
    finish(first)


def test_a_dry_run_takes_no_lock_and_writes_nothing(
    held: tuple[Path, Path, Child], capsys: pytest.CaptureFixture[str]
) -> None:
    _, marks, first = held
    before = record_dirs(ID)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=0)
    assert document["dry_run"] is True
    assert record_dirs(ID) == before
    (marks / "go").write_text("")
    finish(first)


def test_a_dry_run_creates_no_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, QUICK)
    touch(repo)
    verify(capsys, "run", "--tier", "lite", "--dry-run")
    assert not state_root().exists()


def test_a_repo_that_is_not_enabled_takes_no_lock_and_creates_no_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, QUICK, enabled=False)
    document, _ = verify(capsys, "run", "--tier", "lite", code=10)
    assert document["reason"] == "not_enabled"
    assert not state_root().exists()


def test_the_lock_is_free_again_after_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, QUICK)
    touch(repo)
    verify(capsys, "run", "--tier", "lite")
    (file,) = (state_root() / "locks").iterdir()
    assert file.stat().st_mode & 0o777 == 0o600 and file.read_bytes() == b""
    verify(capsys, "run", "--tier", "lite", "--wait", "0")


@needs_proc
def test_a_step_left_behind_by_a_killed_run_refuses_the_next_run_until_it_ends(
    held: tuple[Path, Path, Child], capsys: pytest.CaptureFixture[str]
) -> None:
    repo, marks, first = held
    (before,) = record_dirs(ID)
    (lock_file,) = (state_root() / "locks").iterdir()
    entry = json.loads(lock_file.read_bytes())
    assert entry["run_id"] == before.name and step_alive(entry["session_id"], entry["start_time"])
    first.kill()  # SIGKILL of verifyctl only: the step ignores the SIGTERM it is sent
    first.wait(30)
    time.sleep(0.3)
    assert step_alive(entry["session_id"], entry["start_time"])

    document, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0", code=20)
    assert document["error"]["reason"] == "stale_step"
    assert before.name in document["error"]["message"]
    assert document["error"]["details"]["holder"] == {
        "run_id": before.name,
        "session_id": entry["session_id"],
        "alive": True,
    }
    assert str(entry["session_id"]) in document["error"]["message"]
    assert step_alive(entry["session_id"], entry["start_time"])  # never signalled
    assert record_dirs(ID) == [before]

    (marks / "go").write_text("")
    deadline = time.monotonic() + 30
    while step_alive(entry["session_id"], entry["start_time"]):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    verify(capsys, "run", "--tier", "lite", "--wait", "0")  # gone: the entry is discarded
    assert len(record_dirs(ID)) == 2


def test_lock_module_key_is_shared_with_the_run(
    held: tuple[Path, Path, Child],
) -> None:
    repo, marks, first = held
    (file,) = (state_root() / "locks").iterdir()
    assert file.name == f"{lock.tree_key(str(repo))}.lock"
    (marks / "go").write_text("")
    finish(first)


TWO = """\
version: 1
lite:
  - {name: first, run: ['true']}
  - {name: second, run: ['true']}
"""


def test_the_end_of_run_prune_gets_the_runs_own_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The run holds the lock of its tree while it prunes: without its lease the prune would
    find the lock held and keep an old incomplete record of the same tree."""
    repo = project(tmp_path, monkeypatch, QUICK)
    touch(repo)
    old = add_run(state_root(), timedelta(days=400), repo=ID, tree=str(repo), **incomplete())
    verify(capsys, "run", "--tier", "lite")
    assert not old.exists()
    assert len(record_dirs(ID)) == 1


def test_a_step_that_could_not_be_stopped_ends_the_run_and_keeps_its_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, TWO)
    touch(repo)
    called: list[str] = []

    def stuck(self: StepRunner, step: Step, context: object, **kw: Any) -> StepResult:
        called.append(step.name)
        kw["observer"].started(StepProcess(4242, 7, "boot"))
        return StepResult(
            StepStatus.ERROR,
            error="processes of the step could not be stopped",
            left_behind=True,
            cause=StepCause.NOT_STOPPED,
        )

    monkeypatch.setattr(StepRunner, "run", stuck)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert called == ["first"]
    assert [step["status"] for step in document["steps"]] == ["error", "not_run"]
    assert [step["cause"] for step in document["steps"]] == ["not_stopped", None]
    (file,) = (state_root() / "locks").iterdir()
    assert json.loads(file.read_bytes())["session_id"] == 4242  # kept for the next run to find


def test_a_lock_entry_that_cannot_be_written_kills_the_step_and_is_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    command = f"echo $$ > {marks}/pid; sleep 60"
    sleeper = f"version: 1\nlite:\n  - name: long\n    run: [sh, -c, '{command}']\n"
    repo = project(tmp_path, monkeypatch, sleeper)
    touch(repo)

    def refuse(self: lock.Lease, run_id: str, process: StepProcess) -> None:
        raise VerifyctlError(ErrorCode.INTERNAL, "cannot record the step")

    monkeypatch.setattr(lock.Lease, "record_step", refuse)
    document, _ = verify(capsys, "run", "--tier", "lite", code=1)
    assert document["error"]["code"] == "internal"
    pid_file = marks / "pid"
    if pid_file.exists() and pid_file.read_text().strip():
        pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)  # no step is left running
    (run_dir,) = record_dirs(ID)
    assert json.loads((run_dir / "record.json").read_text())["reason"] == "incomplete"
