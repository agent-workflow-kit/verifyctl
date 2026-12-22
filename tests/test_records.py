"""interface.md, Records and logs: run directories, record.json, log.jsonl and --output."""

from __future__ import annotations

import json
import os
import stat
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.record_util import NOW, REPO, failed, incomplete, result, runs_dir, step
from verifyctl import records
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import SubprocessGateway


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "verifyctl"


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def read(run: records.RunDir) -> dict[str, object]:
    return json.loads((Path(run.path) / "record.json").read_text(encoding="ascii"))


@pytest.mark.parametrize("umask", [0o000, 0o777])
def test_the_run_directory_and_record_are_private(root: Path, umask: int) -> None:
    old = os.umask(umask)
    try:
        with records.create_run(root, REPO, NOW) as run:
            run.write(result(run.run_id))
    finally:
        os.umask(old)
    path = Path(run.path)
    assert path.parent == runs_dir(root)
    assert path.name == run.run_id
    assert run.run_id.startswith("20261221T140000Z-")
    assert len(path.parent.name) == 16
    assert mode(path) == 0o700
    assert mode(path / "record.json") == 0o600
    assert os.listdir(path) == ["record.json"]
    schema_util.assert_valid("cli/run", read(run))


def test_a_run_id_collision_takes_a_new_id(root: Path) -> None:
    suffixes = iter(["aaaaaa", "aaaaaa", "aaaaaa", "bbbbbb"])
    with records.create_run(root, REPO, NOW, suffix=lambda: next(suffixes)) as first:
        first.write(result(first.run_id))
    with records.create_run(root, REPO, NOW, suffix=lambda: next(suffixes)) as second:
        pass
    assert (first.run_id[-6:], second.run_id[-6:]) == ("aaaaaa", "aaaaab")
    assert read(first)["run_id"] == first.run_id


def test_a_run_started_in_the_same_second_gets_a_larger_id(root: Path) -> None:
    # The id breaks ties between runs of one second (find_last, prune): a later run must not
    # sort before an earlier one because its random suffix happened to be smaller.
    suffixes = iter(["mmmmmm", "aaaaaa"])
    with records.create_run(root, REPO, NOW, suffix=lambda: next(suffixes)) as first:
        pass
    with records.create_run(root, REPO, NOW, suffix=lambda: next(suffixes)) as second:
        pass
    assert (first.run_id[-6:], second.run_id[-6:]) == ("mmmmmm", "mmmmmn")
    with records.create_run(root, REPO, NOW, suffix=lambda: "aaaaaa") as third:
        pass
    assert third.run_id[-6:] == "mmmmmo"


def test_many_runs_of_one_second_are_ordered_as_made(root: Path) -> None:
    ids = []
    for _ in range(60):
        with records.create_run(root, REPO, NOW) as run:
            ids.append(run.run_id)
    assert ids == sorted(ids)
    assert len(set(ids)) == 60


def test_a_run_of_another_second_is_not_held_to_the_ids_of_this_one(root: Path) -> None:
    with records.create_run(root, REPO, NOW, suffix=lambda: "zzzzzz"):
        pass
    with records.create_run(root, REPO, NOW + timedelta(seconds=1), suffix=lambda: "aaaaaa") as run:
        assert run.run_id.endswith("aaaaaa")


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_something_else_of_the_name_counts_as_a_collision(root: Path, kind: str) -> None:
    runs_dir(root).mkdir(parents=True, mode=0o700)
    for path in [root, root / "runs", runs_dir(root)]:
        path.chmod(0o700)
    taken = runs_dir(root) / "20261221T140000Z-aaaaaa"
    if kind == "file":
        taken.write_text("keep")
    else:
        taken.symlink_to(root.parent)
    with records.create_run(root, REPO, NOW, suffix=lambda: "aaaaaa") as run:
        assert run.run_id.endswith("aaaaab")


def test_collisions_do_not_loop_for_ever(root: Path) -> None:
    with records.create_run(root, REPO, NOW, suffix=lambda: "zzzzzz"):
        pass
    with pytest.raises(VerifyctlError) as raised:
        records.create_run(root, REPO, NOW, suffix=lambda: "aaaaaa")
    assert raised.value.code is ErrorCode.INTERNAL


def test_each_write_replaces_the_record(root: Path) -> None:
    with records.create_run(root, REPO, NOW) as run:
        run.write(result(run.run_id, **incomplete()))
        assert read(run)["reason"] == "incomplete"
        run.write(result(run.run_id, **failed()))
    assert read(run)["reason"] == "step_failed"
    assert os.listdir(run.path) == ["record.json"]


@pytest.mark.parametrize("where", ["write", "fsync", "replace"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError(28, "No space left on device")])
def test_an_interrupted_write_leaves_the_old_record(
    root: Path, monkeypatch: pytest.MonkeyPatch, where: str, error: BaseException
) -> None:
    with records.create_run(root, REPO, NOW) as run:
        run.write(result(run.run_id, **incomplete()))
        before = (Path(run.path) / "record.json").read_bytes()
        real = os.write

        def stop(*args: object, **kwargs: object) -> None:
            if where == "write":
                real(args[0], bytes(args[1])[:10])  # type: ignore[arg-type]
            raise error

        with monkeypatch.context() as patched:
            patched.setattr(os, where, stop)
            expected = KeyboardInterrupt if error is KeyboardInterrupt else VerifyctlError
            with pytest.raises(expected):
                run.write(result(run.run_id))
    assert (Path(run.path) / "record.json").read_bytes() == before
    assert os.listdir(run.path) == ["record.json"]


def test_a_short_write_is_finished(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data[:7])))
    with records.create_run(root, REPO, NOW) as run:
        run.write(result(run.run_id))
    assert read(run)["run_id"] == run.run_id


_KILLED = """
import os, signal, sys
from tests.record_util import NOW, REPO, incomplete, result
from verifyctl import records

with records.create_run(sys.argv[1], REPO, NOW) as run:
    run.write(result(run.run_id, **incomplete()))
    os.replace = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
    run.write(result(run.run_id))
"""


def test_a_killed_writer_leaves_the_old_record(root: Path) -> None:
    repo = str(Path(__file__).resolve().parent.parent)
    env = {**os.environ, "PYTHONPATH": repo}
    done = SubprocessGateway().run(
        [sys.executable, "-c", _KILLED, str(root)], env=env, cwd=repo, timeout=60
    )
    assert done.returncode == -9, done.stderr
    (run,) = runs_dir(root).iterdir()
    assert json.loads((run / "record.json").read_bytes())["reason"] == "incomplete"


@pytest.mark.parametrize(
    "over",
    [
        {"schema_version": 2},
        {"result": "pass", "reason": "step_failed"},
        {"result": "pass", "steps": []},
        {"result": "pass", "steps": [step("fail")]},
        {"result": "fail", "reason": "no_changes"},
        {"result": "not_declared", "reason": None},
        {"commit": "abc"},
        {"started": "yesterday"},
        {"duration_s": float("nan")},
        {"duration_s": -1},
        {"dirty": 0},
        {"extra": 1},
    ],
)
def test_a_result_off_the_schema_is_not_written(root: Path, over: dict[str, object]) -> None:
    with records.create_run(root, REPO, NOW) as run:
        with pytest.raises(VerifyctlError) as raised:
            run.write(result(run.run_id, **over))
    assert raised.value.code is ErrorCode.INTERNAL
    assert os.listdir(run.path) == []


@pytest.mark.parametrize("over", [{"run_id": "20261221T140000Z-zzzzzz"}, {"repo": "host/other"}])
def test_a_record_of_another_run_is_not_written(root: Path, over: dict[str, object]) -> None:
    with records.create_run(root, REPO, NOW) as run:
        with pytest.raises(ValueError):
            run.write({**result(run.run_id), **over})


def test_untrusted_text_survives(root: Path) -> None:
    odd = "\u00e9 \u202e \udcff \n \x00 $(rm -rf /) " + "x" * 100_000
    with records.create_run(root, REPO, NOW) as run:
        run.write(result(run.run_id, tree=odd, steps=[{**step(), "argv": [odd, ""]}]))
    data = (Path(run.path) / "record.json").read_bytes()
    assert data.isascii()
    record = records.parse_record(data)
    assert record is not None and record["tree"] == odd


@pytest.mark.parametrize(
    "data",
    [b"", b"{", b"[]", b"null", b"\xff", b"[" * 100_000, b'{"schema_version": 1}', b"1" * 10_000],
)
def test_broken_bytes_are_not_a_record(data: bytes) -> None:
    assert records.parse_record(data) is None


@pytest.mark.parametrize(
    "over, clean",
    [
        ({}, True),
        (failed(), False),
        (incomplete(), False),
        ({"commit": None, "base": None}, False),
        ({"dirty": True}, False),
        ({"changed_during_run": True}, False),
        ({"scope": {**result()["scope"], "coverage": "partial"}}, False),
    ],
)
def test_clean_pass(over: dict[str, Any], clean: bool) -> None:
    assert records.is_clean_pass(result(**over)) is clean


def test_the_log_gets_one_line_per_call(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    writes: list[bytes] = []
    real = os.write

    def spy(fd: int, data: bytes) -> int:
        writes.append(bytes(data))
        return real(fd, data)

    old = os.umask(0o000)
    try:
        monkeypatch.setattr(os, "write", spy)
        statuses = ["pass", "fail", "timeout", "error", "interrupted", "not_run"]
        steps = [step(status) for status in statuses]
        records.log_run(root, result(**failed(steps=steps)), NOW)
        records.log_prune(root, 3, NOW + timedelta(seconds=1))
    finally:
        os.umask(old)
    lines = (root / "log.jsonl").read_bytes().splitlines(keepends=True)
    assert lines == writes
    first, second = (json.loads(line) for line in lines)
    assert (first["event"], first["steps"], first["failed"], first["coverage"]) == (
        "run",
        6,
        4,
        "all",
    )
    assert second == {"ts": "2026-12-21T14:00:01Z", "event": "prune", "removed": 3}
    assert "tree" not in first
    schema_util.assert_valid("log", first)
    schema_util.assert_valid("log", second)
    assert mode(root / "log.jsonl") == 0o600


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
def test_the_log_is_only_appended_to_a_regular_file(root: Path, kind: str) -> None:
    root.mkdir(parents=True, mode=0o700)
    victim = root.parent / "victim"
    victim.write_text("keep")
    log = root / "log.jsonl"
    if kind == "symlink":
        log.symlink_to(victim)
    elif kind == "fifo":
        os.mkfifo(log)
    else:
        log.mkdir()
    with pytest.raises(VerifyctlError) as raised:
        records.log_prune(root, 1, NOW)
    assert raised.value.code is ErrorCode.INTERNAL
    assert victim.read_text() == "keep"


def test_a_torn_line_does_not_swallow_the_next(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records.log_prune(root, 1, NOW)
    real = os.write
    with monkeypatch.context() as patched:
        patched.setattr(os, "write", lambda fd, data: real(fd, bytes(data[:7])))
        with pytest.raises(VerifyctlError):
            records.log_prune(root, 2, NOW)
    records.log_prune(root, 3, NOW)
    records.log_prune(root, 4, NOW)
    lines = (root / "log.jsonl").read_bytes().split(b"\n")
    assert lines[1] == b'{"ts":"'
    assert [json.loads(lines[n])["removed"] for n in (0, 2, 3)] == [1, 3, 4]
    assert lines[4:] == [b""]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_a_log_that_cannot_be_read_is_appended_to(root: Path) -> None:
    root.mkdir(parents=True, mode=0o700)
    log = root / "log.jsonl"
    log.touch()
    log.chmod(0o200)
    records.log_prune(root, 1, NOW)
    assert mode(log) == 0o600
    assert json.loads(log.read_bytes())["removed"] == 1


# --- --output ---


@pytest.mark.parametrize("kind", ["nothing", "file", "symlink", "dangling"])
def test_clearing_the_output_removes_the_old_result(tmp_path: Path, kind: str) -> None:
    target = tmp_path / "target"
    target.write_text("old pass")
    output = tmp_path / "out.json"
    if kind == "file":
        output.write_text("old pass")
    elif kind != "nothing":
        output.symlink_to(target if kind == "symlink" else tmp_path / "none")
    records.clear_output(str(output))
    assert not os.path.lexists(output)
    assert target.read_text() == "old pass"


@pytest.mark.parametrize("kind", ["directory", "fifo", "under_a_file", "trailing_slash"])
def test_an_output_that_cannot_be_cleared_is_a_usage_error(tmp_path: Path, kind: str) -> None:
    output = str(tmp_path / "out")
    if kind == "directory":
        os.mkdir(output)
    elif kind == "fifo":
        os.mkfifo(output)
    else:
        (tmp_path / "out").write_text("old")
        output += "/x" if kind == "under_a_file" else "/"
    with pytest.raises(VerifyctlError) as raised:
        records.clear_output(output)
    assert raised.value.code is ErrorCode.USAGE
    assert os.path.lexists(tmp_path / "out")


def test_an_output_that_may_not_be_removed_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "out").write_text("old")

    def refuse(path: str, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "unlink", refuse)
    with pytest.raises(VerifyctlError) as raised:
        records.clear_output(str(tmp_path / "out"))
    assert raised.value.code is ErrorCode.USAGE


def test_writing_the_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "d"
    directory.mkdir()
    monkeypatch.chdir(directory)
    records.write_output("out.json", {"a": "\u00e9"})
    assert (directory / "out.json").read_bytes() == b'{"a":"\\u00e9"}\n'
    assert mode(directory / "out.json") == 0o600
    assert os.listdir(directory) == ["out.json"]


def test_writing_the_output_replaces_a_link_and_not_its_target(tmp_path: Path) -> None:
    (tmp_path / "target").write_text("keep")
    (tmp_path / "out").symlink_to(tmp_path / "target")
    records.write_output(str(tmp_path / "out"), {})
    assert not (tmp_path / "out").is_symlink()
    assert (tmp_path / "target").read_text() == "keep"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
@pytest.mark.parametrize("fails", [False, True])
def test_writing_the_output_in_a_directory_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    directory = tmp_path / "d"
    directory.mkdir()
    (directory / "out").write_text("old")

    def stop(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    if fails:
        monkeypatch.setattr(os, "replace", stop)
    directory.chmod(0o300)
    try:
        if fails:
            with pytest.raises(VerifyctlError) as raised:
                records.write_output(str(directory / "out"), {})
            assert raised.value.code is ErrorCode.INTERNAL
        else:
            records.write_output(str(directory / "out"), {})
    finally:
        directory.chmod(0o700)
    assert os.listdir(directory) == ["out"]
    assert (directory / "out").read_text() == ("old" if fails else "{}\n")
    assert fails or mode(directory / "out") == 0o600


@pytest.mark.parametrize("kind", ["no_parent", "fifo", "interrupted"])
def test_an_output_that_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    directory = tmp_path / "d"
    directory.mkdir()
    output = directory / "out"
    if kind == "no_parent":
        output = tmp_path / "none" / "out"
    elif kind == "fifo":
        os.mkfifo(output)
    else:

        def stop(*args: object, **kwargs: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "replace", stop)
    with pytest.raises(VerifyctlError) as raised:
        records.write_output(str(output), {})
    assert raised.value.code is ErrorCode.INTERNAL
    assert os.listdir(directory) == (["out"] if kind == "fifo" else [])
