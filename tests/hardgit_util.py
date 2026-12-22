"""Shared helpers for the tests of tree.py, hardgit.py and changes.py."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from verifyctl import changes, tree
from verifyctl.gateway import Completed, SubprocessGateway
from verifyctl.hardgit import HardGit, RepoGit


class RecordingGateway(SubprocessGateway):
    """The real gateway, keeping every argv and environment given to ``run``."""

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.new_sessions: list[bool] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
        cwd: str | None = None,
        new_session: bool = False,
    ) -> Completed:
        self.argvs.append(list(argv))
        self.envs.append(dict(env))
        self.new_sessions.append(new_session)
        return super().run(argv, env=env, timeout=timeout, cwd=cwd, new_session=new_session)


def hard_git(gateway: SubprocessGateway | None = None, **kwargs) -> HardGit:
    return HardGit.find(gateway or SubprocessGateway(), os.environ, **kwargs)


def open_tree(start: Path, git: HardGit | None = None) -> tuple[tree.WorkTree, RepoGit]:
    git = git or hard_git()
    found = tree.locate(str(start), git)
    return found, found.git(git)


def detect(start: Path, base: str = "HEAD") -> changes.Changes:
    found, repo = open_tree(start)
    return changes.detect(repo, found, base)
