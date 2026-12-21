"""The harness itself: isolation and the process tracker."""

import os
import sys
from pathlib import Path

from tests.git_util import commit_all, git, make_repo
from tests.proc_util import Tracker, alive, proc_stat
from verifyctl.gateway import ChildSpec, Stderr, SubprocessGateway


def test_environment_is_private(isolated_env: Path, tmp_path: Path) -> None:
    assert os.environ["HOME"] == str(isolated_env)
    assert isolated_env.is_relative_to(tmp_path)
    assert os.environ["XDG_CONFIG_HOME"].startswith(str(isolated_env))
    assert os.environ["XDG_STATE_HOME"].startswith(str(isolated_env))
    assert [n for n in os.environ if n.startswith("GIT_")] == ["GIT_CONFIG_NOSYSTEM"]


def test_git_sees_only_the_private_config(tmp_path: Path, isolated_env: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    sha = commit_all(repo)
    assert len(sha) == 40
    origins = git(repo, "config", "--list", "--show-origin").decode().splitlines()
    allowed = (f"file:{isolated_env}/.gitconfig\t", "file:.git/config\t")
    assert origins and all(line.startswith(allowed) for line in origins)


def test_tracker_records_gateway_children(tracker: Tracker) -> None:
    done = SubprocessGateway().run((sys.executable, "-c", "pass"), env=os.environ, timeout=60)
    assert done.returncode == 0
    assert len(tracker.children) == 1


def test_teardown_kills_a_leader_and_what_it_left_in_its_session(tracker: Tracker) -> None:
    # The leader starts a child in a process group of its own, then either stays or exits.
    code = (
        "import subprocess,sys,time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " process_group=0, stdout=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(float(sys.argv[1]))\n"
    )
    for linger in ("60", "0"):
        spec = ChildSpec(
            (sys.executable, "-c", code, linger),
            env=os.environ,
            stderr=Stderr.DEVNULL,
            new_session=True,
        )
        child = SubprocessGateway().start(spec)
        assert child.stdout is not None
        grandchild = int(child.stdout.readline())
        child.stdout.close()
        stat = proc_stat(grandchild)
        assert stat is not None
        if linger == "0":
            assert child.wait(60) == 0  # reaped before teardown
        leaked = tracker.teardown()
        assert grandchild in leaked
        assert (child.pid in leaked) == (linger == "60")
        assert not alive(grandchild, stat[2])


def test_expected_survivor_is_killed_but_not_reported(tracker: Tracker) -> None:
    spec = ChildSpec(
        (sys.executable, "-c", "import time; time.sleep(60)"), env=os.environ, stderr=Stderr.DEVNULL
    )
    child = SubprocessGateway().start(spec)
    tracker.expect_survivor(child.pid)
    assert tracker.teardown() == []
    assert child.poll() is not None
    assert child.stdout is not None
    child.stdout.close()
