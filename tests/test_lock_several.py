"""The lock file of a run that runs packages in parallel (interface.md, Locking; D51, #76):
append-only lines, torn-tolerant reading, compaction that never loses a live entry."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

import pytest

from tests.git_util import make_repo
from tests.proc_util import needs_proc
from verifyctl import lock
from verifyctl.errors import ErrorCode, RefusalReason, VerifyctlError
from verifyctl.gateway import Child, ChildSpec, SubprocessGateway, boot_id
from verifyctl.runner import StepProcess

NEVER = lambda: False  # noqa: E731
RUN = "20261221T140000Z-abcdef"
OTHER = "20261221T140000Z-bcdefg"


def entry(session: int, run_id: str = RUN) -> lock.Entry:
    return lock.Entry(run_id, session, 5, "boot")


def line(session: int, run_id: str = RUN) -> bytes:
    return entry(session, run_id).to_json() + b"\n"


@pytest.fixture
def state(tmp_path: Path) -> str:
    return str(tmp_path / "state" / "verifyctl")


@pytest.fixture
def tree(tmp_path: Path) -> str:
    return str(make_repo(tmp_path / "shop"))


def lock_path(state: str, tree: str) -> Path:
    return Path(state) / "locks" / f"{lock.tree_key(tree)}.lock"


def sessions(data: bytes) -> list[int]:
    return [e.session_id for e in lock.parse_entries(data)]


# --- reading ---


def test_a_reader_takes_the_legacy_single_entry_and_every_whole_line() -> None:
    assert sessions(entry(7).to_json()) == [7]  # 1.x: no newline
    assert sessions(line(7)) == [7]
    assert sessions(line(7) + line(9) + line(8)) == [7, 9, 8]
    assert sessions(b"") == [] and sessions(b"\n\n") == []


def test_an_end_line_removes_the_entries_of_its_session_before_it_only() -> None:
    ended = lock._end_line(RUN, 9)
    assert sessions(line(7) + line(9) + ended) == [7]
    assert sessions(line(9) + ended + line(9)) == [9]  # a later entry of the same id counts
    assert sessions(ended) == []


def test_a_torn_last_line_is_never_read_as_something_else() -> None:
    """Whatever a kill leaves of one more append, at any length, the entries before it stay and
    nothing else appears."""
    whole = line(7) + line(9)
    more = line(11) + lock._end_line(RUN, 7)
    for cut in range(len(more)):
        found = sessions(whole + more[:cut])
        # the complete object is the entry even before its newline is written
        first, second = len(line(11)) - 1, len(more) - 1
        expected = [7, 9] if cut < first else [7, 9, 11] if cut < second else [9, 11]
        assert found == expected, (cut, found)


@pytest.mark.parametrize(
    "junk",
    [
        b"not json\n",
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9}\n',  # missing keys
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9,"start_time":1,"boot_id":"b","x":1}\n',
        b'{"run_id":"../../x","session_id":9,"start_time":1,"boot_id":"b"}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":1,"start_time":1,"boot_id":"b"}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":4194305,"start_time":1,"boot_id":"b"}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":true,"start_time":1,"boot_id":"b"}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9.0,"start_time":1,"boot_id":"b"}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9,"start_time":-1,"boot_id":"b"}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9,"ended":false}\n',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9,"ended":1}\n',
        b'["20261221T140000Z-abcdef"]\n',
        b"\xff\xfe\n",
        b'{"run_id":"20261221T140000Z-abcdef","session_id":9,"start_time":1,"boot_id":"b"}{"x":1}\n',
        b"{" * 5000 + b"\n",
    ],
)
def test_hostile_lines_are_ignored_and_do_not_disturb_the_good_ones(junk: bytes) -> None:
    assert sessions(line(7) + junk + line(8)) == [7, 8]


def test_the_form_of_one_run_is_never_taken_for_a_removal_by_another_key_set() -> None:
    forged = b'{"run_id":"20261221T140000Z-abcdef","session_id":7,"ended":true,"x":1}\n'
    assert sessions(line(7) + forged) == [7]


# --- writing ---


def started(lease: lock.Lease, session: int, run_id: str = RUN) -> None:
    lease.record_step(run_id, StepProcess(session, 5, "boot"))


def test_each_step_is_one_appended_line_and_an_end_is_a_further_line(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.several()
        path = lock_path(state, tree)
        started(lease, 100)
        started(lease, 101)
        assert path.read_bytes() == line(100) + line(101)
        lease.clear_step(100)
        assert path.read_bytes() == line(100) + line(101) + lock._end_line(RUN, 100)
        assert sessions(path.read_bytes()) == [101]
        lease.clear_step(999)  # not a step of this run: nothing
        lease.clear_step(101)
        assert path.read_bytes() == b""  # nothing runs: emptied in one call
        started(lease, 102)
        assert path.read_bytes() == line(102)


def test_a_step_left_behind_keeps_its_entry_while_the_others_come_and_go(
    state: str, tree: str
) -> None:
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.several()
        started(lease, 100)  # never cleared: its processes are left
        started(lease, 101)
        lease.clear_step(101)
        assert sessions(lock_path(state, tree).read_bytes()) == [100]


def test_without_several_the_old_single_entry_is_written_in_place(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER) as lease:
        started(lease, 100)
        started(lease, 101)  # the old form replaced the entry
        assert lock_path(state, tree).read_bytes() == entry(101).to_json()
        lease.clear_step(100)
        assert lock_path(state, tree).read_bytes() == entry(101).to_json()
        lease.clear_step(101)
        assert lock_path(state, tree).read_bytes() == b""


def test_a_long_file_is_compacted_and_every_live_entry_survives(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.several()
        path = lock_path(state, tree)
        started(lease, 100)
        started(lease, 101, OTHER)
        for session in range(200, 520):  # many steps come and go beside the two
            started(lease, session)
            lease.clear_step(session)
            assert sessions(path.read_bytes()).count(100) == 1
            assert sorted(sessions(path.read_bytes())) == [100, 101]
        assert path.stat().st_size < lock._COMPACT_AT + 400  # it did not grow without bound
        found = lock.parse_entries(path.read_bytes())
        assert [(e.session_id, e.run_id) for e in found] == [(100, RUN), (101, OTHER)]
        lease.clear_step(100)
        lease.clear_step(101)
        assert path.read_bytes() == b""


def test_a_kill_at_any_point_of_a_compaction_leaves_every_live_entry_whole() -> None:
    """The three writes of a compaction, cut short at every byte: the file as a kill can leave it
    is read as at least the live entries, and the rest is only whole lines of ended steps."""
    old = b"".join(line(s) + lock._end_line(RUN, s) for s in range(300, 330))
    old += line(100) + line(101, OTHER) + line(102)
    live = line(100) + line(101, OTHER) + line(102)
    after_append = old + live  # the copy of the live entries is at the end
    states = [after_append]
    for cut in range(len(live) + 1):  # the head overwritten, up to cut bytes
        states.append(live[:cut] + after_append[cut:])
    states.append(live + after_append[len(live) :])  # fully overwritten, not yet truncated
    states.append(live)  # truncated
    for data in states:
        found = sorted((e.session_id, e.run_id) for e in lock.parse_entries(data))
        # each live step once (a list, not a set: a duplicate must show), nothing invented
        assert found == [(100, RUN), (101, OTHER), (102, RUN)]


# --- the next run ---


def sleeper() -> Child:
    return SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-c", "import time; time.sleep(60)"),
            env=os.environ,
            new_session=True,
        )
    )


def left(state: str, tree: str, *children: Child) -> None:
    """What a run leaves when it dies while ``children`` are its steps."""
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.several()
        for child in children:
            lease.record_step(RUN, StepProcess(child.pid, child.start_time(), boot_id()))


@needs_proc
def test_several_steps_left_behind_refuse_the_next_run_with_all_their_sessions(
    state: str, tree: str
) -> None:
    one, two, three = sleeper(), sleeper(), sleeper()
    left(state, tree, three, one, two)
    with pytest.raises(VerifyctlError) as caught:
        lock.acquire(state, tree, 0, NEVER)
    error = caught.value
    ids = sorted([one.pid, two.pid, three.pid])
    assert (error.code, error.reason) == (ErrorCode.REFUSED, RefusalReason.STALE_STEP)
    assert error.details == {
        "holder": {"run_id": RUN, "session_id": ids[0], "session_ids": ids, "alive": True}
    }
    assert str(ids[0]) in error.message and "2 more" in error.message

    # while one is still there it is refused, with one id and no session_ids
    for child in (one, two):
        child.signal_group(signal.SIGKILL)
        child.wait(30)
    with pytest.raises(VerifyctlError) as caught:
        lock.acquire(state, tree, 0, NEVER)
    assert caught.value.details == {
        "holder": {"run_id": RUN, "session_id": three.pid, "alive": True}
    }
    three.signal_group(signal.SIGKILL)
    three.wait(30)
    lock.acquire(state, tree, 0, NEVER).close()  # all gone: discarded
    assert lock_path(state, tree).read_bytes() == b""


@needs_proc
def test_a_busy_refusal_names_every_step_of_a_holder_with_several(state: str, tree: str) -> None:
    one, two = sleeper(), sleeper()
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.several()
        for child in (one, two):
            lease.record_step(RUN, StepProcess(child.pid, child.start_time(), boot_id()))
        with pytest.raises(VerifyctlError) as caught:
            lock.acquire(state, tree, 0, NEVER)
        ids = sorted([one.pid, two.pid])
        assert caught.value.reason is RefusalReason.BUSY
        assert caught.value.details == {
            "holder": {"run_id": RUN, "session_id": ids[0], "session_ids": ids, "alive": True}
        }
        assert lock.in_use(state, tree) is True
    for child in (one, two):
        child.signal_group(signal.SIGKILL)
        child.wait(30)


def test_a_legacy_file_of_one_entry_is_still_read(state: str, tree: str) -> None:
    path = lock_path(state, tree)
    path.parent.mkdir(parents=True)
    path.write_bytes(entry(7).to_json())
    path.chmod(0o600)
    lock.acquire(state, tree, 0, NEVER).close()  # its step is not there: discarded
    assert path.read_bytes() == b""


def test_a_duplicated_entry_is_read_once_and_the_last_copy_wins() -> None:
    first, last = lock.Entry(RUN, 100, 1, "a"), lock.Entry(OTHER, 100, 2, "b")
    data = first.to_json() + b"\n" + line(200) + last.to_json() + b"\n" + line(200)
    assert lock.parse_entries(data) == [last, entry(200)]


def test_a_line_longer_than_an_entry_is_skipped_and_never_recurses() -> None:
    deep = b"[" * 500_000
    assert lock.parse_entries(b"x\n" + deep + b"\n" + line(5)) == [entry(5)]
    assert lock.Entry.parse(deep) is None
    assert lock._parse_end(deep) is None


@needs_proc
def test_duplicated_crash_state_refuses_with_each_session_once(state: str, tree: str) -> None:
    one, two = sleeper(), sleeper()
    path = lock_path(state, tree)
    path.parent.mkdir(parents=True)
    lines = [
        lock.Entry(RUN, c.pid, c.start_time(), boot_id()).to_json() + b"\n" for c in (one, two)
    ]
    path.write_bytes(lines[0] + lines[1] + lines[0] + lines[1])
    path.chmod(0o600)
    ids = sorted([one.pid, two.pid])
    with pytest.raises(VerifyctlError) as caught:
        lock.acquire(state, tree, 0, NEVER)
    assert caught.value.details == {
        "holder": {"run_id": RUN, "session_id": ids[0], "session_ids": ids, "alive": True}
    }
    assert "1 more" in caught.value.message
    two.signal_group(signal.SIGKILL)
    two.wait(30)
    path.write_bytes(lines[0] + lines[0])  # a single live step, duplicated
    with pytest.raises(VerifyctlError) as caught:
        lock.acquire(state, tree, 0, NEVER)
    assert caught.value.details == {"holder": {"run_id": RUN, "session_id": one.pid, "alive": True}}
    assert "more" not in caught.value.message
    one.signal_group(signal.SIGKILL)
    one.wait(30)


def test_a_hostile_lock_file_does_not_fail_the_run(state: str, tree: str) -> None:
    path = lock_path(state, tree)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x\n" + b"[" * 500_000)
    path.chmod(0o600)
    lock.acquire(state, tree, 0, NEVER).close()
    assert path.read_bytes() == b""
