"""The glob dialect of package ``globs`` (interface.md, Globs; design D52).

Text only: a pattern is compared with the paths git prints, as bytes. Nothing is opened, so no
symlink is followed and the file system is never asked. There is no regular expression: a
pattern is at most 16 components, so the cost is bounded by components, not by input.

TODO(#75): ``validate --probe`` will warn ``glob_unmatched`` for a pattern that matches none of
the tracked files (interface.md, Globs); the matching there is ``matches`` over ``git ls-files``.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from functools import lru_cache

MAX_BYTES = 256
MAX_COMPONENTS = 16
MAX_STARS = 4  # in one component
MAX_DOUBLE_STARS = 4  # whole `**` components in one pattern
MAX_PER_PACKAGE = 32
MAX_PER_DECLARATION = 256

_RESERVED = "?[]{}\\!"  # refused so that the dialect can grow

# A component is ``None`` for `**`, else the literal pieces between its `*`.
_Component = tuple[bytes, ...] | None
_Compiled = tuple[_Component, ...]


def check(pattern: str) -> str:
    """The pattern as stored (one trailing "/" dropped); ``ValueError`` without the value."""
    if len(pattern.encode("utf-8", errors="surrogatepass")) > MAX_BYTES:
        raise ValueError(f"must be at most {MAX_BYTES} bytes")
    pattern = pattern.removesuffix("/")
    if not pattern:
        raise ValueError("must not be empty")
    if pattern.startswith("/"):
        raise ValueError("must be relative")
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in pattern):
        raise ValueError("must not hold a control character or a surrogate")
    if any(c in _RESERVED for c in pattern):
        raise ValueError("must not hold any of ? [ ] { } \\ ! (reserved)")
    parts = pattern.split("/")
    if len(parts) > MAX_COMPONENTS:
        raise ValueError(f"must have at most {MAX_COMPONENTS} components")
    if {"", ".", "..", ".git"} & set(parts):
        raise ValueError("must not have an empty, ., .. or .git component")
    if any("**" in part and part != "**" for part in parts):
        raise ValueError("** must be a whole component")
    if any(part.count("*") > MAX_STARS for part in parts):
        raise ValueError(f"must have at most {MAX_STARS} * in one component")
    if parts.count("**") > MAX_DOUBLE_STARS:
        raise ValueError(f"must have at most {MAX_DOUBLE_STARS} ** components")
    if all(set(part) == {"*"} for part in parts):
        raise ValueError("must hold a component that is not * or ** (it would match every file)")
    return pattern


@lru_cache(maxsize=1024)
def _compile(pattern: str) -> _Compiled:
    return tuple(
        None if part == "**" else tuple(part.encode("utf-8", errors="surrogateescape").split(b"*"))
        for part in pattern.split("/")
    )


def _component(pieces: tuple[bytes, ...], name: bytes) -> bool:
    if len(pieces) == 1:
        return name == pieces[0]
    first, last = pieces[0], pieces[-1]
    if len(name) < len(first) + len(last) or not name.startswith(first):
        return False
    if not name.endswith(last):
        return False
    position, end = len(first), len(name) - len(last)
    for middle in pieces[1:-1]:
        found = name.find(middle, position, end)
        if found < 0:
            return False
        position = found + len(middle)
    return True


def _step(here: set[int], component: _Component, names: Sequence[bytes]) -> set[int]:
    """The positions in ``names`` after one more pattern component, from the positions ``here``."""
    if component is None:  # zero or more whole components
        return set(range(min(here), len(names) + 1))
    return {i + 1 for i in here if i < len(names) and _component(component, names[i])}


def _reached(compiled: Sequence[_Component], names: Sequence[bytes]) -> set[int]:
    """The numbers of leading components of ``names`` that the whole of ``compiled`` matches."""
    here = {0}
    for component in compiled:
        if not here:
            break
        here = _step(here, component, names)
    return here


def matches(pattern: str, path: bytes) -> bool:
    """The pattern matches ``path`` or some ancestor of it (a leading run of its components).

    ``pattern`` is a checked one. A trailing "/" of ``path`` (a nested repository) is ignored.
    """
    return bool(_reached(_compile(pattern), path.removesuffix(b"/").split(b"/")))


def below(pattern: str, entry: bytes) -> bool:
    """Whether the pattern could match a path strictly below ``entry``, a single changed entry
    (a submodule, symlink or nested repository): the entry's components are all consumed by the
    first ``j`` components, ``j`` is less than the pattern's count, and a component other than
    ``**`` remains."""
    compiled = _compile(pattern)
    names = entry.removesuffix(b"/").split(b"/")
    real_after = [False] * (len(compiled) + 1)  # a component other than ** at or after j
    for j in range(len(compiled) - 1, -1, -1):
        real_after[j] = real_after[j + 1] or compiled[j] is not None
    here = {0}
    for j, component in enumerate(compiled):
        if len(names) in here and real_after[j]:
            return True
        here = _step(here, component, names)
        if not here:
            break
    return False
