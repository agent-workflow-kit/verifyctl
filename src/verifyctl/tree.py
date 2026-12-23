"""Locating the working tree (interface.md, Working tree) and its repo id (Repo identity).

Git is never left to discover a repository: ``.git`` and ``commondir`` are read here, and the
result is passed to every command as ``--git-dir`` and ``--work-tree``.
"""

from __future__ import annotations

import contextlib
import enum
import errno
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass

from .config import Config
from .errors import ErrorCode, RefusalReason, VerifyctlError
from .hardgit import HardGit, RepoGit

_POINTER_LIMIT = 64 * 1024  # bytes; `.git`, `commondir` and `gitdir` hold one path

_URL_LIMIT = 2048
_DEFAULT_PORTS = {"http": 80, "https": 443, "ssh": 22, "git": 9418}
_HOST = re.compile(r"[a-z0-9][a-z0-9.-]*")
_PORT = re.compile(r"[1-9][0-9]{0,4}")
_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")
# Printable ASCII, without what one URL parser reads differently from another.
_URL_TEXT = re.compile(r"[!-~]+")
_AMBIGUOUS = frozenset("?#\\%[]")


@dataclass(frozen=True)
class WorkTree:
    """Canonical absolute paths."""

    root: str
    git_dir: str
    common_dir: str

    def git(self, git: HardGit) -> RepoGit:
        return git.at(self.git_dir, self.root, self.common_dir)


def real_path(path: str) -> str:
    """``os.path.realpath``, except that a symlink chain it cannot follow is an ``OSError``.

    The kernel resolves the path first (``ELOOP`` past 40 links): Python's ``realpath`` follows a
    chain by recursion, so a repository with a long one would end the command with a
    ``RecursionError``, and past a loop it would collapse the rest of the path as text.
    """
    try:
        os.stat(path)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENAMETOOLONG):
            raise
    try:
        return os.path.realpath(path)
    except RecursionError:
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP)) from None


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


class _Outside(VerifyctlError):
    """There is no working tree here, as opposed to one that is refused."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.NOT_A_WORK_TREE, message)


def find_root(start: str) -> str | None:
    """The root of the working tree around ``start``; ``None`` when it is in none. The root is
    not checked: ``locate`` does that."""
    try:
        return _find_root(start)
    except _Outside:
        return None


def _find_root(start: str) -> str:
    """The first directory at or above ``start`` with a ``.git`` entry."""
    if "\0" in start or not os.path.exists(start):
        raise VerifyctlError(ErrorCode.USAGE, f"no such file or directory: {start!r}")
    try:
        current = real_path(start)
    except OSError as e:  # a relative start in a deleted current directory
        raise _not_a_tree(f"cannot resolve {start!r}: {e.strerror}") from None
    if not os.path.isdir(current):
        current = os.path.dirname(current)
    while True:
        try:
            os.lstat(os.path.join(current, ".git"))
            return current
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as e:  # absent is not the same as unreadable
            raise _not_a_tree(f"cannot check {current!r} for .git: {e.strerror}") from None
        if _looks_like_git_dir(current):
            raise _Outside(f"inside a git directory or a bare repository: {current!r}")
        parent = os.path.dirname(current)
        if parent == current:
            raise _Outside(f"not inside a git working tree: {start!r}")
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
    """The real path of ``path`` (from a file of the repository) below ``base``."""
    try:
        return real_path(os.path.join(base, path))
    except OSError as error:
        raise _not_a_tree(f"cannot resolve a path of the repository: {error.strerror}") from None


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


def remote_id(url: str) -> str | None:
    """``host/<project path>`` of a remote URL; ``None`` for anything else.

    A URL that could be read as naming another host than the one it contacts gives no id: the
    id decides what may run.
    """
    if len(url) > _URL_LIMIT or not _URL_TEXT.fullmatch(url) or _AMBIGUOUS & set(url):
        return None
    port = ""
    if "://" in url:
        scheme, _, rest = url.partition("://")
        if scheme not in _DEFAULT_PORTS:
            return None
        authority, _, path = rest.partition("/")
        if authority.count("@") > 1:
            return None
        host, colon, port = authority.rpartition("@")[2].partition(":")
        if colon:
            if not _PORT.fullmatch(port) or int(port) > 65535:
                return None
            port = "" if int(port) == _DEFAULT_PORTS[scheme] else f":{port}"
    else:
        # scp-like: a colon before the first slash. Otherwise it is a local path.
        authority, colon, path = url.partition(":")
        if not colon or "/" in authority or path.startswith(":") or authority.count("@") > 1:
            return None
        host = authority.rpartition("@")[2]
        if host.lower() in ("file", *_DEFAULT_PORTS):  # a mistyped URL
            return None
        path = path.removeprefix("/")
    host = host.lower()
    segments = path.removesuffix(".git").split("/")
    if not _HOST.fullmatch(host) or host == "local":  # only a ``local/`` entry names that
        return None
    if not all(_SEGMENT.fullmatch(s) and s not in (".", "..", ".git") for s in segments):
        return None
    return f"{host}{port}/{'/'.join(segments)}"


class Binding(enum.Enum):
    """What a ``clone`` path gives: nothing there, a git dir that cannot be read, or a git dir."""

    MISSING = "missing"
    UNREADABLE = "unreadable"
    FOUND = "found"


# The device and inode of a directory: two spellings of one path (case folding, a bind mount,
# normalisation) are the same directory and compare equal.
DirId = tuple[int, int]


def _dir_id(path: str) -> DirId | None:
    try:
        found = os.stat(path)
    except (OSError, ValueError):
        return None
    # an inode of 0 is no identity: two unrelated directories could both show it
    if not stat.S_ISDIR(found.st_mode) or found.st_ino == 0:
        return None
    return (found.st_dev, found.st_ino)


def _is_bare_shape(path: str) -> bool:
    """Whether ``path`` has the three things a git dir has: a ``HEAD`` file and ``objects`` and
    ``refs`` directories. A linked worktree's git dir has no ``objects``, so it is not one. The
    ``.git`` directory of a checkout is not one either (bind the checkout): that was never
    supported and stays unreadable."""
    if os.path.basename(real_path(path)) == ".git":
        return False
    return (
        os.path.isfile(os.path.join(path, "HEAD"))
        and os.path.isdir(os.path.join(path, "objects"))
        and os.path.isdir(os.path.join(path, "refs"))
    )


def _structural_common_dir(clone: str) -> str | None:
    """The common git dir of the checkout at ``clone`` from its ``.git`` entry alone, or of the
    bare repository ``clone`` is (#85).

    The bare shape is considered only when there is no ``.git`` entry (``ENOENT`` or
    ``ENOTDIR``): a directory that then has the shape of a git dir (``_is_bare_shape``) is a
    bare repository and is its own common dir; a ``commondir`` file in it is ignored, as in a
    ``.git`` directory. With any ``.git`` entry only the logic below applies, as before #85, so
    nothing a 1.0 checkout was read as changes. ``core.bare`` is never read.

    A ``.git`` directory is the common dir; a ``commondir`` file in it is ignored, so writing
    one cannot shed a binding. A ``.git`` file is followed to its git dir; one that has a
    ``commondir`` file and sits inside a ``worktrees`` directory is a linked worktree's, as in
    ``locate``, and the common dir is the directory that holds ``worktrees`` (the content of
    that file is session-writable and ignored). Any other git dir, whatever its parent is
    called, is its own common dir, so both functions say the same. None of
    the health checks of ``locate`` is made: the tree being run has passed them, and this only
    says which directory the clone is of.
    """
    dot_git = os.path.join(clone, ".git")
    try:
        try:
            mode = os.lstat(dot_git).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return clone if _is_bare_shape(clone) else None
        if stat.S_ISDIR(mode):
            return dot_git
        if not stat.S_ISREG(mode):  # a symlink has no back-pointer to check, as in locate
            return None
        pointer = _read_path(dot_git)
        if not pointer.startswith("gitdir: "):
            return None
        git_dir = _resolve(clone, pointer.removeprefix("gitdir: "))
        parent = os.path.dirname(git_dir)
        linked = os.path.lexists(os.path.join(git_dir, "commondir"))
        if linked and os.path.basename(parent) == "worktrees":
            return os.path.dirname(parent)
        return git_dir
    except (OSError, ValueError, VerifyctlError):
        return None


def bound_common_dir(clone: str) -> tuple[Binding, DirId | None]:
    """The common git dir of the repository a ``clone`` path names (interface.md, Binding an
    entry to its repository). ``MISSING`` when nothing exists at the path (only ``ENOENT`` and
    ``ENOTDIR`` say so) or it is an empty directory (an unmounted mount point), ``UNREADABLE``
    when something does and no git dir can be derived from it (a directory with no ``.git``, a
    malformed or dangling pointer, a path that cannot be examined): that must not read as
    "matches nothing"."""
    try:
        found = os.stat(clone)
        if stat.S_ISDIR(found.st_mode) and not os.listdir(clone):
            return Binding.MISSING, None
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return Binding.MISSING, None
    except OSError:
        return Binding.UNREADABLE, None
    common = _structural_common_dir(clone)
    found = None if common is None else _dir_id(common)
    return (Binding.UNREADABLE, None) if found is None else (Binding.FOUND, found)


def _inside(path: str, directory: str) -> bool:
    return os.path.commonpath((path, directory)) == directory


def _linked_roots(common_dir: str) -> list[str]:
    """The roots of the linked worktrees the common dir names; a broken entry names none."""
    worktrees = os.path.join(common_dir, "worktrees")
    try:
        names = os.listdir(worktrees)
    except OSError:
        return []
    roots = []
    for name in names:
        entry = os.path.join(worktrees, name)
        try:
            dot_git = _read_path(os.path.join(entry, "gitdir"))
            if os.path.basename(dot_git) == ".git":
                roots.append(_resolve(entry, os.path.dirname(dot_git)))
        except VerifyctlError:
            continue
    return roots


def _checkouts(tree: WorkTree, repo: RepoGit) -> list[str]:
    """Every working tree of the repository that is known."""
    checkouts = [tree.root, *_linked_roots(tree.common_dir)]
    if os.path.basename(tree.common_dir) == ".git":
        checkouts.append(os.path.dirname(tree.common_dir))
    else:
        main = repo.worktree_setting(tree.common_dir)
        if main is not None:
            with contextlib.suppress(VerifyctlError):  # one that cannot be resolved names none
                checkouts.append(_resolve(tree.common_dir, main))
    return checkouts


def _branch_controlled(file: str, common_dir: str, checkouts: list[str]) -> bool:
    """Whether a checkout of a branch can change what ``file`` reads.

    Tested are the target of ``file``, and ``file`` and each directory it passes through by
    name, with only the directory holding it resolved: a symlink in a tree counts however the
    tree was reached. ``file`` is not normalised, as ``..`` after a symlink is not lexical.
    """
    try:
        paths = [real_path(file)]
        while (parent := os.path.dirname(file)) != file:
            name = os.path.basename(file)
            if name not in ("", ".", ".."):
                paths.append(os.path.join(real_path(parent), name))
            file = parent
    except OSError:
        return True  # what cannot be resolved cannot be shown to be out of a branch's reach
    return any(
        # what holds the common dir holds more than a branch's files
        not _inside(path, common_dir)
        and not _inside(common_dir, path)
        and any(path != c and _inside(path, c) for c in checkouts)
        for path in paths
    )


def _origin_url(tree: WorkTree, git: HardGit) -> str | None:
    """The URL a fetch from ``origin`` uses, unless a branch could have chosen it."""
    repo = tree.git(git)
    values = repo.origin_urls(tree.common_dir)
    # an empty value resets the list in newer git: what is used then depends on the version
    if not values or not all(value for _, value in values):
        return None
    checkouts = _checkouts(tree, repo)
    # a file that only includes another chooses the URL as much as one that holds it
    origins = [origin for origin, _ in values] + repo.include_origins(tree.common_dir)
    for origin in dict.fromkeys(origins):
        if not origin.startswith("file:"):
            return None
        file = os.path.join(tree.root, origin.removeprefix("file:"))
        if _branch_controlled(file, tree.common_dir, checkouts):
            return None
    return values[0][1]


def origin_id(tree: WorkTree, git: HardGit) -> str | None:
    """The id that ``origin`` gives, whether or not a ``local/`` entry wins over it."""
    url = _origin_url(tree, git)
    return None if url is None else remote_id(url)


@dataclass(frozen=True)
class Identity:
    """The repo id of a working tree, or why it has none that a caller should say."""

    repo_id: str | None
    note: str | None = None


def _shown(key: str) -> str:
    return key[:200]


def identify(tree: WorkTree, git: HardGit, config: Config) -> Identity:
    """interface.md, Repo identity, rule 1 (an entry with a ``clone``, ``local/`` first), else
    rule 2 (``origin``), else none. A tree no binding matches gets no id when it could reach a
    bound entry by its URL, or when a binding cannot be read."""
    mine = _dir_id(tree.common_dir)
    matched: list[str] = []
    unreadable: list[str] = []
    for key, entry in config.repos.items():
        if entry.clone is None:
            continue
        state, found = bound_common_dir(entry.clone)
        if state is Binding.UNREADABLE:
            unreadable.append(key)
        elif state is Binding.FOUND and found == mine:
            matched.append(key)
    local = [k for k in matched if k.startswith("local/")]
    bound = [k for k in matched if not k.startswith("local/")]
    for group in (local, bound):  # also when a local/ entry would win over the bound ones
        if len(group) > 1:
            raise VerifyctlError(
                ErrorCode.INVALID_CONFIG,
                f"repos.{_shown(group[0])} and repos.{_shown(group[1])}: "
                "both have a clone of this repository",
            )
    if local or bound:
        return Identity((local or bound)[0])
    if unreadable:
        return Identity(
            None,
            f"repos.{_shown(unreadable[0])}.clone exists but its git directory cannot be read",
        )
    remote = origin_id(tree, git)
    entry = None if remote is None else config.repos.get(remote)
    if remote is not None and entry is not None:
        if entry.clone is not None:
            return Identity(None, f"repos.{_shown(remote)} is bound to another checkout")
        if config.require_clone:
            return Identity(None, f"repos.{_shown(remote)} has no clone and require_clone is on")
    return Identity(remote)


def repo_id(tree: WorkTree, git: HardGit, config: Config) -> str | None:
    return identify(tree, git, config).repo_id
