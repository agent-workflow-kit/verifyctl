"""Locating the working tree (interface.md, Working tree).

Git is never left to discover a repository: ``.git`` and ``commondir`` are read here, and the
result is passed to every command as ``--git-dir`` and ``--work-tree``.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass

from .errors import ErrorCode, RefusalReason, VerifyctlError
from .hardgit import HardGit, RepoGit

# TODO(#7): derive the repo id (interface.md, Repo identity) with ``RepoGit.origin_url``.

_POINTER_LIMIT = 64 * 1024  # bytes; `.git`, `commondir` and `gitdir` hold one path


@dataclass(frozen=True)
class WorkTree:
    """Canonical absolute paths."""

    root: str
    git_dir: str
    common_dir: str

    def git(self, git: HardGit) -> RepoGit:
        return git.at(self.git_dir, self.root, self.common_dir)


def _owner(path: str) -> int:
    return os.stat(path).st_uid


def _not_a_tree(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.NOT_A_WORK_TREE, message)


def _looks_like_git_dir(path: str) -> bool:
    if not os.path.lexists(os.path.join(path, "HEAD")):
        return False
    return os.path.isfile(os.path.join(path, "commondir")) or (
        os.path.isdir(os.path.join(path, "objects")) and os.path.isdir(os.path.join(path, "refs"))
    )


def _find_root(start: str) -> str:
    """The first directory at or above ``start`` with a ``.git`` entry."""
    if "\0" in start or not os.path.exists(start):
        raise VerifyctlError(ErrorCode.USAGE, f"no such file or directory: {start!r}")
    try:
        current = os.path.realpath(start)
    except OSError as e:  # a relative start in a deleted current directory
        raise _not_a_tree(f"cannot resolve {start!r}: {e.strerror}") from None
    if not os.path.isdir(current):
        current = os.path.dirname(current)
    while True:
        if os.path.lexists(os.path.join(current, ".git")):
            return current
        if _looks_like_git_dir(current):
            raise _not_a_tree(f"inside a git directory or a bare repository: {current!r}")
        parent = os.path.dirname(current)
        if parent == current:
            raise _not_a_tree(f"not inside a git working tree: {start!r}")
        current = parent


def _read_path(file: str) -> str:
    """The one path a pointer file holds. Only a regular file is opened (never a FIFO)."""
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _not_a_tree(f"not a regular file: {file!r}")
            data = handle.read(_POINTER_LIMIT + 1)
    except OSError as e:
        raise _not_a_tree(f"cannot read {file!r}: {e.strerror}") from None
    text = data.rstrip(b"\r\n")
    if not text or b"\0" in text or len(data) > _POINTER_LIMIT:
        raise _not_a_tree(f"not a git pointer file: {file!r}")
    return os.fsdecode(text)


def _resolve(base: str, path: str) -> str:
    return os.path.realpath(os.path.join(base, path))


def locate(start: str, git: HardGit, *, owner_of: Callable[[str], int] = _owner) -> WorkTree:
    """The working tree containing ``start``.

    A ``.git`` directory is taken as it is. A ``.git`` file is accepted only when the git dir
    points back at this tree. A ``.git`` symlink, and a ``commondir`` in a ``.git`` directory,
    are refused: neither has a back-pointer, so either could borrow another repository.
    """
    root = _find_root(start)
    dot_git = os.path.join(root, ".git")
    mode = os.lstat(dot_git).st_mode
    linked = False
    if stat.S_ISDIR(mode):
        git_dir = common_dir = dot_git
        if os.path.lexists(os.path.join(git_dir, "commondir")):
            raise _not_a_tree(f"a .git directory with a commondir file: {dot_git!r}")
    elif stat.S_ISREG(mode):
        pointer = _read_path(dot_git)
        if not pointer.startswith("gitdir: "):
            raise _not_a_tree(f"not a git pointer file: {dot_git!r}")
        git_dir = common_dir = _resolve(root, pointer.removeprefix("gitdir: "))
        commondir_file = os.path.join(git_dir, "commondir")
        linked = os.path.lexists(commondir_file)
        if linked:
            common_dir = _resolve(git_dir, _read_path(commondir_file))
    else:
        raise _not_a_tree(f".git is neither a directory nor a file: {dot_git!r}")

    if not os.path.lexists(os.path.join(git_dir, "HEAD")) or not os.path.isdir(
        os.path.join(common_dir, "objects")
    ):
        raise _not_a_tree(f"not a git directory: {git_dir!r}")

    for path in (root, git_dir, common_dir):
        if owner_of(path) != os.geteuid():
            raise VerifyctlError(
                ErrorCode.REFUSED,
                f"owned by another user: {path!r}",
                RefusalReason.UNTRUSTED_TREE,
            )

    if linked:
        back_file = os.path.join(git_dir, "gitdir")
        if os.path.dirname(git_dir) != os.path.join(common_dir, "worktrees") or (
            _resolve(git_dir, _read_path(back_file)) != dot_git
        ):
            raise _not_a_tree(f"the git directory does not point back at this tree: {root!r}")
    elif stat.S_ISREG(mode):
        setting = git.at(git_dir, root, common_dir).worktree_setting(git_dir)
        if setting is None or _resolve(git_dir, setting) != root:
            raise _not_a_tree(
                f"the git directory does not point back at this tree (core.worktree): {root!r}"
            )
    return WorkTree(root, git_dir, common_dir)
