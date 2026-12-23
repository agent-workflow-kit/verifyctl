"""Which packages and steps a run takes (interface.md, Selection, Outcomes).

Pure: a declaration, a tier, the changed paths of ``changes.detect`` and ``--scope``. The error
is towards running more: whatever is not clearly inside a package selects everything, and so does
the declaration file. What the ``auto`` selection would have run and this one does not is always
reported.
"""

from __future__ import annotations

import heapq
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from graphlib import TopologicalSorter
from typing import Any

from verifyctl import globs
from verifyctl.declschema import FILE_NAME, Declaration, Step
from verifyctl.errors import ErrorCode, VerifyctlError

AUTO = "auto"
ALL = "all"
_MAX_NAME_SHOWN = 64


class Unverified(StrEnum):
    """Why the run is ``not_declared`` unless a step fails or is interrupted."""

    NO_CHANGES = "no_changes"
    TIER_MISSING = "tier_missing"
    NO_STEPS = "no_steps"


@dataclass(frozen=True)
class PlannedStep:
    package: str | None  # None: repo-wide
    step: Step


@dataclass(frozen=True)
class PackageSelection:
    """One package in the dry run's ``selection`` (interface.md, Run result)."""

    package: str
    selected: bool
    reason: str | None  # matched, dependent, unmatched_file, named, all
    matched_count: int  # changed files it owns by its paths and globs
    globs: tuple[tuple[str, int], ...]  # sorted by bytes, with the files each one matched


@dataclass(frozen=True)
class Selection:
    requested: tuple[str, ...]
    packages: tuple[str, ...]  # in run order
    repo_wide: bool
    steps: tuple[PlannedStep, ...]  # in run order
    missing: tuple[str, ...]  # selected packages without the tier
    unverified: Unverified | None
    # "all" or "partial". ``run`` reports "partial" for a run that did not reach every step.
    coverage: str
    uncovered: tuple[str, ...]  # packages ``auto`` selects and this selection does not
    uncovered_repo_wide: bool
    # Every declared package, in the serial order of the whole declaration.
    details: tuple[PackageSelection, ...] = ()
    # The units of ``packages`` for a run that runs packages in parallel (#76).
    schedule: tuple[Unit, ...] = ()

    def scope_json(self) -> dict[str, Any]:
        """``scope`` of schemas/defs.json."""
        return {
            "requested": list(self.requested),
            "coverage": self.coverage,
            "uncovered": list(self.uncovered),
            "uncovered_repo_wide": self.uncovered_repo_wide,
        }


def _usage(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.USAGE, message)


def _requested(declared: Declaration, scope: Sequence[str]) -> tuple[str, ...]:
    requested = tuple(dict.fromkeys(scope)) or (AUTO,)
    if requested in ((AUTO,), (ALL,)):
        return requested
    if {AUTO, ALL} & set(requested):
        raise _usage("--scope auto and all cannot be combined with another --scope")
    for name in requested:
        if name not in declared.packages:
            raise _usage(f"--scope: not a declared package: {name[:_MAX_NAME_SHOWN]!r}")
    return requested


def _reach(edges: dict[str, Collection[str]], start: Collection[str]) -> set[str]:
    """Everything at least one edge away from ``start``; cycles are walked once."""
    found: set[str] = set()
    todo = list(start)
    while todo:
        for name in edges[todo.pop()]:
            if name not in found:
                found.add(name)
                todo.append(name)
    return found


def _dependents(declared: Declaration) -> dict[str, Collection[str]]:
    found: dict[str, Collection[str]] = {name: [] for name in declared.packages}
    for name, package in declared.packages.items():
        for needed in package.depends_on:
            found[needed] = [*found[needed], name]
    return found


@dataclass
class _Analysis:
    """What the changed files say about the packages, found in one pass over them."""

    matched: set[str]  # packages that own a changed file or lie below a changed entry
    everything: bool  # a file no package owns, or the declaration file: ``auto`` selects all
    counts: dict[str, int]  # changed files each package owns
    glob_counts: dict[str, list[int]]  # per package, per glob in declared order


def _glob_index(
    declared: Declaration,
) -> tuple[dict[bytes, list[tuple[str, int]]], list[tuple[str, int]]]:
    """The globs by the literal first component they need, and the globs that need none.

    A glob whose first component is a plain name can match a path (or one of its ancestors) only
    if the path starts with that name, so the other globs are not tried for the path.
    """
    by_first: dict[bytes, list[tuple[str, int]]] = {}
    anywhere: list[tuple[str, int]] = []
    for name, package in declared.packages.items():
        for number, pattern in enumerate(package.globs):
            first = pattern.split("/", 1)[0]
            if first == "**" or "*" in first:
                anywhere.append((name, number))
            else:
                key = first.encode("utf-8", errors="surrogateescape")
                by_first.setdefault(key, []).append((name, number))
    return by_first, anywhere


def _path_index(
    declared: Declaration,
) -> tuple[dict[bytes, list[str]], dict[bytes, list[str]]]:
    """The packages by each of their ``paths``, and by each proper ancestor of one (as bytes)."""
    at: dict[bytes, list[str]] = {}
    above: dict[bytes, list[str]] = {}
    for name, package in declared.packages.items():
        for wanted in package.paths:
            raw = wanted.encode("utf-8")
            at.setdefault(raw, []).append(name)
            parts = raw.split(b"/")
            for end in range(1, len(parts)):
                above.setdefault(b"/".join(parts[:end]), []).append(name)
    return at, above


def _analyse(
    declared: Declaration, changed: Collection[bytes], entries: Collection[bytes], detail: bool
) -> _Analysis:
    """With ``detail`` false only ``everything`` and what it needs are found, and the pass stops
    as soon as ``everything`` is: the packages are all selected whatever the other paths are."""
    found = _Analysis(
        set(),
        False,
        {name: 0 for name in declared.packages},
        {name: [0] * len(p.globs) for name, p in declared.packages.items()},
    )
    declaration_file = FILE_NAME.encode("utf-8")
    by_first, anywhere = _glob_index(declared)
    at, above = _path_index(declared)
    for path in changed:
        owners: set[str] = set()
        # At or below a package path, by whole components (a nested repository is listed
        # with a trailing "/"): the path or one of its ancestors.
        parts = path.removesuffix(b"/").split(b"/")
        for end in range(1, len(parts) + 1):
            owners.update(at.get(b"/".join(parts[:end]), ()))
        for name, number in by_first.get(path.split(b"/", 1)[0], []) + anywhere:
            if globs.matches(declared.packages[name].globs[number], path):
                found.glob_counts[name][number] += 1
                owners.add(name)
        for name in owners:
            found.counts[name] += 1
        # In any case: a case-insensitive file system can list another spelling than the one read.
        if not owners or path.lower() == declaration_file:
            found.everything = True
        found.matched |= owners
        # These are not owners: they do not stop an entry without one from selecting everything.
        # Globs are tried below an entry only.
        directory = path in entries
        found.matched.update(above.get(path.removesuffix(b"/"), ()))
        if directory:
            found.matched.update(
                name
                for name, p in declared.packages.items()
                if any(globs.below(pattern, path) for pattern in p.globs)
            )
        if found.everything and not detail:
            break
    return found


def _affected(declared: Declaration, found: _Analysis) -> set[str]:
    """The packages ``--scope auto`` selects."""
    if found.everything:
        return set(declared.packages)
    return found.matched | _reach(_dependents(declared), found.matched)


def _details(
    declared: Declaration, found: _Analysis, requested: tuple[str, ...], chosen: set[str]
) -> tuple[PackageSelection, ...]:
    reasons: dict[str, str] = {}
    for name in chosen:
        if requested == (ALL,):
            reasons[name] = "all"
        elif requested != (AUTO,):
            reasons[name] = "named"
        elif name in found.matched:
            reasons[name] = "matched"
        else:
            reasons[name] = "unmatched_file" if found.everything else "dependent"
    shown = []
    for name in _run_order(declared, set(declared.packages)):
        # Sorted by bytes: the order of str is that of the UTF-8 bytes (no surrogate is allowed).
        counted = sorted(zip(declared.packages[name].globs, found.glob_counts[name], strict=True))
        shown.append(
            PackageSelection(
                name, name in chosen, reasons.get(name), found.counts[name], tuple(counted)
            )
        )
    return tuple(shown)


def _blocks(
    declared: Declaration, selected: set[str]
) -> tuple[dict[str, set[str]], dict[str, tuple[str, ...]]]:
    """What each selected package depends on (directly or not, also through unselected ones,
    limited to the selected) and the block of each: the packages of one cycle."""
    needs: dict[str, Collection[str]] = {n: p.depends_on for n, p in declared.packages.items()}
    reach = {name: _reach(needs, [name]) & selected for name in selected}
    block: dict[str, tuple[str, ...]] = {}
    for name in sorted(selected):
        if name not in block:
            cycle = tuple(sorted({name} | {other for other in reach[name] if name in reach[other]}))
            block.update(dict.fromkeys(cycle, cycle))
    return reach, block


def _run_order(declared: Declaration, selected: set[str]) -> tuple[str, ...]:
    """Every package after those it depends on, also through unselected ones.

    The packages of one cycle are one block. Blocks that are free to run go by name.
    """
    reach, block = _blocks(declared, selected)
    sorter = TopologicalSorter(
        {
            cycle: {block[needed] for name in cycle for needed in reach[name]} - {cycle}
            for cycle in set(block.values())
        }
    )
    sorter.prepare()
    ready: list[tuple[str, ...]] = []
    order: list[str] = []
    while sorter.is_active():
        for cycle in sorter.get_ready():
            heapq.heappush(ready, cycle)
        cycle = heapq.heappop(ready)
        order.extend(cycle)
        sorter.done(cycle)
    return tuple(order)


@dataclass(frozen=True)
class Unit:
    """What runs together when packages run in parallel (#76): the packages of one dependency
    cycle (one package if there is none), in their serial order."""

    packages: tuple[str, ...]
    # The units, by their index in ``units``, that must have ended before this one starts.
    after: tuple[int, ...]


def units(declared: Declaration, order: Sequence[str]) -> tuple[Unit, ...]:
    """The units of the selected packages ``order`` (``Selection.packages``), in the serial
    order, each with the units it waits for: every selected package it depends on, directly or
    not. The units are in an order in which all of those come first."""
    selected = set(order)
    reach, block = _blocks(declared, selected)
    index: dict[tuple[str, ...], int] = {}
    for name in order:
        index.setdefault(block[name], len(index))
    found = []
    for cycle, number in index.items():
        wanted = {index[block[needed]] for name in cycle for needed in reach[name]}
        found.append(Unit(cycle, tuple(sorted(wanted - {number}))))
    return tuple(found)


def select(
    declared: Declaration,
    tier: str,
    changed: Collection[bytes],
    scope: Sequence[str],
    entries: Collection[bytes],
    *,
    detail: bool = True,
) -> Selection:
    """``changed`` is ``Changes.paths`` and ``entries`` its ``Changes.entries``; ``scope`` the
    ``--scope`` values, empty for ``auto``. ``detail`` false (a real run) stops the pass over
    ``changed`` at the first path that selects everything and leaves ``details`` empty; the
    dry run asks for it (linear in the changed paths)."""
    requested = _requested(declared, scope)
    analysis = _analyse(declared, changed, entries, detail)
    auto_packages = _affected(declared, analysis) if changed else set[str]()
    if requested == (AUTO,):
        chosen, repo_wide = auto_packages, bool(changed)
    elif requested == (ALL,):
        chosen, repo_wide = set(declared.packages), True
    else:
        chosen, repo_wide = set(requested), False

    packages = _run_order(declared, chosen)
    top = declared.lite if tier == "lite" else declared.full
    tiers = {n: p.lite if tier == "lite" else p.full for n, p in declared.packages.items()}
    lists = [(None, top)] if repo_wide else []
    lists += [(name, tiers[name]) for name in packages]
    steps = tuple(PlannedStep(name, step) for name, found in lists for step in found or ())
    missing = tuple(name for name in packages if tiers[name] is None)

    unverified = None
    if requested == (AUTO,) and not changed:
        unverified = Unverified.NO_CHANGES
    elif missing or all(found is None for _, found in lists):
        unverified = Unverified.TIER_MISSING
    elif not steps:
        unverified = Unverified.NO_STEPS

    # An absent repo-wide list has nothing to leave out; an empty one is declared.
    uncovered_repo_wide = bool(changed) and top is not None and not repo_wide
    everything = (
        unverified not in (Unverified.NO_CHANGES, Unverified.TIER_MISSING)
        and (top is None or repo_wide)
        and all(name in chosen and tiers[name] is not None for name in declared.packages)
    )
    return Selection(
        requested=requested,
        packages=packages,
        repo_wide=repo_wide,
        steps=steps,
        missing=missing,
        unverified=unverified,
        coverage="all" if everything else "partial",
        uncovered=_run_order(declared, auto_packages - chosen),
        uncovered_repo_wide=uncovered_repo_wide,
        details=_details(declared, analysis, requested, chosen) if detail else (),
        schedule=units(declared, packages),
    )
