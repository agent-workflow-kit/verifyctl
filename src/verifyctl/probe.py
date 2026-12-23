"""``validate --probe`` (interface.md, validate --probe; design D50, D55).

File-system lookups only: ``lstat``, ``stat``, ``readlink`` and ``access``. Nothing is opened,
read or executed, so no declared step, wrapper or hook runs, a FIFO cannot block the probe and no
file content can leak. A name with a slash that the declaration chose is walked from the tree root
and never followed past it: nothing outside the tree is touched on its behalf. Every name that
comes from the tree is untrusted text and goes through ``changes.shown_text`` before it stands in
a message.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum

from verifyctl import globs
from verifyctl.changes import shown_text
from verifyctl.config import Config
from verifyctl.declschema import Declaration, Step
from verifyctl.hardgit import RepoGit
from verifyctl.runner import search_path

MAX_FINDINGS = 100
MAX_MESSAGE = 200
_MAX_LINKS = 40  # as the kernel's limit
_TIERS = ("lite", "full")

Finding = tuple[str, str]  # (code, message)


@dataclass
class ProbeResult:
    findings: list[Finding] = field(default_factory=list)  # all of them, in order
    checked: int = 0


class _Kind(Enum):
    OK = "ok"
    NOT_FOUND = "not_found"
    NOT_EXECUTABLE = "not_executable"
    OUTSIDE = "outside"


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _shown(text: str, limit: int = 80) -> str:
    return _cut(shown_text(text), limit)


def _kind_of_file(path: str) -> _Kind:
    """Whether ``path`` (links followed) is a regular file the user may execute."""
    try:
        mode = os.stat(path).st_mode
        if not stat.S_ISREG(mode):  # a directory, FIFO, device or socket
            return _Kind.NOT_FOUND
        return _Kind.OK if os.access(path, os.X_OK) else _Kind.NOT_EXECUTABLE
    except (OSError, ValueError):  # missing, a loop, too long, NUL
        return _Kind.NOT_FOUND


def _walk(root: str, relative: str) -> tuple[_Kind, str]:
    """Resolve ``relative`` under ``root`` one component at a time.

    A link is read and followed only while its target stays under ``root``; the first step that
    would leave it ends the walk as ``OUTSIDE`` without a call on anything outside. A loop, more
    than 40 links or an unreadable component is ``NOT_FOUND``. Returns the real path on success
    (``OK``, only a place to look at, not yet a verdict on the file).
    """
    root_parts = root.split("/")
    pending = list(reversed(relative.split("/")))
    current: list[str] = []
    links = 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if not current:
                return _Kind.OUTSIDE, ""
            current.pop()
            continue
        candidate = os.path.join(root, *current, part)
        try:
            mode = os.lstat(candidate).st_mode
            if stat.S_ISLNK(mode):
                links += 1
                if links > _MAX_LINKS:
                    return _Kind.NOT_FOUND, ""
                target = os.readlink(candidate)
        except (OSError, ValueError):
            return _Kind.NOT_FOUND, ""
        if not stat.S_ISLNK(mode):
            current.append(part)
            continue
        if target.startswith("/"):
            parts = target.split("/")
            if parts[: len(root_parts)] != root_parts:
                return _Kind.OUTSIDE, ""
            current = []
            pending.extend(reversed(parts[len(root_parts) :]))
        else:
            pending.extend(reversed(target.split("/")))
    return _Kind.OK, os.path.join(root, *current)


def _by_path(name: str, entries: Iterable[str]) -> _Kind:
    """What a run does for a name without a slash: the first entry with a regular file that may
    be executed. A file with no execute permission is a finding only if none is found."""
    plain = False
    for entry in entries:
        kind = _kind_of_file(os.path.join(entry, name))
        if kind is _Kind.OK:
            return kind
        plain = plain or kind is _Kind.NOT_EXECUTABLE
    return _Kind.NOT_EXECUTABLE if plain else _Kind.NOT_FOUND


def _in_tree(root: str, directory: str, name: str) -> _Kind:
    kind, real = _walk(root, f"{directory}/{name}")
    return _kind_of_file(real) if kind is _Kind.OK else kind


def _steps(declared: Declaration) -> Iterator[tuple[str, Step]]:
    """Every step with where it is declared, repository-wide first, then each package."""
    owners: list[tuple[str, object]] = [("", declared)]
    owners += [(f"packages.{_shown(n, 40)}.", p) for n, p in declared.packages.items()]
    for prefix, owner in owners:
        for tier in _TIERS:
            for step in getattr(owner, tier) or ():
                yield f"{prefix}{tier} step {_shown(step.name, 40)}", step


class _Prober:
    def __init__(self, config: Config, repo_id: str | None, root: str) -> None:
        self.root = root
        self.entries = search_path(os.environ, config.drop_env_for(repo_id))
        self.result = ProbeResult()

    def add(self, code: str, origin: str, where: str, text: str) -> None:
        self.result.findings.append((code, _cut(f"{origin}: {where}: {text}", MAX_MESSAGE)))

    def step(self, origin: str, where: str, step: Step) -> None:
        self.result.checked += 1
        name = step.run[0] if step.run else ""
        if "/" not in name:
            kind = _by_path(name, self.entries) if name else _Kind.NOT_FOUND
            missing = f"{_shown(name)} is not found on PATH"
        elif name.startswith("/"):
            kind = _kind_of_file(name)
            missing = f"{_shown(name)} does not exist or is not a file"
        else:
            kind = _in_tree(self.root, step.dir, name)
            missing = f"{_shown(name)} does not exist or is not a file"
        shown = _shown(name)
        if kind is _Kind.NOT_FOUND:
            self.add("executable_not_found", origin, where, missing)
        elif kind is _Kind.NOT_EXECUTABLE:
            self.add(
                "executable_not_executable", origin, where, f"{shown} has no execute permission"
            )
        elif kind is _Kind.OUTSIDE:
            self.add(
                "executable_outside_tree", origin, where, f"{shown} leads outside the working tree"
            )

    def config_command(self, prefix: str, where: str, argv: list[str]) -> None:
        """The wrapper or a hook: an absolute name from the user's config, found as ``exec``
        would, with a link followed."""
        self.result.checked += 1
        kind = _kind_of_file(argv[0])
        text = f"{_shown(argv[0])} does not exist or is not a file"
        if kind is _Kind.NOT_FOUND:
            self.add(f"{prefix}_not_found", "user config", where, text)
        elif kind is _Kind.NOT_EXECUTABLE:
            text = f"{_shown(argv[0])} has no execute permission"
            self.add(f"{prefix}_not_executable", "user config", where, text)


def _tracked(repo: RepoGit) -> list[bytes]:
    paths = []
    for record in repo.ls_files().split(b"\0"):
        _, tab, path = record.partition(b"\t")
        if tab and path:
            paths.append(path)
    return paths


def _glob_findings(
    prober: _Prober, origin: str, declared: Declaration, repo: RepoGit
) -> None:
    patterns = {p: None for pkg in declared.packages.values() for p in pkg.globs}
    if not patterns:
        return
    tracked = _tracked(repo)
    if not tracked:  # nothing committed or added: nothing to match
        return
    first = {path.split(b"/", 1)[0] for path in tracked}
    answers: dict[str, bool] = {}
    for pattern in patterns:
        head = pattern.split("/", 1)[0]
        if "*" not in head and head.encode("utf-8", errors="surrogateescape") not in first:
            answers[pattern] = False  # no tracked path starts with that name
        else:
            answers[pattern] = any(globs.matches(pattern, path) for path in tracked)
        prober.result.checked += 1
    for name, package in declared.packages.items():
        for pattern in package.globs:
            if not answers[pattern]:
                where = f"packages.{_shown(name, 40)}.globs"
                text = f'no tracked file matches "{_shown(pattern, 120)}"'
                prober.add("glob_unmatched", origin, where, text)


def probe(
    config: Config,
    repo_id: str | None,
    root: str,
    declared: tuple[str, Declaration] | None,
    repo: RepoGit,
) -> ProbeResult:
    """``declared`` is the declaration in force and where it came from, if there is one."""
    prober = _Prober(config, repo_id, root)
    entry = config.repo(repo_id)
    if declared is not None and not entry.step_wrapper:
        origin, declaration = declared
        for where, step in _steps(declaration):
            prober.step(origin, where, step)
    if entry.step_wrapper:
        prober.config_command("wrapper", "step_wrapper", entry.step_wrapper)
    hooks = config.hooks_for(repo_id)
    for name, argv in (("pre_run", hooks.pre_run), ("post_run", hooks.post_run)):
        if argv:
            prober.config_command("hook", f"hooks.{name}", argv)
    if declared is not None:
        _glob_findings(prober, declared[0], declared[1], repo)
    return prober.result
