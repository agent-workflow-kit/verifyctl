"""``verifyctl run`` and the tree lock, with real processes."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from tests import schema_util
from tests.git_util import commit_all, git
from tests.proc_util import needs_proc
from tests.run_util import ID, project, record_dirs, state_root, touch, verify
from verifyctl import lock
from verifyctl.gateway import Child, ChildSpec, SubprocessGateway, step_alive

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


def test_a_waiting_run_goes_on_when_the_first_finishes(
    held: tuple[Path, Path, Child],
) -> None:
    repo, marks, first = held
    second = start(repo, "--wait", "60s")
    time.sleep(0.5)
    assert second.poll() is None  # waiting, not refused
    (marks / "go").write_text("")
    assert finish(first)[0] == 0
    code, document = finish(second)
    assert code == 0 and document["result"] == "pass"
    assert len(record_dirs(ID)) == 2


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_ends_the_wait_as_interrupted_with_no_record(
    signum: signal.Signals, held: tuple[Path, Path, Child]
) -> None:
    repo, marks, first = held
    (before,) = record_dirs(ID)
    second = start(repo, "--wait", "120s")
    time.sleep(1.0)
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
