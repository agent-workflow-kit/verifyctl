"""Live tests: real git and real processes through the real command line.

Not part of ``make verify`` or CI (``make live``; see docs/live-checklist.md). Every command
is ``python -m verifyctl --json ...`` in a child process under the private HOME and XDG
directories of ``tests/conftest.py``; the harness there also fails a test that leaves a
process behind.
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
from tests.proc_util import HAS_PROC, alive, proc_stat
from tests.test_hardgit import Markers, hostile_repo, index_of
from verifyctl.gateway import ChildSpec, SubprocessGateway

pytestmark = pytest.mark.live

SECRET = "live-secret-value-8f3a91c2"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
LOCAL = "local/live"

needs_proc = pytest.mark.skipif(not HAS_PROC, reason="needs /proc (#18)")


def git_version() -> tuple[int, ...]:
    text = git(Path.cwd(), "--version").decode()
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text)
    assert match is not None, text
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
    markers = Markers(tmp_path / "markers")
    repo, first = hostile_repo(tmp_path / "repo", markers)
    configure(repo)
    declare_step = "version: 1\nlite:\n  - {name: ok, run: ['true']}\n"
    (repo / ".verifyctl.yaml").write_text(declare_step, encoding="utf-8")
    before = index_of(repo)
    for argv in (
        ("validate",),
        ("show-declaration",),
        ("run", "--tier", "lite", "--base", first, "--dry-run"),
        ("run", "--tier", "lite", "--base", first),
        ("last", "--tier", "lite"),
    ):
        verifyctl(repo, *argv, code=None)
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
    unborn = verifyctl(repo, "run", "--tier", "lite", code=None)
    assert unborn.get("error", {}).get("code") != "internal", unborn
    commit_all(repo, "first")
    (repo / "change").write_text("x\n")
    done = verifyctl(repo, "run", "--tier", "lite")
    assert done["result"] == "pass"


# --- real hung steps ---

HUNG = """\
version: 1
lite:
  - name: hung
    timeout: 1s
    run:
      - sh
      - -c
      - |
        (trap '' TERM; sleep 300) &
        sleep 300 &
        echo $! > "$PIDS"/child
        echo $$ > "$PIDS"/step
        wait
"""


def pids_of(directory: Path) -> list[tuple[int, int]]:
    found = []
    for name in ("child", "step"):
        pid = int(wait_for(directory / name).strip())
        stat = proc_stat(pid)
        assert stat is not None
        found.append((pid, stat[2]))
    return found


@needs_proc
def test_a_hung_step_and_its_children_are_gone_after_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = tmp_path / "pids"
    pids.mkdir()
    monkeypatch.setenv("PIDS", str(pids))
    repo = make_project(tmp_path, HUNG)
    configure(repo, kill_grace="1s")
    (repo / "change").write_text("x\n")
    child = start(repo, "run", "--tier", "lite")
    assert child.stdout is not None
    found = pids_of(pids)  # while the step runs
    assert all(not gone(pid, started) for pid, started in found)
    assert child.wait(timeout=60) == 12
    document = json.loads(child.stdout.read())
    assert [step["status"] for step in document["steps"]] == ["timeout"]
    assert all(gone(pid, started) for pid, started in found)


@needs_proc
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_leaves_no_step_process_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signum: signal.Signals
) -> None:
    pids = tmp_path / "pids"
    pids.mkdir()
    monkeypatch.setenv("PIDS", str(pids))
    repo = make_project(tmp_path, HUNG.replace("timeout: 1s", "timeout: 120s"))
    configure(repo, kill_grace="1s")
    (repo / "change").write_text("x\n")
    child = start(repo, "run", "--tier", "lite")
    assert child.stdout is not None
    found = pids_of(pids)
    child.signal_group(signum)
    assert child.wait(timeout=60) == 12
    document = json.loads(child.stdout.read())
    assert (document["result"], document["reason"]) == ("fail", "interrupted")
    assert all(gone(pid, started) for pid, started in found)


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
    (repo / "other").write_text("x\n")
    commit_all(repo, "other")
    assert verifyctl(repo, "last", "--tier", "full", code=10)["error"]["code"] == "not_found"
    assert verifyctl(repo, "last", "--tier", "full", "--any-branch")["run_id"] == done["run_id"]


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
    monkeypatch.setenv("LIVE_URL", "https://u:hunter2pw@example.com/x")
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
        assert SECRET not in text and TOKEN not in text and "hunter2pw" not in text
