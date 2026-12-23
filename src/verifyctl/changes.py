"""Changed-file detection (interface.md, Changed files).

Committed and staged changes come from comparing listings; only unstaged and untracked ones come
from ``git status``. Paths are the bytes git prints, relative to the tree root; they are compared
and written. No listed file is opened. Only submodule paths are looked at on disk (``lstat``, and
the names in the directory), because ``git status`` is told to ignore submodules, and the
unstaged and untracked ones (``lstat`` alone, to tell a symlink from a file).
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass

from .errors import ErrorCode, VerifyctlError
from .hardgit import RepoGit
from .logs import PATH_UNSAFE
from .tree import WorkTree

BASE_FILE_LIMIT = 256 * 1024
SHALLOW_WALK_LIMIT = 1000  # commits looked at when HEAD moved past a pinned base

MAX_SHOWN_PATHS = 200
MAX_SHOWN_BYTES = 16384  # of path text in all
MAX_SHOWN_PATH_BYTES = 512

# What a path shows as U+FFFD: what step logs clean (which includes the lone surrogates that
# ``surrogateescape`` makes of invalid bytes), and also tab, newline and carriage return.
_PATH_UNSAFE = PATH_UNSAFE

Entries = dict[bytes, tuple[bytes, bytes]]  # path -> (mode, object name)


@dataclass(frozen=True)
class Base:
    ref: str
    commit: str
    merge_base: str


@dataclass(frozen=True)
class WorktreeState:
    """What differs from ``HEAD`` in the index and the working tree."""

    staged: frozenset[bytes]
    unstaged: frozenset[bytes]  # every path ``git status`` reports for a tracked file
    untracked: frozenset[bytes]  # a nested repository is one entry with a trailing "/"
    links: frozenset[bytes] = frozenset()  # paths the index holds as a symlink or a gitlink

    @property
    def dirty(self) -> bool:
        return bool(self.staged or self.unstaged or self.untracked)


@dataclass(frozen=True)
class Changes:
    head: str | None  # None in a repository with no commit
    base: Base | None
    paths: tuple[bytes, ...]  # unique, sorted by bytes
    dirty: bool
    # Of ``paths``, those that stand for a whole directory: a symlink or a submodule (in the
    # base, ``HEAD`` or the index) and a nested repository (a trailing "/"). Glob patterns are
    # tried below these only (interface.md, Selection).
    entries: frozenset[bytes] = frozenset()


def _bad_base(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.BAD_BASE, message)


def resolve_base(
    repo: RepoGit, tree: WorkTree, ref: str, head: str | None, pinned: str | None = None
) -> Base | None:
    """``ref`` and its merge base with ``head``; ``None`` for the default with no commit.

    ``pinned`` is the commit ``ref`` was resolved to earlier: it is used as is, so only the
    merge base is measured against the (possibly newer) ``head``.
    """
    if head is None:
        if ref != "HEAD":
            raise _bad_base(f"the repository has no commit; --base {ref!r} cannot be used")
        return None
    if not ref or "\0" in ref:
        raise _bad_base(f"not a commit: {ref!r}")
    if pinned is not None:
        commit = pinned
    else:
        commit = head if ref == "HEAD" else repo.resolve_commit(ref)
    if commit is None:
        raise _bad_base(f"not a commit: {ref!r}")
    if commit == head:
        return Base(ref, commit, head)
    if os.path.lexists(os.path.join(tree.common_dir, "shallow")):
        if pinned is not None and repo.reaches(head, commit, SHALLOW_WALK_LIMIT):
            # HEAD moved on from the pinned commit: it is itself the merge base, and the
            # commits between are all present, so the cut history is no obstacle
            return Base(ref, commit, commit)
        raise _bad_base(
            f"--base {ref!r} cannot be used: the clone is shallow, so its history is cut;"
            " use --scope all or git fetch --unshallow"
        )
    merge_base = repo.merge_base(commit, head)
    if merge_base is None:
        raise _bad_base(f"--base {ref!r} has no merge base with HEAD")
    return Base(ref, commit, merge_base)


def _records(data: bytes) -> list[bytes]:
    return [record for record in data.split(b"\0") if record]


def _unexpected(command: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERNAL, f"unexpected output of git {command}")


def _tree_entries(repo: RepoGit, commit: str) -> Entries:
    entries: Entries = {}
    for record in _records(repo.ls_tree(commit)):
        meta, tab, path = record.partition(b"\t")
        fields = meta.split(b" ")
        if not tab or len(fields) != 3:
            raise _unexpected("ls-tree")
        entries[path] = (fields[0], fields[2])
    return entries


def _index_entries(repo: RepoGit) -> tuple[Entries, set[bytes]]:
    """The merged entries of the index, and the unmerged paths."""
    entries: Entries = {}
    unmerged: set[bytes] = set()
    for record in _records(repo.ls_files()):
        meta, tab, path = record.partition(b"\t")
        fields = meta.split(b" ")
        if not tab or len(fields) != 3:
            raise _unexpected("ls-files")
        if fields[2] == b"0":
            entries[path] = (fields[0], fields[1])
        else:
            unmerged.add(path)
    return entries, unmerged


_LINK_MODES = (b"120000", b"160000")


def _links(entries: Entries) -> frozenset[bytes]:
    return frozenset(path for path, (mode, _) in entries.items() if mode in _LINK_MODES)


def _symlinks(root: bytes, paths: Iterable[bytes]) -> frozenset[bytes]:
    """The ``paths`` that are a symlink on disk now (``lstat``, nothing is followed or opened).

    ``lstat`` follows the links of the directories above a path, so a path below a directory that
    was replaced by a symlink may be marked: this can over-mark (more is selected), never
    under-mark.
    """
    found = set()
    for path in paths:
        try:
            if stat.S_ISLNK(os.lstat(os.path.join(root, path)).st_mode):
                found.add(path)
        except OSError:
            continue
    return frozenset(found)


def _differing(old: Entries, new: Entries) -> set[bytes]:
    """Paths added, deleted or changed (a rename is both of its names)."""
    return {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}


def _status(repo: RepoGit) -> tuple[set[bytes], set[bytes]]:
    """``(tracked, untracked)`` paths of ``status --porcelain=v2``."""
    tracked: set[bytes] = set()
    untracked: set[bytes] = set()
    # fields before the path, by record type
    skip = {b"1": 8, b"u": 10}
    for record in _records(repo.status()):
        kind = record[:1]
        if kind == b"#":  # a header the repository config can ask for
            continue
        if kind == b"?":
            untracked.add(record[2:])
            continue
        fields = record.split(b" ", skip.get(kind, 0))
        if kind not in skip or len(fields) != skip[kind] + 1:
            raise _unexpected("status")
        tracked.add(fields[-1])
    return tracked, untracked


def _submodule_is_damaged(root: bytes, path: bytes) -> bool:
    """Whether the gitlink at ``path`` is gone, replaced, or holds files without a ``.git``.

    No symlink is followed. An empty directory (not initialised) is fine; anything that cannot
    be looked at counts as damaged.
    """
    current = root
    try:
        for part in path.split(b"/"):
            current = os.path.join(current, part)
            if not stat.S_ISDIR(os.lstat(current).st_mode):
                return True
        names = os.listdir(current)
    except OSError:
        return True
    return bool(names) and b".git" not in names


def _damaged_submodules(repo: RepoGit, index: Entries) -> set[bytes]:
    return {
        path
        for path, (mode, _) in index.items()
        if mode == b"160000" and _submodule_is_damaged(os.fsencode(repo.root), path)
    }


def _worktree_state(repo: RepoGit, head_entries: Entries) -> WorktreeState:
    index, unmerged = _index_entries(repo)
    tracked, untracked = _status(repo)
    staged = _differing(head_entries, index) | unmerged
    tracked |= _damaged_submodules(repo, index)
    return WorktreeState(frozenset(staged), frozenset(tracked), frozenset(untracked), _links(index))


def worktree_state(repo: RepoGit, head: str | None) -> WorktreeState:
    return _worktree_state(repo, {} if head is None else _tree_entries(repo, head))


def detect(
    repo: RepoGit,
    tree: WorkTree,
    base_ref: str = "HEAD",
    pinned: str | None = None,
) -> Changes:
    """The union of committed (merge base to ``HEAD``), staged, unstaged and untracked paths.

    ``pinned`` is the commit ``base_ref`` resolved to before the lock (the commit a
    ``base_only`` declaration was read from): ``base_ref`` is not resolved again, but ``HEAD``
    and the merge base are measured now.
    """
    head = repo.head()
    base = resolve_base(repo, tree, base_ref, head, pinned)
    head_entries = {} if head is None else _tree_entries(repo, head)
    state = _worktree_state(repo, head_entries)
    committed: set[bytes] = set()
    links = _links(head_entries) | state.links
    if base is not None and base.merge_base != head:
        base_entries = _tree_entries(repo, base.merge_base)
        committed = _differing(base_entries, head_entries)
        links |= _links(base_entries)
    paths = committed | state.staged | state.unstaged | state.untracked
    # Not in the index as a link: a symlink that was just made or put in the place of a file.
    links |= _symlinks(os.fsencode(repo.root), state.unstaged | state.untracked)
    entries = frozenset(path for path in paths if path in links or path.endswith(b"/"))
    return Changes(head, base, tuple(sorted(paths)), state.dirty, entries)


def base_file(repo: RepoGit, commit: str, name: str) -> bytes | None:
    """The root file ``name`` at ``commit``; ``None`` when missing or unreadable.

    Unreadable: a symlink or other non-blob, over 256 KiB, or an object that cannot be read.
    """
    records = _records(repo.ls_tree_entry(commit, name))
    if len(records) != 1:
        return None
    fields = records[0].partition(b"\t")[0].split(b" ")
    if len(fields) != 3 or fields[0] not in (b"100644", b"100755") or fields[1] != b"blob":
        return None
    object_name = fields[2].decode("ascii")
    size = repo.blob_size(object_name)
    if size is None or size > BASE_FILE_LIMIT:
        return None
    return repo.blob(object_name)


def write_changed_files(file: str, paths: Iterable[bytes]) -> None:
    """Create ``file`` (mode 0600; it must not exist) with each path NUL-terminated."""
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.writelines(path + b"\0" for path in paths)


@dataclass(frozen=True)
class ShownPaths:
    """The ``changed_files`` fields of a result (interface.md, Changed files in the result)."""

    files: list[str]
    truncated: bool
    altered: int  # of the listed paths


def _shown(path: bytes) -> tuple[str, bool]:
    """``path`` as JSON-safe text, and whether it differs from the bytes on disk.

    Each invalid byte and each control, invisible or bidirectional character becomes one
    U+FFFD, one for one (no sequence is removed); text over 512 bytes is cut at a character.
    """
    text = _PATH_UNSAFE.sub("\ufffd", path.decode("utf-8", errors="surrogateescape"))
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_SHOWN_PATH_BYTES:
        text = encoded[:MAX_SHOWN_PATH_BYTES].decode("utf-8", errors="ignore")
        return text, True
    return text, text.encode("utf-8", errors="surrogateescape") != path


def shown_text(text: str) -> str:
    """Repository text (a glob pattern) as a path is shown: the same replacements and cut."""
    return _shown(text.encode("utf-8", errors="surrogateescape"))[0]


def shown_paths(paths: Iterable[bytes]) -> ShownPaths:
    """The first paths of the sorted list that fit 200 paths and 16384 bytes of text."""
    files: list[str] = []
    altered = 0
    size = 0
    truncated = False
    for path in paths:
        text, changed = _shown(path)
        size += len(text.encode("utf-8"))
        if len(files) == MAX_SHOWN_PATHS or size > MAX_SHOWN_BYTES:
            truncated = True
            break
        files.append(text)
        altered += changed
    return ShownPaths(files, truncated, altered)
