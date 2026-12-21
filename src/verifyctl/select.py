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
class Selection:
    requested: tuple[str, ...]
    packages: tuple[str, ...]  # in run order
    repo_wide: bool
    steps: tuple[PlannedStep, ...]  # in run order
    missing: tuple[str, ...]  # selected packages without the tier
    unverified: Unverified | None
    # TODO(#13): a run that did not reach every step is "partial" whatever this says.
    coverage: str  # "all" or "partial"
    uncovered: tuple[str, ...]  # packages ``auto`` selects and this selection does not
    uncovered_repo_wide: bool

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


def _matches(path: bytes, package_path: str) -> bool:
    """At or below, by whole components. A nested repository is listed with a trailing "/"."""
    wanted = package_path.encode("utf-8")
    return path == wanted or path.startswith(wanted + b"/")


def _below(package_path: str, entry: bytes) -> bool:
    """Strictly below the entry: a submodule, symlink or nested repository replaced as a whole."""
    return package_path.encode("utf-8").startswith(entry.removesuffix(b"/") + b"/")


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


def _affected(declared: Declaration, changed: Collection[bytes]) -> set[str]:
    """The packages ``--scope auto`` selects."""
    matched: set[str] = set()
    declaration_file = FILE_NAME.encode("utf-8")
    for path in changed:
        owners = {
            name
            for name, package in declared.packages.items()
            if any(_matches(path, wanted) for wanted in package.paths)
        }
        # In any case: a case-insensitive file system can list another spelling than the one read.
        if not owners or path.lower() == declaration_file:
            return set(declared.packages)
        matched |= owners
        # These are not owners: they do not stop an entry without one from selecting everything.
        matched |= {
            name
            for name, package in declared.packages.items()
            if any(_below(wanted, path) for wanted in package.paths)
        }
    dependents: dict[str, Collection[str]] = {name: [] for name in declared.packages}
    for name, package in declared.packages.items():
        for needed in package.depends_on:
            dependents[needed] = [*dependents[needed], name]
    return matched | _reach(dependents, matched)


def _run_order(declared: Declaration, selected: set[str]) -> tuple[str, ...]:
    """Every package after those it depends on, also through unselected ones.

    The packages of one cycle are one block. Blocks that are free to run go by name.
    """
    needs: dict[str, Collection[str]] = {n: p.depends_on for n, p in declared.packages.items()}
    reach = {name: _reach(needs, [name]) & selected for name in selected}
    block: dict[str, tuple[str, ...]] = {}
    for name in sorted(selected):
        if name not in block:
            cycle = tuple(sorted({name} | {other for other in reach[name] if name in reach[other]}))
            block.update(dict.fromkeys(cycle, cycle))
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


def select(
    declared: Declaration, tier: str, changed: Collection[bytes], scope: Sequence[str]
) -> Selection:
    """``changed`` is ``Changes.paths``; ``scope`` the ``--scope`` values, empty for ``auto``."""
    requested = _requested(declared, scope)
    auto_packages = _affected(declared, changed) if changed else set[str]()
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
    )
