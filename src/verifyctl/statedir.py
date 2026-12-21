"""Where state lives (interface.md, Records and logs): private directories under
``$XDG_STATE_HOME/verifyctl``.

Directories are opened one below the other without following a symlink, and files are then
made relative to the returned descriptor, so a path swapped later cannot redirect a write.
Parents of the state directory may be symlinks (a relocated ``~/.local/state``).
"""

from __future__ import annotations

import os
import stat

from verifyctl.config import home_dir
from verifyctl.errors import ErrorCode, VerifyctlError

DIR_MODE = 0o700
_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def state_root() -> str:
    """``$XDG_STATE_HOME/verifyctl`` (only when absolute), else under ``HOME``."""
    xdg = os.environ.get("XDG_STATE_HOME", "")
    base = xdg if xdg.startswith("/") else os.path.join(home_dir(), ".local", "state")
    return os.path.join(base, "verifyctl")


def open_state_dir(root: str | os.PathLike[str], *parts: str) -> int:
    """A descriptor of ``root/parts...``, each created (0700) when missing. The caller closes
    it. A symlink, another user's directory or one that others can write is refused."""
    for part in parts:
        if part in ("", ".", "..") or "/" in part:
            raise ValueError(f"not a plain name: {part!r}")
    path = os.fspath(root).rstrip("/")
    try:
        _make_parents(os.path.dirname(path))
        fd = _open_private(path, None, path)
        for part in parts:
            path = os.path.join(path, part)
            try:
                below = _open_private(part, fd, path)
            finally:
                os.close(fd)
            fd = below
    except OSError as error:
        raise _unusable(path, error.strerror or "error") from None
    return fd


def _unusable(path: str, why: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERNAL, f"cannot use the state directory {path}: {why}")


def _make_parents(path: str) -> None:
    """Like ``makedirs`` with every directory it makes private, whatever the umask."""
    if os.path.isdir(path):
        return
    _make_parents(os.path.dirname(path))
    try:
        os.mkdir(path, DIR_MODE)
    except FileExistsError:
        return
    _chmod_made(path, None, path)


def _chmod_made(name: str, parent: int | None, path: str) -> None:
    """``chmod`` follows a symlink, so only what is still our own directory gets it."""
    info = os.lstat(name, dir_fd=parent)
    if not stat.S_ISDIR(info.st_mode):
        raise _unusable(path, "it is not a directory")
    if info.st_uid != os.geteuid():
        raise _unusable(path, "it is owned by another user")
    os.chmod(name, DIR_MODE, dir_fd=parent)  # a umask may have taken the owner's bits


def _open_private(name: str, parent: int | None, path: str) -> int:
    try:
        os.mkdir(name, DIR_MODE, dir_fd=parent)
    except FileExistsError:
        pass
    else:
        _chmod_made(name, parent, path)
    return _open_checked(name, parent, path, tighten=True)


def _open_checked(name: str, parent: int | None, path: str, *, tighten: bool) -> int:
    fd = os.open(name, _FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise _unusable(path, "it is owned by another user")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise _unusable(path, "it is group- or world-writable")
        if tighten and stat.S_IMODE(info.st_mode) != DIR_MODE:
            os.fchmod(fd, DIR_MODE)
    except BaseException:
        os.close(fd)
        raise
    return fd


def make_new_dir(parent: int, name: str, path: str) -> int:
    """Create ``name`` (0700) in ``parent`` and open it. ``FileExistsError`` if anything is
    already there; ``path`` is for messages."""
    os.mkdir(name, DIR_MODE, dir_fd=parent)
    try:
        _chmod_made(name, parent, path)
        return _open_checked(name, parent, path, tighten=True)
    except OSError as error:
        raise _unusable(path, error.strerror or "error") from None


def open_existing_dir(path: str, name: str, parent: int | None, *, tighten: bool) -> int | None:
    """Like ``open_state_dir`` for one level, creating nothing: ``None`` if there is nothing
    of that name. ``name`` is relative to ``parent``; without one it is the whole path."""
    try:
        return _open_checked(name, parent, path, tighten=tighten)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _unusable(path, error.strerror or "error") from None
