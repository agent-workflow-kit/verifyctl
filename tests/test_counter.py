"""interface.md, decide, The counter: the module, not the command line."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from verifyctl import counter
from verifyctl.counter import Counters, TreeId, Unusable
from verifyctl.gateway import SystemClock

D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
CAP = 3
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def tree(path: Path) -> TreeId:
    path.mkdir(exist_ok=True)
    return TreeId.of(str(path))


def make(state: Path, where: TreeId, tier: str = "lite") -> Counters:
    return Counters(str(state), where, tier, SystemClock())


def file_of(state: Path, where: TreeId, tier: str = "lite") -> Path:
    return state / "counters" / f"{counter.key(where.path, tier)}.json"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def test_key_is_32_hex_of_path_nul_tier() -> None:
    expected = hashlib.sha256(b"/some/tree\0lite").hexdigest()[:32]
    assert counter.key("/some/tree", "lite") == expected
    assert counter.key("/some/tree", "full") != expected
    assert len(expected) == 32


def test_three_failures_block_the_fourth_is_exhausted(tmp_path: Path, state: Path) -> None:
    c = make(state, tree(tmp_path / "t"))
    seen = [c.count(D1, CAP) for _ in range(3)]
    assert [(v.attempt, v.exhausted) for v in seen] == [(1, False), (2, False), (3, False)]
    fourth = c.count(D1, CAP)
    assert (fourth.attempt, fourth.exhausted) == (4, True)
    again = c.count(D1, CAP)
    assert (again.attempt, again.exhausted) == (4, True)  # stays at the cap


def test_an_exhausted_run_rewrites_nothing_not_even_the_time(tmp_path: Path, state: Path) -> None:
    where = tree(tmp_path / "t")
    c = make(state, where)
    for _ in range(3):
        c.count(D1, CAP)
    path = file_of(state, where)
    before = path.read_bytes(), path.stat().st_mtime_ns
    c.count(D1, CAP)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_the_file_is_private_small_and_has_the_documented_shape(
    tmp_path: Path, state: Path
) -> None:
    where = tree(tmp_path / "t")
    make(state, where).count(D1, CAP)
    path = file_of(state, where)
    assert path.stat().st_mode & 0o777 == 0o600
    document = json.loads(path.read_text(encoding="ascii"))
    assert set(document) == {
        "v",
        "tier",
        "tree_dev",
        "tree_ino",
        "digest",
        "count",
        "total",
        "updated",
    }
    assert (document["count"], document["total"], document["digest"]) == (1, 1, D1)
    assert len(path.read_bytes()) <= 4096
    assert sorted(p.name for p in (state / "counters").iterdir()) == [path.name]  # no lock files


def test_a_pass_clears_the_counter(tmp_path: Path, state: Path) -> None:
    where = tree(tmp_path / "t")
    c = make(state, where)
    c.count(D1, CAP)
    c.clear()
    assert not file_of(state, where).exists()
    assert c.count(D1, CAP).attempt == 1
    c.clear()
    c.clear()  # nothing to delete is not an error


def test_clear_creates_nothing(tmp_path: Path, state: Path) -> None:
    make(state, tree(tmp_path / "t")).clear()
    assert not state.exists()


def test_a_digest_change_resets_count_but_not_total(tmp_path: Path, state: Path) -> None:
    where = tree(tmp_path / "t")
    c = make(state, where)
    c.count(D1, CAP)
    c.count(D1, CAP)
    assert c.count(D2, CAP).attempt == 1
    document = json.loads(file_of(state, where).read_text())
    assert (document["count"], document["total"], document["digest"]) == (1, 3, D2)


def test_the_ceiling_of_three_times_the_cap_stops_a_worker_that_edits_every_time(
    tmp_path: Path, state: Path
) -> None:
    c = make(state, tree(tmp_path / "t"))
    digests = [f"sha256:{i:064x}" for i in range(20)]
    verdicts = [c.count(d, CAP) for d in digests[: 3 * CAP + 1]]
    assert [v.exhausted for v in verdicts] == [False] * 9 + [True]
    assert all(v.attempt == 1 for v in verdicts[:9])
    assert c.count(digests[10], CAP).exhausted  # still, with yet another digest


def test_two_trees_and_two_tiers_do_not_share(tmp_path: Path, state: Path) -> None:
    a, b = tree(tmp_path / "a"), tree(tmp_path / "b")
    for _ in range(3):
        make(state, a).count(D1, CAP)
    assert make(state, b).count(D1, CAP).attempt == 1
    assert make(state, a, "full").count(D1, CAP).attempt == 1
    assert make(state, a).count(D1, CAP).exhausted
    assert file_of(state, a) != file_of(state, b) != file_of(state, a, "full")


def test_a_recreated_tree_starts_fresh(tmp_path: Path, state: Path) -> None:
    path = tmp_path / "t"
    old = tree(path)
    for _ in range(3):
        make(state, old).count(D1, CAP)
    forged = TreeId(old.path, old.dev, old.ino + 1)  # another inode at the same path
    c = make(state, forged)
    assert c.peek() is None
    verdict = c.count(D1, CAP)
    assert (verdict.attempt, verdict.exhausted) == (1, False)
    assert json.loads(file_of(state, old).read_text())["tree_ino"] == old.ino + 1


def test_peek_reads_and_writes_nothing(tmp_path: Path, state: Path) -> None:
    where = tree(tmp_path / "t")
    c = make(state, where)
    assert c.peek() is None
    assert not state.exists()
    c.count(D1, CAP)
    stored = c.peek()
    assert stored is not None and (stored.count, stored.total, stored.digest) == (1, 1, D1)


def test_judge_is_the_whole_rule() -> None:
    stored = counter.Stored(D1, 2, 2)
    assert counter.judge(stored, D1, 3) == counter.Verdict(3, False)
    assert counter.judge(stored, D1, 2) == counter.Verdict(3, True, "count")  # a lowered cap
    assert counter.judge(stored, D2, 2) == counter.Verdict(
        1, False
    )  # count restarts; total 2 is below 6
    # the ceiling, with a low count
    assert counter.judge(counter.Stored(D1, 1, 6), D2, 2) == counter.Verdict(1, True, "total")
    # both limits: the per-digest cap is named
    assert counter.judge(counter.Stored(D1, 2, 6), D1, 2) == counter.Verdict(3, True, "count")
    assert counter.judge(None, D1, 1) == counter.Verdict(1, False)


# --- files that cannot be trusted ---


def seeded(tmp_path: Path, state: Path) -> tuple[Counters, Path]:
    where = tree(tmp_path / "t")
    c = make(state, where)
    c.count(D1, CAP)
    return c, file_of(state, where)


def good(path: Path) -> dict[str, object]:
    return json.loads(path.read_text())


def put(path: Path, document: object) -> None:
    path.write_text(json.dumps(document), encoding="ascii")
    path.chmod(0o600)


@pytest.mark.parametrize(
    "change",
    [
        {"count": -1},
        {"count": counter.MAX_COUNT + 1},
        {"total": counter.MAX_COUNT + 1},
        {"count": True},
        {"count": 1.5},
        {"count": "1"},
        {"total": 0},  # count above total
        {"tier": "full"},
        {"v": 2},
        {"v": True},
        {"digest": "nope"},
        {"digest": D1.upper()},
        {"updated": "yesterday"},
        {"tree_dev": -1},
        {"extra": 1},
    ],
)
def test_out_of_range_or_wrong_content_is_unusable(
    tmp_path: Path, state: Path, change: dict[str, object]
) -> None:
    c, path = seeded(tmp_path, state)
    document = good(path)
    document.update(change)
    put(path, document)
    with pytest.raises(Unusable):
        c.count(D1, CAP)
    with pytest.raises(Unusable):
        c.peek()


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b"[]", b"null", b"{" * 5000, b"\xff\xfe", b"x" * 5000],
)
def test_damaged_content_is_unusable_and_is_not_overwritten(
    tmp_path: Path, state: Path, content: bytes
) -> None:
    c, path = seeded(tmp_path, state)
    path.write_bytes(content)
    with pytest.raises(Unusable):
        c.count(D1, CAP)
    assert path.read_bytes() == content


def test_a_symlink_is_not_followed(tmp_path: Path, state: Path) -> None:
    c, path = seeded(tmp_path, state)
    target = tmp_path / "elsewhere.json"
    target.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(Unusable):
        c.count(D1, CAP)
    assert target.read_bytes() and path.is_symlink()


def test_a_second_link_is_unusable(tmp_path: Path, state: Path) -> None:
    c, path = seeded(tmp_path, state)
    os.link(path, tmp_path / "other-name")
    with pytest.raises(Unusable):
        c.count(D1, CAP)


def test_a_fifo_is_unusable_and_does_not_hang(tmp_path: Path, state: Path) -> None:
    c, path = seeded(tmp_path, state)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(Unusable):
        c.count(D1, CAP)


def test_a_directory_in_place_of_the_file_is_unusable(tmp_path: Path, state: Path) -> None:
    c, path = seeded(tmp_path, state)
    path.unlink()
    path.mkdir()
    with pytest.raises(Unusable):
        c.count(D1, CAP)
    with pytest.raises(Unusable):
        c.clear()


def test_a_file_of_another_owner_is_unusable(
    tmp_path: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, _ = seeded(tmp_path, state)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(Unusable):
        c.peek()


def test_a_symlinked_or_writable_counters_directory_is_unusable(
    tmp_path: Path, state: Path
) -> None:
    c, path = seeded(tmp_path, state)
    directory = state / "counters"
    directory.chmod(0o770)
    with pytest.raises(Unusable):
        c.count(D1, CAP)
    directory.chmod(0o700)
    moved = state / "real"
    directory.rename(moved)
    directory.symlink_to(moved)
    with pytest.raises(Unusable):
        c.count(D1, CAP)
    with pytest.raises(Unusable):
        c.peek()


def test_a_lock_held_too_long_is_unusable(tmp_path: Path, state: Path) -> None:
    import fcntl

    c, _ = seeded(tmp_path, state)
    holder = os.open(state / "counters", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(Unusable):
            c.count(D1, CAP, wait_s=0.1)
        with pytest.raises(Unusable):
            c.clear(wait_s=0.1)
        assert c.peek() is not None  # a read takes no lock
    finally:
        os.close(holder)


def test_a_failed_delete_is_unusable(tmp_path: Path, state: Path) -> None:
    c, _ = seeded(tmp_path, state)
    (state / "counters").chmod(0o500)
    try:
        with pytest.raises(Unusable):
            c.clear()
    finally:
        (state / "counters").chmod(0o700)


# --- concurrency ---


def test_concurrent_callers_do_not_lose_a_count(tmp_path: Path, state: Path) -> None:
    where = tree(tmp_path / "t")
    callers, each, cap = 8, 5, 50
    verdicts: list[counter.Verdict] = []
    guard = threading.Lock()
    errors: list[BaseException] = []
    start = threading.Barrier(callers)

    def work() -> None:
        c = make(state, where)  # its own descriptor: flock locks per open file
        try:
            start.wait()
            for _ in range(each):
                found = c.count(D1, cap)
                with guard:
                    verdicts.append(found)
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [threading.Thread(target=work) for _ in range(callers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors
    assert sorted(v.attempt for v in verdicts) == list(range(1, callers * each + 1))
    document = json.loads(file_of(state, where).read_text())
    assert (document["count"], document["total"]) == (callers * each, callers * each)


def test_concurrent_callers_never_pass_the_cap(tmp_path: Path, state: Path) -> None:
    where = tree(tmp_path / "t")
    verdicts: list[counter.Verdict] = []
    guard = threading.Lock()

    def work() -> None:
        found = make(state, where).count(D1, CAP)
        with guard:
            verdicts.append(found)

    threads = [threading.Thread(target=work) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sum(not v.exhausted for v in verdicts) == CAP
    assert json.loads(file_of(state, where).read_text())["count"] == CAP


# --- prune ---


def test_prune_removes_old_counters_only(tmp_path: Path, state: Path) -> None:
    old, new = tree(tmp_path / "old"), tree(tmp_path / "new")
    make(state, old).count(D1, CAP)
    make(state, new).count(D1, CAP)
    document = good(file_of(state, old))
    document["updated"] = "2025-01-01T00:00:00Z"
    put(file_of(state, old), document)
    document["updated"] = "2026-01-01T00:00:00Z"
    put(file_of(state, new), document)
    stray = state / "counters" / "notes.txt"
    stray.write_text("x")
    older = timedelta(days=30)
    assert counter.prune(str(state), older, NOW + timedelta(days=1), dry_run=True) == 1
    assert file_of(state, old).exists()
    assert counter.prune(str(state), older, NOW + timedelta(days=1)) == 1
    assert not file_of(state, old).exists() and file_of(state, new).exists()
    assert stray.exists()


def test_prune_removes_stale_temporary_files_without_counting_them(
    tmp_path: Path, state: Path
) -> None:
    _, path = seeded(tmp_path, state)
    directory = path.parent
    old_tmp = directory / f".verifyctl-{'a' * 16}.tmp"
    young_tmp = directory / f".verifyctl-{'b' * 16}.tmp"
    other = directory / ".verifyctl-notes.tmp"
    for f in (old_tmp, young_tmp, other):
        f.write_text("x")
    old = (NOW - timedelta(days=90)).timestamp()
    young = (NOW - timedelta(days=1)).timestamp()
    os.utime(old_tmp, (old, old))
    os.utime(other, (old, old))
    os.utime(young_tmp, (young, young))
    os.utime(path, (young, young))
    assert counter.prune(str(state), timedelta(days=30), NOW, dry_run=True) == 0
    assert old_tmp.exists()
    assert counter.prune(str(state), timedelta(days=30), NOW) == 0  # not counters
    assert not old_tmp.exists() and young_tmp.exists() and other.exists() and path.exists()


def test_prune_removes_an_invalid_counter_by_its_modification_time(
    tmp_path: Path, state: Path
) -> None:
    c, path = seeded(tmp_path, state)
    path.write_text("garbage")
    old = (NOW - timedelta(days=90)).timestamp()
    os.utime(path, (old, old))
    assert counter.prune(str(state), timedelta(days=30), NOW) == 1
    assert not path.exists()
    assert c.count(D1, CAP).attempt == 1  # usable again


def test_prune_keeps_a_young_invalid_counter(tmp_path: Path, state: Path) -> None:
    _, path = seeded(tmp_path, state)
    path.write_text("garbage")
    young = (NOW - timedelta(days=1)).timestamp()
    os.utime(path, (young, young))
    assert counter.prune(str(state), timedelta(days=30), NOW) == 0
    assert path.exists()


def test_prune_without_a_lock_removes_nothing(tmp_path: Path, state: Path) -> None:
    import fcntl

    _, path = seeded(tmp_path, state)
    document = good(path)
    document["updated"] = "2000-01-01T00:00:00Z"
    put(path, document)
    holder = os.open(state / "counters", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert counter.prune(str(state), timedelta(days=30), NOW) is None
        assert path.exists()
    finally:
        os.close(holder)


def test_prune_without_a_counters_directory_is_none_and_creates_nothing(
    tmp_path: Path, state: Path
) -> None:
    assert counter.prune(str(state), timedelta(days=30), NOW) is None
    state.mkdir()
    assert counter.prune(str(state), timedelta(days=30), NOW) is None
    assert os.listdir(state) == []
