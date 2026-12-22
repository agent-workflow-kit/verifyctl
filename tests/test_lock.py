"""interface.md, Locking: the per-tree lock, its file and the stale-step check."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from tests.proc_util import needs_proc, needs_waitid
from tests.record_util import NOW, add_run, incomplete
from verifyctl import lock, records
from verifyctl.errors import ErrorCode, RefusalReason, VerifyctlError
from verifyctl.gateway import Child, ChildSpec, SubprocessGateway, boot_id
from verifyctl.runner import StepProcess

NEVER = lambda: False  # noqa: E731


@pytest.fixture
def state(tmp_path: Path) -> str:
    return str(tmp_path / "state" / "verifyctl")


@pytest.fixture
def tree(tmp_path: Path) -> str:
    return str(make_repo(tmp_path / "shop"))


def refused(state: str, tree: str, wait: float = 0.0) -> VerifyctlError:
    with pytest.raises(VerifyctlError) as caught:
        lock.acquire(state, tree, wait, NEVER)
    return caught.value


def lock_path(state: str, tree: str) -> Path:
    return Path(state) / "locks" / f"{lock.tree_key(tree)}.lock"


def sleeper() -> Child:
    return SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-c", "import time; time.sleep(60)"),
            env=os.environ,
            new_session=True,
        )
    )


# --- the lease ---


def test_a_second_holder_is_busy_until_the_first_lets_go(state: str, tree: str) -> None:
    first = lock.acquire(state, tree, 0, NEVER)
    error = refused(state, tree)
    assert (error.code, error.reason) == (ErrorCode.REFUSED, RefusalReason.BUSY)
    assert error.exit_code == 20
    # No step is running yet, so the holder's run and session are not known; it is alive.
    assert error.details == {"holder": {"run_id": None, "session_id": None, "alive": True}}
    first.close()
    first.close()  # twice is harmless
    lock.acquire(state, tree, 0, NEVER).close()


def test_the_wait_is_bounded(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER):
        began = time.monotonic()
        error = refused(state, tree, wait=0.4)
        took = time.monotonic() - began
    assert error.reason is RefusalReason.BUSY
    assert 0.35 <= took < 5


def test_a_waiting_run_gets_the_lock_when_it_is_freed(state: str, tree: str) -> None:
    holder = lock.acquire(state, tree, 0, NEVER)
    began = time.monotonic()

    def free_after_a_moment() -> bool:
        if time.monotonic() - began > 0.3:
            holder.close()
        return False

    lock.acquire(state, tree, 10, free_after_a_moment).close()
    assert time.monotonic() - began < 5


def test_a_signal_ends_the_wait_as_interrupted(state: str, tree: str) -> None:
    began = time.monotonic()
    with lock.acquire(state, tree, 0, NEVER):
        with pytest.raises(VerifyctlError) as caught:
            lock.acquire(state, tree, 60, lambda: time.monotonic() - began > 0.3)
    assert caught.value.code is ErrorCode.INTERRUPTED
    assert time.monotonic() - began < 10


def test_a_signal_before_the_lock_is_taken_is_interrupted_even_if_it_is_free(
    state: str, tree: str
) -> None:
    with pytest.raises(VerifyctlError) as caught:
        lock.acquire(state, tree, 5, lambda: True)
    assert caught.value.code is ErrorCode.INTERRUPTED
    lock.acquire(state, tree, 0, NEVER).close()  # and it holds nothing


HOLDER = """
import sys
from verifyctl import lock
lease = lock.acquire(sys.argv[1], sys.argv[2], 0, lambda: False)
print("held", flush=True)
import time
time.sleep(60)
"""


def test_the_lock_goes_when_its_holder_dies(state: str, tree: str) -> None:
    child = SubprocessGateway().start(
        ChildSpec((sys.executable, "-c", HOLDER, state, tree), env=os.environ, new_session=True)
    )
    assert child.stdout is not None
    assert child.stdout.readline() == b"held\n"
    assert refused(state, tree).reason is RefusalReason.BUSY
    child.kill()  # SIGKILL: nothing is cleaned up
    child.wait(30)
    lock.acquire(state, tree, 5, NEVER).close()


def test_the_lock_descriptor_is_close_on_exec(state: str, tree: str) -> None:
    """Python's own default would hide a dropped ``O_CLOEXEC`` from a behavioural check, so the
    flag and the descriptor are looked at."""
    assert lock._FILE_FLAGS & os.O_CLOEXEC
    fd = lock._open_lock(state, lock.tree_key(tree))
    try:
        assert fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC
        assert not os.get_inheritable(fd)
    finally:
        os.close(fd)


def test_a_step_that_outlives_the_run_does_not_keep_the_lock(state: str, tree: str) -> None:
    lease = lock.acquire(state, tree, 0, NEVER)
    child = sleeper()  # started while the lock is held, as a step is
    try:
        lease.close()
        lock.acquire(state, tree, 0, NEVER).close()  # an inherited descriptor would hold it
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)


# --- which trees share a lock ---


def test_trees_of_one_repo_do_not_block_each_other(tmp_path: Path, state: str, tree: str) -> None:
    other = tmp_path / "linked"
    (Path(tree) / "f").write_text("x")
    commit_all(Path(tree), "first")
    git(Path(tree), "worktree", "add", "-b", "side", str(other))
    assert lock.tree_key(tree) != lock.tree_key(str(other))
    with lock.acquire(state, tree, 0, NEVER), lock.acquire(state, str(other), 0, NEVER):
        pass


def test_two_names_of_one_tree_share_a_lock(tmp_path: Path, state: str, tree: str) -> None:
    link = tmp_path / "alias"
    link.symlink_to(tree)
    assert lock.tree_key(str(link)) == lock.tree_key(tree)
    with lock.acquire(state, tree, 0, NEVER):
        assert refused(state, str(link)).reason is RefusalReason.BUSY
        assert refused(state, tree + "/.").reason is RefusalReason.BUSY


def test_other_repos_do_not_block_each_other(tmp_path: Path, state: str, tree: str) -> None:
    other = str(make_repo(tmp_path / "other"))
    with lock.acquire(state, tree, 0, NEVER), lock.acquire(state, other, 0, NEVER):
        pass


# --- the lock file ---


def test_the_lock_file_is_private(state: str, tree: str) -> None:
    lock.acquire(state, tree, 0, NEVER).close()
    path = lock_path(state, tree)
    assert path.stat().st_mode & 0o777 == 0o600
    assert (Path(state) / "locks").stat().st_mode & 0o777 == 0o700


def test_a_loose_file_is_tightened(state: str, tree: str) -> None:
    lock.acquire(state, tree, 0, NEVER).close()
    lock_path(state, tree).chmod(0o666)
    lock.acquire(state, tree, 0, NEVER).close()
    assert lock_path(state, tree).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "hardlink", "dir-symlink"])
def test_a_hostile_file_is_refused_not_followed(
    kind: str, tmp_path: Path, state: str, tree: str
) -> None:
    locks = Path(state) / "locks"
    locks.mkdir(parents=True, mode=0o700)
    path = lock_path(state, tree)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    if kind == "symlink":
        path.symlink_to(victim)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    elif kind == "hardlink":
        path.write_text("")
        os.link(path, tmp_path / "second-name")
    else:
        locks.rmdir()
        locks.symlink_to(tmp_path)
    error = refused(state, tree)
    assert error.code is ErrorCode.INTERNAL
    assert victim.read_text() == "keep"
    assert list(tmp_path.glob("*.lock")) == []


@pytest.mark.parametrize(
    "content",
    [
        b"garbage",
        b"{",
        b"[]",
        b'{"run_id": 1}',
        b"\xff\xfe",
        b"x" * 100000,
        b'{"run_id":"a"}',
        b'{"run_id":"bad\\u001b[31m\\nid","session_id":4242,"start_time":7,"boot_id":"b"}',
        b'{"run_id":"20261221T140000Z-abcdef","session_id":4242,"start_time":7,"boot_id":"b"} x',
    ],
    ids=[
        "text",
        "partial",
        "list",
        "wrong-type",
        "binary",
        "huge",
        "missing-keys",
        "control-characters-in-run-id",
        "trailing-text",
    ],
)
def test_an_entry_that_is_not_understood_is_discarded(
    content: bytes, state: str, tree: str
) -> None:
    assert lock.Entry.parse(content) is None
    lock.acquire(state, tree, 0, NEVER).close()
    lock_path(state, tree).write_bytes(content)
    lock.acquire(state, tree, 0, NEVER).close()
    assert lock_path(state, tree).read_bytes() == b""


# --- stale steps ---


def record(state: str, tree: str, child: Child, **over: object) -> None:
    """What a run leaves when it dies while ``child`` is its step: the lock is gone, the entry
    stays."""
    process = StepProcess(child.pid, child.start_time(), boot_id())
    values = {
        "session_id": process.session_id,
        "start_time": process.start_time,
        "boot_id": process.boot_id,
        **over,
    }
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.record_step("20261221T140000Z-abcdef", StepProcess(**values))  # type: ignore[arg-type]


@needs_proc
def test_a_step_that_is_still_there_is_refused_and_not_signalled(state: str, tree: str) -> None:
    child = sleeper()
    record(state, tree, child)
    error = refused(state, tree)
    assert (error.code, error.reason) == (ErrorCode.REFUSED, RefusalReason.STALE_STEP)
    assert "20261221T140000Z-abcdef" in error.message and str(child.pid) in error.message
    assert child.poll() is None
    assert error.details == {
        "holder": {"run_id": "20261221T140000Z-abcdef", "session_id": child.pid, "alive": True}
    }
    assert refused(state, tree).reason is RefusalReason.STALE_STEP  # still, until it ends
    child.signal_group(signal.SIGKILL)
    child.wait(30)
    lock.acquire(state, tree, 0, NEVER).close()  # a step that is gone is discarded


@needs_proc
def test_a_stale_step_that_ends_during_the_refusal_still_names_its_holder(
    state: str, tree: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The liveness verdict that refuses is the one the details are built from: a step whose
    processes exit between two checks is still refused with its run and session (D33)."""
    child = sleeper()
    try:
        record(state, tree, child)
        verdicts = iter([True, False])
        monkeypatch.setattr(lock, "step_alive", lambda *_: next(verdicts, False))
        error = refused(state, tree)
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)
    assert error.reason is RefusalReason.STALE_STEP
    assert error.details == {
        "holder": {"run_id": "20261221T140000Z-abcdef", "session_id": child.pid, "alive": True}
    }
    schema_util.assert_valid("cli/error", error.envelope())


@needs_proc
@pytest.mark.parametrize(
    "over",
    [{"start_time": 1}, {"boot_id": "0000"}, {"boot_id": None}],
    ids=["other-start", "other-boot", "no-boot"],
)
def test_an_entry_that_cannot_be_verified_is_discarded(
    over: dict[str, object], state: str, tree: str
) -> None:
    child = sleeper()
    try:
        record(state, tree, child, **over)
        lock.acquire(state, tree, 0, NEVER).close()
        assert lock_path(state, tree).read_bytes() == b""
        assert child.poll() is None
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)


@needs_proc
def test_without_a_start_time_a_live_member_of_the_session_is_the_step(
    state: str, tree: str
) -> None:
    """Linux where the start time could not be read when the entry was written."""
    child = sleeper()
    try:
        record(state, tree, child, start_time=None)
        assert refused(state, tree).reason is RefusalReason.STALE_STEP
        assert child.poll() is None  # never signalled
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)
    lock.acquire(state, tree, 0, NEVER).close()  # the session is empty: discarded


@needs_proc
@needs_waitid
def test_a_session_whose_first_process_is_gone_but_has_members_is_refused(
    state: str, tree: str
) -> None:
    child = SubprocessGateway().start(
        ChildSpec(("sh", "-c", "sleep 60 & exit 0"), env=os.environ, new_session=True)
    )
    try:
        record(state, tree, child)
        assert child.wait_exited(30)  # the leader is gone, not reaped; the sleeper is not
        assert refused(state, tree).reason is RefusalReason.STALE_STEP
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)
    lock.acquire(state, tree, 0, NEVER).close()


@needs_proc
def test_a_reused_process_id_is_not_the_step(state: str, tree: str) -> None:
    child = sleeper()
    try:
        # Recorded as started long before the process that now has that id.
        record(state, tree, child, start_time=(child.start_time() or 0) - 1000)
        lock.acquire(state, tree, 0, NEVER).close()
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)


def test_stopped_clears_the_entry(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER) as lease:
        observer = lock.LeaseObserver(lease, "20261221T140000Z-abcdef")
        observer.started(StepProcess(4242, 7, "boot"))
        entry = json.loads(lock_path(state, tree).read_bytes())
        assert entry == {
            "run_id": "20261221T140000Z-abcdef",
            "session_id": 4242,
            "start_time": 7,
            "boot_id": "boot",
        }
        observer.stopped()
        assert lock_path(state, tree).read_bytes() == b""


def test_stopped_leaves_an_entry_that_is_not_its_own(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER) as lease:
        first = lock.LeaseObserver(lease, "20261221T140000Z-abcdef")
        first.started(StepProcess(4242, 7, "boot"))
        lease.record_step("20261221T140000Z-bcdefg", StepProcess(4343, 8, "boot"))
        first.stopped()
        assert json.loads(lock_path(state, tree).read_bytes())["session_id"] == 4343
        other = lock.LeaseObserver(lease, "20261221T140000Z-bcdefg")
        other.stopped()  # never started a step: nothing of its own
        assert json.loads(lock_path(state, tree).read_bytes())["session_id"] == 4343


# --- prune: is a run in progress? ---


def incomplete_run(state: str, tree: str) -> Path:
    run = add_run(state, timedelta(days=40), tree=tree, **incomplete())
    return run


def pruned_ids(state: str) -> list[str]:
    return [run_id for run_id, _ in records.prune(state, 86400.0, NOW).removed]


def test_prune_keeps_the_run_of_a_held_lock(state: str, tree: str) -> None:
    run = incomplete_run(state, tree)
    with lock.acquire(state, tree, 0, NEVER):
        assert pruned_ids(state) == []
    assert run.is_dir()
    assert pruned_ids(state) == [run.name]  # lock free, no step


@needs_proc
def test_prune_keeps_the_run_of_a_step_that_is_alive(state: str, tree: str) -> None:
    run = incomplete_run(state, tree)
    child = sleeper()
    try:
        record(state, tree, child)
        assert pruned_ids(state) == [] and run.is_dir()
    finally:
        child.signal_group(signal.SIGKILL)
        child.wait(30)
    assert pruned_ids(state) == [run.name]


def test_prune_does_not_create_locks_and_keeps_what_it_cannot_judge(
    tmp_path: Path, state: str, tree: str
) -> None:
    run = incomplete_run(state, tree)
    assert pruned_ids(state) == [run.name]
    assert not (Path(state) / "locks").exists()
    # an unusable lock file counts as in use
    run = incomplete_run(state, tree)
    (Path(state) / "locks").mkdir(mode=0o700)
    os.mkfifo(lock_path(state, tree))
    assert pruned_ids(state) == []
    assert run.is_dir()


def test_an_old_incomplete_record_of_a_tree_that_is_gone_is_pruned(
    tmp_path: Path, state: str
) -> None:
    """The tree is looked up by path: one that was renamed, replaced or deleted has no lock to
    find, so its record is not protected (design.md, Implementation notes)."""
    run = add_run(state, timedelta(days=40), tree=str(tmp_path / "vanished"), **incomplete())
    assert pruned_ids(state) == [run.name]


def test_the_run_that_holds_the_lock_does_not_count_itself(state: str, tree: str) -> None:
    run = incomplete_run(state, tree)
    with lock.acquire(state, tree, 0, NEVER) as lease:
        check = lock.running_check(state, lease)
        assert check({"tree": tree}) is False
        assert check({"tree": "relative"}) is True  # not understood
        assert check({}) is True
    assert run.is_dir()


def test_a_prune_probe_makes_a_zero_wait_run_busy_for_that_instant(state: str, tree: str) -> None:
    lock.acquire(state, tree, 0, NEVER).close()
    fd = os.open(lock_path(state, tree), os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_SH)  # a prune in the middle of looking
    try:
        assert refused(state, tree).reason is RefusalReason.BUSY  # a brief, honest answer
    finally:
        os.close(fd)


@needs_proc
def test_busy_names_the_run_whose_step_is_running(state: str, tree: str) -> None:
    child = sleeper()
    process = StepProcess(child.pid, child.start_time(), boot_id())
    with lock.acquire(state, tree, 0, NEVER) as lease:
        lease.record_step("20261221T140000Z-abcdef", process)
        error = refused(state, tree)
        assert error.reason is RefusalReason.BUSY
        assert error.details == {
            "holder": {"run_id": "20261221T140000Z-abcdef", "session_id": child.pid, "alive": True}
        }
        lease.clear_step(process.session_id)
        again = refused(state, tree)
        assert again.details == {"holder": {"run_id": None, "session_id": None, "alive": True}}
    child.signal_group(signal.SIGKILL)
    child.wait(30)


def test_busy_ignores_an_entry_that_is_not_one(state: str, tree: str) -> None:
    with lock.acquire(state, tree, 0, NEVER):
        lock_path(state, tree).write_bytes(b'{"run_id": "../../x"}')
        error = refused(state, tree)
    assert error.details == {"holder": {"run_id": None, "session_id": None, "alive": True}}


def test_busy_does_not_name_a_run_whose_step_is_not_verifiably_there(state: str, tree: str) -> None:
    """The entry of a dead earlier run can still be in the file between the holder's flock and
    its truncate: it is not the holder's, so it is not reported."""
    dead = lock.Entry("20261221T140000Z-abcdef", 4_000_000, 1, "no-such-boot")
    with lock.acquire(state, tree, 0, NEVER):
        lock_path(state, tree).write_bytes(dead.to_json())
        error = refused(state, tree)
    assert error.reason is RefusalReason.BUSY
    assert error.details == {"holder": {"run_id": None, "session_id": None, "alive": True}}


def test_a_session_id_beyond_the_range_of_process_ids_is_not_an_entry() -> None:
    def entry(session: int) -> bytes:
        return lock.Entry("20261221T140000Z-abcdef", session, 1, None).to_json()

    assert lock.Entry.parse(entry(4_194_304)) is not None
    assert lock.Entry.parse(entry(4_194_305)) is None
    assert lock.Entry.parse(entry(10**30)) is None
