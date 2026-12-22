"""The JSON Schemas of the installed version, as callers can read them (``verifyctl schema``).

The wheel carries the repository's ``schemas/`` directory as ``verifyctl/schemas/`` (see
``pyproject.toml``); a source checkout has no such copy and reads ``schemas/`` at its root.
A schema is named by its path under that directory without the suffix, for example ``cli/run``.
"""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from verifyctl.errors import ErrorCode, VerifyctlError

SUFFIX = ".json"


def _root() -> Traversable:
    packaged = resources.files("verifyctl").joinpath("schemas")
    if packaged.is_dir():
        return packaged
    # Only a source checkout (its root holds pyproject.toml) may stand in for the packaged copy:
    # a stray ``schemas/`` beside an installed package is not ours.
    top = Path(__file__).resolve().parents[2]
    if (top / "pyproject.toml").is_file() and (top / "schemas").is_dir():
        return top / "schemas"
    raise VerifyctlError(ErrorCode.INTERNAL, "this installation lacks its schemas")


def _walk(directory: Traversable, prefix: str) -> list[str]:
    found: list[str] = []
    for entry in directory.iterdir():
        if isinstance(entry, Path) and entry.is_symlink():
            continue  # a link may lead out of the tree
        if entry.is_dir():
            found += _walk(entry, f"{prefix}{entry.name}/")
        elif entry.name.endswith(SUFFIX):
            found.append(f"{prefix}{entry.name[: -len(SUFFIX)]}")
    return found


def names() -> list[str]:
    """Every schema of this version, sorted."""
    return sorted(_walk(_root(), ""))


def read(name: str) -> str:
    """The text of one schema. ``name`` must be one of ``names()``: it is never used as a path."""
    if name not in names():
        raise VerifyctlError(ErrorCode.USAGE, f"no schema named {name!r}; see `schema --list`")
    node = _root()
    for part in f"{name}{SUFFIX}".split("/"):
        node = node.joinpath(part)
    return node.read_text(encoding="utf-8")
