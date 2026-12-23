"""The declaration that applies to a working tree (interface.md, Declaration).

This is the opt-in: the committed file is read only for a repository that user config enables.
Deciding and loading run nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from verifyctl.changes import BASE_FILE_LIMIT, base_file
from verifyctl.config import Config
from verifyctl.declschema import (
    FILE_NAME,
    Declaration,
    DeclarationError,
    Package,
    Step,
    parse_declaration,
)
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.hardgit import RepoGit
from verifyctl.yamlio import YamlError, parse_mapping, read_regular


class Source(StrEnum):
    USER_CONFIG = "user_config"
    COMMITTED = "committed"
    NONE = "none"


class NotDeclared(StrEnum):
    NO_DECLARATION = "no_declaration"
    NOT_ENABLED = "not_enabled"


@dataclass(frozen=True)
class Decision:
    """``reason`` is given exactly when ``source`` is ``none``."""

    source: Source
    reason: NotDeclared | None = None


@dataclass(frozen=True)
class Loaded:
    source: Source
    reason: NotDeclared | None = None
    declaration: Declaration | None = None
    parsed: dict[str, Any] | None = None  # the committed file as parsed, for differs_from_base
    read_from: Literal["working_tree", "base"] | None = None  # which file of a committed one ran


def _invalid(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INVALID_DECLARATION, message)


def committed_exists(root: str) -> bool:
    """Whether ``lstat`` finds anything of the committed file's name at the tree root."""
    file = os.path.join(root, FILE_NAME)
    try:
        os.lstat(file)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise VerifyctlError(ErrorCode.INTERNAL, f"{file}: {error.strerror}") from None
    return True


def decide(root: str, config: Config, repo_id: str | None) -> Decision:
    """Whether anything is declared. Reads no file of the tree."""
    entry = config.repo(repo_id)
    if entry.declaration is not None:
        return Decision(Source.USER_CONFIG)
    if entry.enabled and entry.declaration_policy == "base_only":
        # The base commit decides whether a file exists; ``load`` asks git.
        return Decision(Source.COMMITTED)
    if not committed_exists(root):
        return Decision(Source.NONE, NotDeclared.NO_DECLARATION)
    if not entry.enabled:
        return Decision(Source.NONE, NotDeclared.NOT_ENABLED)
    return Decision(Source.COMMITTED)


def resolve_dir(root: str, directory: str) -> str | None:
    """The directory a step's ``dir`` names, following symlinks; ``None`` if it is not one inside
    the tree and outside ``.git``."""
    # ``run`` calls this again when each step starts: an earlier step can replace the directory.
    top = os.path.realpath(root)
    joined = os.path.join(top, directory)
    try:
        # The kernel resolves first: past a symlink loop, realpath (Python 3.12) collapses the
        # rest of the path as text, and it recurses without limit along a long chain.
        os.stat(joined)
    except (OSError, ValueError):
        return None
    found = os.path.realpath(joined)
    if os.path.commonpath((top, found)) != top or not os.path.isdir(found):
        return None
    inside = os.path.relpath(found, top).split(os.sep)
    return None if ".git" in (part.lower() for part in inside) else found


def _check_dirs(declared: Declaration, root: str, where: str) -> None:
    lists = [("", declared)]
    lists += [(f"packages.{name}.", package) for name, package in declared.packages.items()]
    for prefix, owner in lists:
        for tier, steps in (("lite", owner.lite), ("full", owner.full)):
            for index, step in enumerate(steps or ()):
                if resolve_dir(root, step.dir) is None:
                    raise _invalid(
                        f"{where}{prefix}{tier}.{index}.dir: not a directory inside the tree"
                    )


def _check_wrapped(declared: Declaration, config: Config, repo_id: str | None, where: str) -> None:
    """With a step wrapper, a ``run[0]`` that starts with ``-`` could be read as the wrapper's
    own option (interface.md, Step wrapper)."""
    if not config.repo(repo_id).step_wrapper:
        return
    lists = [("", declared)]
    lists += [(f"packages.{name}.", package) for name, package in declared.packages.items()]
    for prefix, owner in lists:
        for tier, steps in (("lite", owner.lite), ("full", owner.full)):
            for index, step in enumerate(steps or ()):
                if step.run[0].startswith("-"):
                    raise _invalid(
                        f"{where}{prefix}{tier}.{index}.run: the command must not start with "
                        "'-' when a step_wrapper is set"
                    )


def read_committed(root: str) -> tuple[Declaration, dict[str, Any]]:
    """Parse and check the committed file, enabled or not. ``run`` goes through ``load``."""
    file = os.path.join(root, FILE_NAME)
    try:
        if not stat.S_ISREG(os.lstat(file).st_mode):
            raise _invalid(f"{file}: not a regular file (a symlink is not followed)")
        parsed = parse_mapping(read_regular(file, follow=False, limit=BASE_FILE_LIMIT))
        declared = parse_declaration(parsed)
    except OSError as error:
        raise _invalid(f"{file}: cannot read: {error.strerror}") from None
    except (YamlError, DeclarationError) as error:
        raise _invalid(f"{file}: {error}") from None
    _check_dirs(declared, root, f"{file}: ")
    return declared, parsed


def base_only(config: Config, repo_id: str | None) -> bool:
    """Whether a committed declaration of this repository is read at the ``--base`` commit."""
    return config.repo(repo_id).declaration_policy == "base_only"


def needs_base(config: Config, repo_id: str | None) -> bool:
    """Whether ``load`` needs the commit ``--base`` resolves to: an enabled repository under
    ``base_only`` with no declaration of its own in user config."""
    entry = config.repo(repo_id)
    return entry.declaration is None and entry.enabled and entry.declaration_policy == "base_only"


def _read_base(
    repo: RepoGit, commit: str | None, root: str
) -> tuple[Declaration, dict[str, Any]] | None:
    """The committed file at ``commit``, parsed and checked; ``None`` when there is no commit or
    the file is absent or unreadable there (a symlink or other non-blob, over 256 KiB)."""
    data = None if commit is None else base_file(repo, commit, FILE_NAME)
    if data is None:
        return None
    where = f"{FILE_NAME} at the base commit: "
    try:
        parsed = parse_mapping(data)
        declared = parse_declaration(parsed)
    except (YamlError, DeclarationError) as error:
        raise _invalid(f"{where}{error}") from None
    _check_dirs(declared, root, where)
    return declared, parsed


def load_at_head(root: str, config: Config, repo_id: str | None, repo: RepoGit) -> Loaded:
    """``load`` as ``run`` does with the default base: under ``base_only`` the file at ``HEAD``
    (``validate``, ``show-declaration`` and ``last``)."""
    if not needs_base(config, repo_id):
        return load(root, config, repo_id)
    return load(root, config, repo_id, repo, repo.head())


def load(
    root: str,
    config: Config,
    repo_id: str | None,
    repo: RepoGit | None = None,
    base_commit: str | None = None,
) -> Loaded:
    """The effective declaration of the tree at ``root``.

    Under ``base_only`` the committed file is read from ``base_commit`` (the commit ``--base``
    resolves to) of ``repo``; ``repo`` is then required.
    """
    decision = decide(root, config, repo_id)
    if decision.source is Source.COMMITTED:
        if base_only(config, repo_id):
            if repo is None:
                raise VerifyctlError(
                    ErrorCode.INTERNAL, "declaration_policy base_only needs the repository"
                )
            found = _read_base(repo, base_commit, root)
            if found is None:
                return Loaded(Source.NONE, NotDeclared.NO_DECLARATION)
            _check_wrapped(found[0], config, repo_id, f"{FILE_NAME} at the base commit: ")
            return Loaded(decision.source, None, found[0], found[1], "base")
        declared, parsed = read_committed(root)
        _check_wrapped(declared, config, repo_id, f"{os.path.join(root, FILE_NAME)}: ")
        return Loaded(decision.source, None, declared, parsed, "working_tree")
    if decision.source is Source.NONE:
        return Loaded(decision.source, decision.reason)
    assert repo_id is not None  # only an entry of an id holds a declaration
    mapping = config.repo(repo_id).declaration
    assert mapping is not None
    declared = parse_declaration(mapping)  # config loading has checked the shape
    where = f"{config.declaration_file(repo_id)}: repos.{repo_id}.declaration."
    _check_dirs(declared, root, where)
    _check_wrapped(declared, config, repo_id, where)
    return Loaded(decision.source, None, declared)


DIGEST_PREFIX = "sha256:"
_DIGEST_VERSION = 1


def _steps_form(
    config: Config,
    repo_id: str | None,
    tier: Literal["lite", "full"],
    steps: tuple[Step, ...] | None,
) -> Any:
    if steps is None:
        return None
    timeout = config.step_timeout_s(repo_id, tier)
    return [
        {
            "name": step.name,
            "run": list(step.run),
            "dir": step.dir,
            "timeout_s": float(timeout if step.timeout_s is None else step.timeout_s),
        }
        for step in steps
    ]


def _package_form(config: Config, repo_id: str | None, package: Package) -> dict[str, Any]:
    form: dict[str, Any] = {
        "paths": sorted(package.paths),
        "depends_on": sorted(package.depends_on),
        "lite": _steps_form(config, repo_id, "lite", package.lite),
        "full": _steps_form(config, repo_id, "full", package.full),
    }
    if package.globs:  # only when present: a declaration without globs keeps its digest
        form["globs"] = sorted(package.globs)  # str order is the order of the UTF-8 bytes
    return form


def digest(loaded: Loaded, config: Config, repo_id: str | None) -> str | None:
    """interface.md, Declaration digest: the SHA-256 of the canonical form of the effective
    declaration of ``loaded``, as ``sha256:<hex>``; ``None`` when nothing is declared.

    The form holds what a run executes: the source, each tier's steps in order (name, argv, dir
    and the timeout in force), each package's sorted paths and dependencies and the sorted
    effective ``drop_env`` (``config.drop_env_for``). It holds no comment, key order or spacing of
    the file, and no package order.
    """
    declared = loaded.declaration
    if declared is None:
        return None
    form: dict[str, Any] = {
        "version": _DIGEST_VERSION,
        "source": loaded.source.value,
        "drop_env": sorted(set(config.drop_env_for(repo_id))),
        "lite": _steps_form(config, repo_id, "lite", declared.lite),
        "full": _steps_form(config, repo_id, "full", declared.full),
        "packages": {
            name: _package_form(config, repo_id, package)
            for name, package in declared.packages.items()
        },
    }
    wrapper = config.repo(repo_id).step_wrapper
    if wrapper:  # only when set: a setup without one keeps its digests
        form["step_wrapper"] = list(wrapper)
    if declared.parallel_packages:  # only when true (#76): other declarations keep their digests
        form["parallel_packages"] = True
    text = json.dumps(form, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return DIGEST_PREFIX + hashlib.sha256(text.encode("ascii")).hexdigest()


def _same(one: object, other: object) -> bool:
    """Equality that does not take ``true`` or ``1.0`` for ``1``."""
    if type(one) is not type(other):
        return False
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(_same(v, other[k]) for k, v in one.items())
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(_same, one, other))
    return one == other


def _working_tree_parsed(root: str) -> dict[str, Any] | None:
    """The working-tree file as parsed; ``None`` on any failure to read or parse it."""
    file = os.path.join(root, FILE_NAME)
    try:
        if not stat.S_ISREG(os.lstat(file).st_mode):
            return None
        return parse_mapping(read_regular(file, follow=False, limit=BASE_FILE_LIMIT))
    except (OSError, YamlError):
        return None


def differs_from_base(
    repo: RepoGit, merge_base: str | None, loaded: Loaded, root: str | None = None
) -> bool | None:
    """``None`` for a user-config declaration, with no base commit and with nothing declared.

    For a ``base_only`` load (``read_from`` is ``base``) ``loaded.parsed`` is the base file,
    ``merge_base`` is the ``--base`` commit and the working-tree file at ``root`` is what is
    compared with it; a failure to read that file is ``True``.
    """
    if loaded.parsed is None or merge_base is None:
        return None
    if loaded.read_from == "base":
        assert root is not None
        working = _working_tree_parsed(root)
        return working is None or not _same(working, loaded.parsed)
    data = base_file(repo, merge_base, FILE_NAME)
    if data is None:
        return True
    try:
        base = parse_mapping(data)
    except YamlError:
        return True
    return not _same(loaded.parsed, base)
