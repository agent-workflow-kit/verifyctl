"""interface.md, prune: what is deleted and, more so, what never is."""

from __future__ import annotations

import errno
import json
import os
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.record_util import NOW, REPO, add_run, failed, incomplete, runs_dir
from verifyctl import cli, records
from verifyctl.errors import ErrorCode, VerifyctlError

DAY = timedelta(days=1)
MONTH = 30 * 86400.0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "verifyctl"


def prune(root: Path, older_than: float = MONTH, **kwargs: object) -> records.Pruned:
    return records.prune(root, older_than, NOW, **kwargs)  # type: ignore[arg-type]


def removed(pruned: records.Pruned) -> list[str]:
    return [run_id for run_id, _ in pruned.removed]


def test_expired_runs_go_with_their_logs(root: Path) -> None:
    old = add_run(root, 40 * DAY, **failed())
    (old / "changed-files").write_bytes(b"a\0")
    (old / ".record.json.leftover.tmp").write_bytes(b"{")
    young = add_run(root, DAY, **failed())
    pruned = prune(root)
    assert pruned.removed == [(old.name, REPO)]
    assert pruned.kept == 1
    assert not old.exists()
    assert sorted(os.listdir(young)) == ["001-step-1.log", "record.json"]
    assert runs_dir(root).is_dir()


def test_age_is_longer_than_not_equal(root: Path) -> None:
    add_run(root, 30 * DAY, **failed())
    assert removed(prune(root)) == []
    assert len(removed(prune(root, MONTH - 1))) == 1


def test_the_newest_clean_pass_of_each_repo_and_tier_is_kept(root: Path) -> None:
    other = "local/notes"
    gone = [
        add_run(root, 90 * DAY),
        add_run(root, 80 * DAY, tier="full"),
        add_run(root, 40 * DAY, dirty=True),  # newer, but no clean pass
        add_run(root, 41 * DAY, **failed()),
    ]
    stays = [
        add_run(root, 60 * DAY),
        add_run(root, 70 * DAY, tier="full"),
        add_run(root, 99 * DAY, repo=other),
    ]
    pruned = prune(root)
    assert sorted(removed(pruned)) == sorted(p.name for p in gone)
    assert pruned.kept == 3
    assert all(p.is_dir() for p in stays)


def test_a_pass_without_an_end_is_not_the_kept_clean_pass(root: Path) -> None:
    unfinished = add_run(root, 40 * DAY, finished=None, duration_s=None)
    genuine = add_run(root, 60 * DAY)
    pruned = prune(root)
    assert removed(pruned) == [unfinished.name]  # ``last`` skips it, so it is no clean pass
    assert genuine.is_dir()


def test_a_young_clean_pass_lets_the_old_one_go(root: Path) -> None:
    old = add_run(root, 40 * DAY)
    add_run(root, DAY)
    assert removed(prune(root)) == [old.name]


def test_an_incomplete_record_that_does_not_run_goes(root: Path) -> None:
    run = add_run(root, 40 * DAY, **incomplete())
    asked: list[str] = []
    pruned = prune(root, running=lambda record: asked.append(record["run_id"]) and False)
    assert asked == [run.name]
    assert removed(pruned) == [run.name]


def test_a_run_that_finishes_while_it_is_asked_about_is_read_again(root: Path) -> None:
    run = add_run(root, 40 * DAY, **incomplete())

    def finish(record: dict[str, object]) -> bool:
        done = {**record, "result": "pass", "reason": None, "finished": record["started"]}
        done["duration_s"] = 1.0
        done["steps"] = [{**record["steps"][0], "status": "pass"}]  # type: ignore[index]
        (run / "record.json").write_text(json.dumps(done))
        return False

    assert removed(prune(root, running=finish)) == []  # now the newest clean pass


@pytest.mark.parametrize(
    "data",
    [
        b'{"schema_version": 2, "anything": true}',
        b'{"schema_version": 1}',
        b"{",
        b"",
        b"x" * (records.MAX_RECORD_BYTES + 1),
    ],
    ids=["newer", "partial", "garbled", "empty", "huge"],
)
def test_a_record_that_is_not_understood_stays(root: Path, data: bytes) -> None:
    run = add_run(root, 40 * DAY, **failed())
    (run / "record.json").write_bytes(data)
    pruned = prune(root)
    assert (removed(pruned), pruned.kept) == ([], 1)
    assert (run / "001-step-1.log").exists()


@pytest.mark.parametrize("field", ["run_id", "repo"])
def test_a_record_in_the_wrong_place_stays(root: Path, field: str) -> None:
    run = add_run(root, 40 * DAY, **failed())
    document = json.loads((run / "record.json").read_bytes())
    document[field] = "20200101T000000Z-aaaaaa" if field == "run_id" else "host/other"
    (run / "record.json").write_text(json.dumps(document))
    assert removed(prune(root)) == []


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_a_record_that_is_no_regular_file_is_not_read(
    root: Path, tmp_path: Path, kind: str
) -> None:
    run = add_run(root, 40 * DAY, **failed())
    outside = tmp_path / "record.json"
    os.rename(run / "record.json", outside)
    if kind == "symlink":
        (run / "record.json").symlink_to(outside)
    else:
        os.mkfifo(run / "record.json")
    assert removed(prune(root)) == []
    assert outside.exists()


def test_a_directory_without_a_record_waits_a_day(root: Path) -> None:
    with records.create_run(root, REPO, NOW - timedelta(hours=23)) as young:
        pass
    with records.create_run(root, REPO, NOW - 2 * DAY) as old:
        pass
    pruned = prune(root, 1.0)
    assert pruned.removed == [(old.run_id, None)]
    assert Path(young.path).is_dir()
    assert removed(prune(root, MONTH)) == []


def test_an_impossible_date_in_a_name_stays(root: Path) -> None:
    add_run(root, DAY, **failed())
    odd = runs_dir(root) / "20269999T999999Z-aaaaaa"
    odd.mkdir(mode=0o700)
    assert removed(prune(root)) == []
    assert odd.is_dir()


def test_a_run_with_a_directory_inside_stays_whole(root: Path) -> None:
    run = add_run(root, 40 * DAY, **failed())
    (run / "sub").mkdir()
    (run / "sub" / "file").write_text("keep")
    assert removed(prune(root)) == []
    assert sorted(os.listdir(run)) == ["001-step-1.log", "record.json", "sub"]


def test_links_inside_a_run_are_removed_and_not_followed(root: Path, tmp_path: Path) -> None:
    run = add_run(root, 40 * DAY, **failed())
    (tmp_path / "victim").mkdir()
    (tmp_path / "victim" / "file").write_text("keep")
    (run / "002-x.log").symlink_to(tmp_path / "victim")
    (run / "003-y.log").symlink_to(tmp_path / "victim" / "file")
    assert removed(prune(root)) == [run.name]
    assert (tmp_path / "victim" / "file").read_text() == "keep"


def _victim(tmp_path: Path, root: Path) -> Path:
    """A complete expired run moved outside the state tree."""
    run = add_run(root, 40 * DAY, **failed())
    outside = tmp_path / "outside" / run.name
    outside.parent.mkdir(mode=0o700)
    shutil.move(run, outside)
    return outside


def test_a_linked_run_directory_is_not_entered(root: Path, tmp_path: Path) -> None:
    outside = _victim(tmp_path, root)
    (runs_dir(root) / outside.name).symlink_to(outside)
    pruned = prune(root)
    assert (removed(pruned), pruned.kept) == ([], 1)
    assert sorted(os.listdir(outside)) == ["001-step-1.log", "record.json"]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("kind", ["writable", "symlink", "file"])
def test_an_unsafe_repo_directory_stops_the_prune_before_any_deletion(
    root: Path, tmp_path: Path, kind: str, dry_run: bool
) -> None:
    repos = sorted([REPO, "local/notes"], key=records.state_key)
    first = add_run(root, 40 * DAY, repo=repos[0], **failed())  # would be deleted first
    add_run(root, 40 * DAY, repo=repos[1], **failed())
    bad = runs_dir(root, repos[1])
    if kind == "writable":
        bad.chmod(0o777)
    else:
        os.rename(bad, tmp_path / "moved")
        if kind == "symlink":
            bad.symlink_to(tmp_path / "moved")
        else:
            bad.write_text("keep")
    with pytest.raises(VerifyctlError) as raised:
        prune(root, dry_run=dry_run)
    assert raised.value.code is ErrorCode.INTERNAL
    assert str(bad) in raised.value.message
    assert first.is_dir()
    assert not (root / "log.jsonl").exists()


def test_an_error_on_a_repo_directory_is_not_swallowed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_run(root, 40 * DAY, **failed())
    real = os.open

    def full(path: str, *args: int, **kwargs: int) -> int:
        if path == records.state_key(REPO):
            raise OSError(errno.EMFILE, "Too many open files")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", full)
    with pytest.raises(VerifyctlError) as raised:
        prune(root)
    assert records.state_key(REPO) in raised.value.message


def test_a_run_that_cannot_be_deleted_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = Path(os.environ["XDG_STATE_HOME"]) / "verifyctl"
    repos = sorted([REPO, "local/notes"], key=records.state_key)
    stuck = add_run(root, 10_000 * DAY, repo=repos[0], **failed())
    gone = [add_run(root, 10_000 * DAY, repo=repo, **failed()) for repo in repos]
    stuck_inode = stuck.stat().st_ino
    real = os.unlink

    def refuse(path: str, *, dir_fd: int | None = None) -> None:
        if dir_fd is not None and os.fstat(dir_fd).st_ino == stuck_inode:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refuse)
    assert cli.main(["prune", "--json"]) == 0
    out = capsys.readouterr()
    result = json.loads(out.out)
    assert sorted(r["run_id"] for r in result["removed"]) == sorted(p.name for p in gone)
    assert result["kept"] == 1
    assert out.err == f"verifyctl: warning: cannot delete {stuck}: Operation not permitted\n"
    assert not any(p.exists() for p in gone)
    # The prune after a run logs what it did remove.
    add_run(root, 10_000 * DAY, repo=repos[0], **failed())
    records.prune_after_run(root, repos[0], MONTH, NOW)
    last = (root / "log.jsonl").read_text().splitlines()[-1]
    assert json.loads(last)["removed"] == 1


# G
def test_the_record_is_deleted_first(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = add_run(root, 40 * DAY, **failed())
    listdir, unlink = os.listdir, os.unlink

    def refuse_logs(path: str, *, dir_fd: int | None = None) -> None:
        if path.endswith(".log"):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        unlink(path, dir_fd=dir_fd)

    # The log sorts before the record, so only the record-first rule deletes the record.
    monkeypatch.setattr(os, "listdir", lambda path: sorted(listdir(path)))
    monkeypatch.setattr(os, "unlink", refuse_logs)
    pruned = prune(root)
    assert (removed(pruned), pruned.kept) == ([], 1)
    assert listdir(run) == ["001-step-1.log"]


@pytest.mark.parametrize("level", ["verifyctl", "runs"])
def test_a_linked_state_tree_is_refused(root: Path, tmp_path: Path, level: str) -> None:
    add_run(root, 40 * DAY, **failed())
    path = root if level == "verifyctl" else root / "runs"
    os.rename(path, tmp_path / "moved")
    path.symlink_to(tmp_path / "moved")
    with pytest.raises(VerifyctlError) as raised:
        prune(root)
    assert raised.value.code is ErrorCode.INTERNAL
    assert len(list((tmp_path / "moved").rglob("record.json"))) == 1


def test_a_run_others_can_write_stays(root: Path) -> None:
    run = add_run(root, 40 * DAY, **failed())
    run.chmod(0o777)
    assert removed(prune(root)) == []
    assert (run / "record.json").exists()


def test_another_users_state_is_refused(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_run(root, 40 * DAY, **failed())
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    with pytest.raises(VerifyctlError):
        prune(root)


@pytest.mark.parametrize(
    "name", ["notes", "20260101T000000Z-AAAAAA", "20260101T000000Z-aaaaaa\n", "-rf", "\udcff"]
)
def test_other_names_are_left_alone(root: Path, name: str) -> None:
    add_run(root, DAY, **failed())
    for parent in [runs_dir(root), root / "runs"]:
        (parent / name).mkdir(mode=0o700)
        (parent / name / "file").write_text("keep")
    pruned = prune(root, 1.0)
    assert len(pruned.removed) == 1
    for parent in [runs_dir(root), root / "runs"]:
        assert (parent / name / "file").exists()


@pytest.mark.parametrize("parts", [(), ("runs",)])
def test_with_no_state_nothing_is_made(root: Path, parts: tuple[str, ...]) -> None:
    if parts:
        root.joinpath(*parts).mkdir(parents=True, mode=0o700)
        root.chmod(0o700)
    pruned = prune(root)
    assert (pruned.removed, pruned.kept) == ([], 0)
    assert root.exists() is bool(parts)


def test_a_dry_run_changes_nothing(root: Path) -> None:
    run = add_run(root, 40 * DAY, **failed())
    directories = [root, root / "runs", runs_dir(root), run]
    for directory in directories:
        directory.chmod(0o755)
    pruned = prune(root, dry_run=True)
    assert removed(pruned) == [run.name]
    assert sorted(os.listdir(run)) == ["001-step-1.log", "record.json"]
    assert [d.stat().st_mode & 0o777 for d in directories] == [0o755] * 4
    assert not (root / "log.jsonl").exists()


@pytest.mark.parametrize("step", ["listdir", "unlink", "rmdir"])
def test_another_pruner_at_the_same_time(
    root: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The other one finishes just before this one's first call of ``step``."""
    add_run(root, 40 * DAY, **failed())
    add_run(root, 41 * DAY, **failed())
    keep = add_run(root, 50 * DAY)
    real = getattr(os, step)
    others: list[records.Pruned] = []

    def interleaved(*args: object, **kwargs: object) -> object:
        monkeypatch.setattr(os, step, real)
        others.append(prune(root))
        return real(*args, **kwargs)

    monkeypatch.setattr(os, step, interleaved)
    mine = prune(root)
    assert len(removed(mine) + removed(others[0])) == 2  # each counted once
    assert os.listdir(runs_dir(root)) == [keep.name]


def test_pruning_one_repo(root: Path) -> None:
    mine = add_run(root, 40 * DAY, **failed())
    other = add_run(root, 40 * DAY, repo="local/notes", **failed())
    records.prune_after_run(root, REPO, MONTH, NOW)
    assert not mine.exists()
    assert other.exists()
    line = json.loads((root / "log.jsonl").read_text())
    assert (line["event"], line["removed"]) == ("prune", 1)


def test_pruning_after_a_run_never_fails_the_run(root: Path) -> None:
    add_run(root, DAY)
    (root / "log.jsonl").mkdir()
    add_run(root, 40 * DAY, **failed())
    records.prune_after_run(root, REPO, MONTH, NOW)  # the log cannot be written
    records.prune_after_run(root.parent / "none", REPO, MONTH, NOW)
    (root / "runs").chmod(0o777)
    records.prune_after_run(root, REPO, MONTH, NOW)


def test_the_prune_after_a_run_logs_only_a_removal(root: Path) -> None:
    add_run(root, DAY)
    records.prune_after_run(root, REPO, MONTH, NOW)
    assert not (root / "log.jsonl").exists()


def test_the_command_reports_the_result_when_the_log_cannot_be_written(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = Path(os.environ["XDG_STATE_HOME"]) / "verifyctl"
    old = add_run(root, 10_000 * DAY, **failed())
    (root / "log.jsonl").mkdir()
    assert cli.main(["prune", "--json"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["removed"] == [{"run_id": old.name, "repo": REPO}]
    assert out.err.startswith("verifyctl: warning: log.jsonl could not be written: ")
    assert out.err.count("\n") == 1
    assert not old.exists()


def test_the_command(capsys: pytest.CaptureFixture[str]) -> None:
    root = Path(os.environ["XDG_STATE_HOME"]) / "verifyctl"
    old = add_run(root, 10_000 * DAY, **failed())
    assert cli.main(["prune", "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/prune", dry)
    assert dry == {
        "schema_version": 1,
        "dry_run": True,
        "removed": [{"run_id": old.name, "repo": REPO}],
        "kept": 0,
    }
    assert old.exists()
    assert cli.main(["prune"]) == 0
    assert old.name in capsys.readouterr().out
    assert not old.exists()
    line = json.loads((root / "log.jsonl").read_text())
    assert (line["event"], line["removed"]) == ("prune", 1)


def test_the_command_takes_the_retention_and_older_than(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = Path(os.environ["XDG_STATE_HOME"]) / "verifyctl"
    add_run(root, 10_000 * DAY, **failed())
    config = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl"
    config.mkdir(parents=True)
    (config / "config.yaml").write_text("retention: 1000000000\n")
    assert cli.main(["prune", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == []
    assert cli.main(["prune", "--json", "--older-than", "1d"]) == 0
    assert len(json.loads(capsys.readouterr().out)["removed"]) == 1


def test_the_command_with_no_state_makes_none(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["prune", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["kept"] == 0
    assert not (Path(os.environ["XDG_STATE_HOME"]) / "verifyctl").exists()


def digest(n: int) -> dict[str, Any]:
    decl = {"source": "committed", "differs_from_base": False, "digest": f"sha256:{n:064x}"}
    return {"declaration": decl}


def test_only_the_three_newest_declarations_keep_a_pass(root: Path) -> None:
    gone = [add_run(root, (90 + n) * DAY, **digest(n)) for n in (1, 2)]
    stays = [add_run(root, (50 + n) * DAY, **digest(n)) for n in (3, 4, 5)]
    pruned = prune(root)
    assert sorted(removed(pruned)) == sorted(p.name for p in gone)
    assert all(p.is_dir() for p in stays)
    assert pruned.kept == 3


def test_a_pass_without_a_digest_follows_ordinary_retention(root: Path) -> None:
    old: dict[str, Any] = {"declaration": {"source": "committed", "differs_from_base": False}}
    gone = add_run(root, 90 * DAY, **old)
    newest = add_run(root, 40 * DAY, **digest(1))
    pruned = prune(root)
    assert removed(pruned) == [gone.name]
    assert newest.is_dir()


def test_the_newest_clean_pass_is_kept_even_without_a_digest(root: Path) -> None:
    old: dict[str, Any] = {"declaration": {"source": "committed", "differs_from_base": False}}
    newest = add_run(root, 40 * DAY, **old)
    with_digest = [add_run(root, (60 + n) * DAY, **digest(n)) for n in (1, 2, 3, 4)]
    older = add_run(root, 100 * DAY, **old)
    pruned = prune(root)
    assert newest.is_dir() and not older.exists()
    assert [p.is_dir() for p in with_digest] == [True, True, True, False]
    assert pruned.kept == 4
