"""Real git repositories for tests, under the private config of ``isolated_env``."""

from __future__ import annotations

import os
from pathlib import Path

from verifyctl.gateway import SubprocessGateway


def git(cwd: Path, *args: str) -> bytes:
    """Run git in ``cwd`` with the test's environment; fail on a non-zero exit."""
    done = SubprocessGateway().run(("git", *args), env=os.environ, cwd=str(cwd), timeout=60)
    assert done.returncode == 0, f"git {args}: {done.stderr!r}"
    return done.stdout


def make_repo(path: Path) -> Path:
    """An empty repository (no commit yet) at ``path``."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    return path


def commit_all(repo: Path, message: str = "commit") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD").decode().strip()
