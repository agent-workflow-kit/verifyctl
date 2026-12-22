"""Live tests: real git and real processes through the real command line.

Not part of ``make verify`` or CI (``make live``; see docs/live-checklist.md). Every command
is ``python -m verifyctl --json ...`` in a child process under the private HOME and XDG
directories of ``tests/conftest.py``; the harness there also fails a test that leaves a
process behind.

What the hostile-repository test can detect: a marker program fires only if a command of
verifyctl really reaches it. verifyctl's own git commands are read-only, so of the hardening
flags only those whose vector such a command touches are caught here (see the mutation notes
in docs/live-checklist.md). The per-flag coverage of every hardened command, with a git
command that does reach each vector, is ``tests/test_hardgit.py``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.proc_util import HAS_PROC, Tracker, alive, proc_stat
from tests.test_hardgit import Markers, everything, hostile_repo, index_of
from verifyctl.gateway import ChildSpec, SubprocessGateway

pytestmark = pytest.mark.live

SECRET = "live-secret-value-8f3a91c2"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
PASSWORD = "hunter" + "2pw"
LOCAL = "local/live"

needs_proc = pytest.mark.skipif(not HAS_PROC, reason="needs /proc (#18)")


def git_version() -> tuple[int, ...]:
    """The installed git as ``(major, minor, patch)``; ``(0,)`` if it cannot be told.

    Evaluated when the module is collected (skip conditions), so it never raises and does not
    depend on the current directory. Handles suffixes such as ``2.54.0.windows.1``.
    """
    try:
        done = SubprocessGateway().run(
            ("git", "--version"), env=os.environ, cwd=str(Path(__file__).parent), timeout=15
        )
    except (OSError, TimeoutError):
        return (0,)
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", done.stdout.decode("utf-8", "replace"))
    if done.returncode != 0 or match is None:
        return (0,)
    return tuple(int(part or 0) for part in match.groups())


def configure(clone: Path, **extra: Any) -> None:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"clone": str(clone), "enabled": True}
    path.write_text(json.dumps({"repos": {LOCAL: entry}, **extra}), encoding="utf-8")


def declare(repo: Path, text: str) -> None:
    (repo / ".verifyctl.yaml").write_text(text, encoding="utf-8")
    commit_all(repo, "declare")


def start(repo: Path, *argv: str) -> Any:
    return SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-m", "verifyctl", "--json", *argv),
            env=os.environ,
            cwd=str(repo),
            new_session=True,
        )
    )


def verifyctl(repo: Path, *argv: str, code: int | None = 0) -> dict[str, Any]:
    """Run the command to its end; return its one JSON document."""
    child = start(repo, *argv)
    assert child.stdout is not None and child.stderr is not None
    exit_code = child.wait(timeout=120)
    out, err = child.stdout.read(), child.stderr.read()
    if code is not None:
        assert exit_code == code, (exit_code, out, err)
    document = json.loads(out)
    document["_exit"] = exit_code
    return document


def wait_for(path: Path, seconds: float = 30) -> str:
    deadline = time.monotonic() + seconds
    while not path.exists() or not path.read_text().endswith("\n"):
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)
    return path.read_text()


def gone(pid: int, start_time: int) -> bool:
    return not alive(pid, start_time)


def make_project(tmp_path: Path, declaration: str, name: str = "shop") -> Path:
    repo = make_repo(tmp_path / name)
    (repo / "f").write_text("one\n")
    commit_all(repo, "first")
    declare(repo, declaration)
    configure(repo)
    return repo


def written_text(root: Path) -> str:
    """Everything under ``root``, as text."""
    parts = [
        p.read_bytes().decode("utf-8", "replace") for p in sorted(root.rglob("*")) if p.is_file()
    ]
    return "\n".join(parts)


# --- a repository cannot make anything run ---


def test_nothing_the_repository_names_runs(tmp_path: Path) -> None:
    """A marker fires only if a verifyctl command reaches its vector (see the module docstring)."""
    markers = Markers(tmp_path / "markers")
    repo, first = hostile_repo(tmp_path / "repo", markers)
    configure(repo)
    declare_step = "version: 1\nlite:\n  - {name: ok, run: ['true']}\n"
    (repo / ".verifyctl.yaml").write_text(declare_step, encoding="utf-8")
    before = index_of(repo)
    # Each command must really work (a refused or failed run would touch nothing): an exact
    # exit code per command. `last` finds no clean pass of a dirty tree: exit 10.
    for argv, code in (
        (("validate",), 0),
        (("show-declaration",), 0),
        (("run", "--tier", "lite", "--base", first, "--dry-run"), 0),
        (("run", "--tier", "lite", "--base", first), 0),
        (("last", "--tier", "lite"), 10),
    ):
        document = verifyctl(repo, *argv, code=code)
        if argv[0] == "run" and "--dry-run" not in argv:
            # edit.a, new.a, later, .gitattributes and the declaration
            assert (document["result"], document["changed_count"]) == ("pass", 5), document
    assert markers.ran() == []
    assert index_of(repo) == before


@pytest.mark.skipif(git_version() < (2, 54), reason="needs git 2.54 or later (config-based hooks)")
def test_nothing_runs_for_config_based_hooks(tmp_path: Path) -> None:
    markers = Markers(tmp_path / "markers")
    repo, first = hostile_repo(tmp_path / "repo", markers)
    for event in ("pre-commit", "post-checkout", "post-index-change", "reference-transaction"):
        program = markers.program(f"confighook-{event}")
        git(repo, "config", f"hook.live-{event}.event", event)
        git(repo, "config", f"hook.live-{event}.command", program)
    # Control: git itself runs a config-based hook under this very config.
    SubprocessGateway().run(
        ("git", "hook", "run", "pre-commit"), env=os.environ, cwd=str(repo), timeout=60
    )
    assert "confighook-pre-commit" in markers.ran()
    markers.reset()
    configure(repo)
    (repo / ".verifyctl.yaml").write_text("version: 1\nlite:\n  - {run: ['true']}\n")
    for argv in (
        ("validate",),
        ("run", "--tier", "lite", "--base", first),
        ("last", "--tier", "lite"),
    ):
        verifyctl(repo, *argv, code=None)
    assert markers.ran() == []


@pytest.mark.skipif(git_version() < (2, 45), reason="needs git 2.45 or later (reftable)")
def test_a_reftable_repository_works(tmp_path: Path) -> None:
    repo = tmp_path / "shop"
    repo.mkdir()
    git(repo, "init", "-q", "--ref-format=reftable")
    configure(repo)
    (repo / ".verifyctl.yaml").write_text("version: 1\nlite:\n  - {run: ['true']}\n")
    unborn = verifyctl(repo, "run", "--tier", "lite")  # exit 0: docs/interface.md, run
    assert unborn["result"] == "pass" and unborn["commit"] is None, unborn
    commit_all(repo, "first")
    (repo / "change").write_text("x\n")
    done = verifyctl(repo, "run", "--tier", "lite")
    assert done["result"] == "pass"


BACKENDS = [
    "files",
    pytest.param(
        "reftable",
        marks=pytest.mark.skipif(git_version() < (2, 45), reason="needs git 2.45 or later"),
    ),
]


def snapshot(git_dir: Path) -> dict[str, tuple[bytes, int] | None]:
    """Every file under ``git_dir`` with its bytes and mtime, and every directory (``None``).

    Persistent files only: a file git creates and removes within one command is not seen.
    """
    found: dict[str, tuple[bytes, int] | None] = {}
    for path in sorted(git_dir.rglob("*")):
        name = str(path.relative_to(git_dir))
        found[name] = None if path.is_dir() else (path.read_bytes(), path.stat().st_mtime_ns)
    return found


def stat_dirty_repo(path: Path, backend: str) -> tuple[Path, str]:
    """A repository with a commit, stat-dirty files (a refresh would rewrite the index), a
    staged, an unstaged and an untracked change."""
    path.mkdir()
    init = ["init", "-q", "-b", "main"]
    git(path, *init, *(["--ref-format=reftable"] if backend == "reftable" else []))
    for name in ("one", "two", "three", "edit"):
        (path / name).write_text("content\n")
    first = commit_all(path, "first")
    (path / "later").write_text("x")
    commit_all(path, "later")
    for name in ("one", "two", "three"):
        os.utime(path / name, (1, 1))  # same content, new stat: git would refresh the index
    (path / "edit").write_text("changed\n")
    (path / "staged").write_text("s\n")
    git(path, "add", "staged")
    (path / "new").write_text("new\n")
    return path, first


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_hardened_git_commands_write_no_index_or_refs(tmp_path: Path, backend: str) -> None:
    repo, first = stat_dirty_repo(tmp_path / "repo", backend)
    configure(repo)
    (repo / ".verifyctl.yaml").write_text("version: 1\nlite:\n  - {run: ['true']}\n")
    git_dir = repo / ".git"
    # Control: a plain `git status` does write here (it refreshes the index), so an equal
    # snapshot below says something. Then make the files stat-dirty again.
    before_control = snapshot(git_dir)
    SubprocessGateway().run(
        ("git", "status", "--porcelain"), env=os.environ, cwd=str(repo), timeout=60
    )
    assert snapshot(git_dir) != before_control, "control: plain git status should have written"
    for name in ("one", "two", "three"):
        os.utime(repo / name, (2, 2))  # stat-dirty again
    before = snapshot(git_dir)
    everything(repo, first)  # every command the module can run (tests/test_hardgit.py)
    assert snapshot(git_dir) == before
    for argv, code in (
        (("validate",), 0),
        (("run", "--tier", "lite", "--base", first), 0),
        (("run", "--tier", "lite", "--base", first, "--dry-run"), 0),
    ):
        verifyctl(repo, *argv, code=code)
    assert snapshot(git_dir) == before


def break_ref_storage(repo: Path, backend: str) -> None:
    """Make the ref of the checked-out branch unreadable, as a crash or a bad disk would."""
    if backend == "files":
        (repo / ".git" / "refs" / "heads" / "main").write_text("zzz")
        return
    tables = sorted((repo / ".git" / "reftable").glob("*.ref"))
    assert tables
    for table in tables:
        table.write_bytes(b"garbage, not a reftable")


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_broken_ref_is_reported_the_same_on_every_ref_backend(
    tmp_path: Path, backend: str
) -> None:
    repo, _ = stat_dirty_repo(tmp_path / "repo", backend)
    configure(repo)
    (repo / ".verifyctl.yaml").write_text("version: 1\nlite:\n  - {run: ['true']}\n")
    git(repo, "rm", "-rqf", ".")  # an empty index: git is silent about the broken ref
    break_ref_storage(repo, backend)
    document = verifyctl(repo, "run", "--tier", "lite", code=None)
    assert document["_exit"] != 0, document
    assert document["error"]["code"] == "internal", document


# --- real hung steps ---

# Every pid is written first, so a step killed early on a busy machine still left them. The
# stubborn shell ignores TERM (its sleep inherits that); the handler writes a marker on TERM.
HUNG = """\
version: 1
lite:
  - name: hung
    timeout: 5s
    run:
      - sh
      - -c
      - |
        echo $$ > "$PIDS"/step
        sh -c '
          echo $$ > "$PIDS"/stubborn; trap "" TERM
          sleep 300 & echo $! > "$PIDS"/stubborn-sleep; wait' &
        sh -c '
          trap "echo term > \\$PIDS/term-seen; exit 0" TERM
          echo $$ > "$PIDS"/handler
          sleep 300 & echo $! > "$PIDS"/handler-sleep; wait' &
        sleep 300 &
        echo $! > "$PIDS"/child
        wait
"""
HUNG_NAMES = ("step", "child", "stubborn", "stubborn-sleep", "handler", "handler-sleep")

# A process in another process group of the step's session.
OTHER_GROUP = """\
version: 1
lite:
  - name: other-group
    timeout: 5s
    run:
      - sh
      - -c
      - |
        echo $$ > "$PIDS"/step
        bash -c 'set -m; sleep 300 & echo $! > "$PIDS"/other; wait'
"""


def recorded(
    directory: Path, tracker: Tracker, names: tuple[str, ...] = HUNG_NAMES
) -> dict[str, tuple[int, int]]:
    """``{name: (pid, start time)}`` of the pids a step wrote; each is also tracked, so the
    harness kills a leftover even if an assertion fails before the test cleans up."""
    found = {}
    for name in names:
        pid = int(wait_for(directory / name).strip())
        stat = proc_stat(pid)
        assert stat is not None, name
        tracker.track_pid(pid)
        found[name] = (pid, stat[2])
    return found


def pgrp_of(pid: int) -> int:
    with open(f"/proc/{pid}/stat", "rb") as f:
        data = f.read()
    return int(data[data.rindex(b")") + 2 :].split()[2])


def project_with_pids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declaration: str
) -> tuple[Path, Path]:
    pids = tmp_path / "pids"
    pids.mkdir()
    monkeypatch.setenv("PIDS", str(pids))
    repo = make_project(tmp_path, declaration)
    configure(repo, kill_grace="1s")
    (repo / "change").write_text("x\n")
    return repo, pids


def assert_all_gone(found: dict[str, tuple[int, int]]) -> None:
    alive_now = [name for name, (pid, started) in found.items() if not gone(pid, started)]
    assert alive_now == []


@needs_proc
def test_a_hung_step_and_its_children_are_gone_after_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: Tracker
) -> None:
    repo, pids = project_with_pids(tmp_path, monkeypatch, HUNG)
    child = start(repo, "run", "--tier", "lite")
    assert child.stdout is not None
    found = recorded(pids, tracker)  # while the step runs: the timeout is 5s
    assert all(not gone(pid, started) for pid, started in found.values())
    assert child.wait(timeout=60) == 12
    document = json.loads(child.stdout.read())
    assert [step["status"] for step in document["steps"]] == ["timeout"]
    assert_all_gone(found)
    assert (pids / "term-seen").exists()  # TERM reached the handler (no proof of order)


@needs_proc
def test_a_step_process_in_another_process_group_is_gone_after_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: Tracker
) -> None:
    repo, pids = project_with_pids(tmp_path, monkeypatch, OTHER_GROUP)
    child = start(repo, "run", "--tier", "lite")
    assert child.stdout is not None
    found = recorded(pids, tracker, ("step", "other"))
    step, other = found["step"][0], found["other"][0]
    # Same session, own process group: a group signal of the step would miss it.
    assert pgrp_of(other) != pgrp_of(step)
    assert proc_stat(other) is not None and proc_stat(step) is not None
    assert proc_stat(other)[1] == proc_stat(step)[1]  # type: ignore[index]
    assert child.wait(timeout=60) == 12
    assert [s["status"] for s in json.loads(child.stdout.read())["steps"]] == ["timeout"]
    assert_all_gone(found)


@needs_proc
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_leaves_no_step_process_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: Tracker, signum: signal.Signals
) -> None:
    repo, pids = project_with_pids(
        tmp_path, monkeypatch, HUNG.replace("timeout: 5s", "timeout: 120s")
    )
    child = start(repo, "run", "--tier", "lite")
    assert child.stdout is not None
    found = recorded(pids, tracker)
    child.signal_group(signum)
    assert child.wait(timeout=60) == 12
    document = json.loads(child.stdout.read())
    assert (document["result"], document["reason"]) == ("fail", "interrupted")
    assert_all_gone(found)


@needs_proc
def test_a_killed_verifyctl_leaves_what_its_step_started_running_until_it_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: Tracker
) -> None:
    """SIGKILL cannot be handled, so nothing cleans up the step's session.

    Today only the step's own process dies (the gateway asks for SIGTERM when its parent
    dies, PR_SET_PDEATHSIG); what it started stays behind, orphaned. The next run finds them
    through the lock and is refused ``stale_step`` (docs/interface.md, Locking; design D21),
    without signalling them; once the test has killed them, the next run goes ahead.
    """
    declaration = HUNG.replace("timeout: 5s", "timeout: 300s")
    repo, pids = project_with_pids(tmp_path, monkeypatch, declaration)
    child = start(repo, "run", "--tier", "lite")
    found = recorded(pids, tracker)
    os.kill(child.pid, signal.SIGKILL)  # only verifyctl, not its group
    assert child.wait(timeout=30) != 0
    step_pid, step_start = found["step"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not gone(step_pid, step_start):
        time.sleep(0.05)
    assert gone(step_pid, step_start), "the step process outlived its dead parent"
    survivors = {n: v for n, v in found.items() if n != "step"}
    assert [n for n, (pid, st) in survivors.items() if gone(pid, st)] == []
    # The orphans live on, so the lock entry still names a live session.
    refused = verifyctl(repo, "run", "--tier", "lite", code=20)
    assert refused["error"]["reason"] == "stale_step", refused
    assert [n for n, (pid, st) in survivors.items() if gone(pid, st)] == []  # not signalled
    for pid, started in found.values():
        if alive(pid, started):  # the start time is the guard against a reused pid
            os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not all(gone(p, st) for p, st in found.values()):
        time.sleep(0.05)
    assert_all_gone(found)
    # Nothing of the session is left: the entry is discarded and the run goes ahead (a quick
    # step: the declaration of the hung one would wait for its timeout).
    (repo / ".verifyctl.yaml").write_text("version: 1\nlite:\n  - {run: ['true']}\n")
    assert verifyctl(repo, "run", "--tier", "lite")["result"] == "pass"


# --- a linked worktree, no remote ---


def test_a_linked_worktree_runs_and_shares_the_id_of_its_checkout(tmp_path: Path) -> None:
    repo = make_project(tmp_path, "version: 1\nlite:\n  - {run: [sh, -c, 'pwd > where']}\n")
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
    (linked / "change").write_text("x\n")
    document = verifyctl(linked, "run", "--tier", "lite")
    assert (document["result"], document["repo"]) == ("pass", LOCAL)
    assert document["tree"] == str(linked.resolve())
    assert (linked / "where").read_text().strip() == str(linked.resolve())
    assert not (repo / "where").exists()


def test_a_repository_without_a_remote_is_refused_until_a_local_entry_names_it(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "shop")
    (repo / "f").write_text("one\n")
    (repo / ".verifyctl.yaml").write_text("version: 1\nlite:\n  - {run: ['true']}\n")
    commit_all(repo, "first")
    (repo / "change").write_text("x\n")
    refused = verifyctl(repo, "run", "--tier", "lite", code=10)
    assert refused["reason"] == "not_enabled" and refused["steps"] == []
    configure(repo)
    assert verifyctl(repo, "run", "--tier", "lite")["result"] == "pass"


# --- a clean full pass is found by last ---


def test_a_clean_full_pass_is_found_by_last(tmp_path: Path) -> None:
    repo = make_project(
        tmp_path,
        "version: 1\nlite:\n  - {run: ['true']}\nfull:\n  - {run: [sh, -c, 'echo built']}\n",
    )  # the declaration commit is the change under test
    missing = verifyctl(repo, "last", "--tier", "full", code=10)
    assert missing["error"]["code"] == "not_found"
    base = git(repo, "rev-parse", "HEAD~1").decode().strip()
    done = verifyctl(repo, "run", "--tier", "full", "--base", base)
    assert done["result"] == "pass" and done["dirty"] is False
    found = verifyctl(repo, "last", "--tier", "full")
    assert found["run_id"] == done["run_id"]
    assert verifyctl(repo, "last", "--tier", "lite", code=10)["error"]["code"] == "not_found"
    # A later commit keeps the pass (it is an ancestor); a commit on another line does not.
    (repo / "later").write_text("x\n")
    commit_all(repo, "later")
    assert verifyctl(repo, "last", "--tier", "full")["run_id"] == done["run_id"]
    git(repo, "switch", "-q", "-c", "other", base)
    # `base` has no declaration, so none is in force there and nothing can be found.
    assert not (repo / ".verifyctl.yaml").exists()
    (repo / "other").write_text("x\n")
    commit_all(repo, "other")
    assert verifyctl(repo, "last", "--tier", "full", code=10)["error"]["code"] == "not_found"
    assert verifyctl(repo, "last", "--tier", "full", "--any-branch", code=10)["error"]["code"] == (
        "not_found"
    )
    # The same declaration (same digest) committed on this branch: the pass counts as found by
    # --any-branch, but it is still not an ancestor, so without it nothing is found.
    declare(
        repo,
        "version: 1\nlite:\n  - {run: ['true']}\nfull:\n  - {run: [sh, -c, 'echo built']}\n",
    )
    assert verifyctl(repo, "last", "--tier", "full", code=10)["error"]["code"] == "not_found"
    assert verifyctl(repo, "last", "--tier", "full", "--any-branch")["run_id"] == done["run_id"]
    # A different declaration on this branch does not match the pass, even with --any-branch.
    declare(
        repo, "version: 1\nlite:\n  - {run: ['true']}\nfull:\n  - {run: [sh, -c, 'echo changed']}\n"
    )
    assert verifyctl(repo, "last", "--tier", "full", "--any-branch", code=10)["error"]["code"] == (
        "not_found"
    )


# --- masking of a real secret ---


def test_a_secret_in_step_output_is_masked_everywhere_it_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LIVE_SECRET", SECRET)
    repo = make_project(
        tmp_path,
        "version: 1\nlite:\n"
        "  - name: leak\n"
        '    run: [sh, -c, \'echo "value=$LIVE_SECRET"; echo "tok=$LIVE_TOKEN"; '
        'echo "url=$LIVE_URL"\']\n',
    )  # the secrets are only in the environment: argv is recorded as written
    monkeypatch.setenv("LIVE_TOKEN", TOKEN)
    monkeypatch.setenv("LIVE_URL", "https://u:" + PASSWORD + "@example.com/x")
    configure(repo, mask_env=["LIVE_SECRET"])
    (repo / "change").write_text("x\n")
    child = start(repo, "run", "--tier", "lite")
    assert child.stdout is not None and child.stderr is not None
    assert child.wait(timeout=60) == 0
    out, err = child.stdout.read().decode(), child.stderr.read().decode()
    state = Path(os.environ["XDG_STATE_HOME"]) / "verifyctl"
    written = written_text(state)
    assert "[masked]" in written
    for text in (out, err, written):
        assert SECRET not in text and TOKEN not in text and PASSWORD not in text
