"""``validate`` and ``show-declaration`` (interface.md, Commands).

Both only read: no declared command runs and nothing is written. Every string of a repository or
of user config goes through ``printable`` before it is put in text for a person, one line at a
time, so that it cannot start a line of its own.
"""

from __future__ import annotations

import graphlib
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from verifyctl import declaration, probe, tree
from verifyctl.config import Config, load_config
from verifyctl.declaration import NotDeclared, Source
from verifyctl.declschema import Declaration, Step
from verifyctl.gateway import SubprocessGateway
from verifyctl.hardgit import HardGit, filter_names
from verifyctl.logs import MIN_SECRET
from verifyctl.output import SCHEMA_VERSION, printable, well_formed
from verifyctl.yamlio import YamlError, read_regular

_TIERS = ("lite", "full")
# Caps on what one warning message repeats.
_MAX_LISTED = 5
_MAX_SHOWN = 100


@dataclass(frozen=True)
class Report:
    payload: dict[str, Any]
    human: str
    declared: bool = True  # show-declaration: there is an effective declaration
    warnings: tuple[str, ...] = ()  # for stderr


Warnings = list[tuple[str, str]]  # (code, message), schemas/cli/validate.json


def _git(config: Config) -> HardGit:
    return HardGit.find(SubprocessGateway(), os.environ, config.git_bin)


def _listed(items: Iterable[str]) -> str:
    found = list(items)
    shown = ", ".join(item[:_MAX_SHOWN] for item in found[:_MAX_LISTED])
    more = len(found) - _MAX_LISTED
    return f"{shown} and {more} more" if more > 0 else shown


# --- warnings about a declaration ---


def _exists(root: str, path: str) -> bool:
    """Whether ``path`` exists in the tree. A symlink that leads out of the tree is not
    followed, so that this is no oracle for the host; the last component is never followed."""
    parent, name = os.path.split(os.path.join(root, path))
    try:
        real = tree.real_path(parent)
    except OSError:  # a loop, or a chain too long to follow
        return False
    if os.path.commonpath((real, root)) != root:
        return False
    return os.path.lexists(os.path.join(real, name))


def _missing_paths(declared: Declaration, root: str) -> Iterable[str]:
    for name, package in declared.packages.items():
        missing = [p for p in package.paths if not _exists(root, p)]
        if missing:
            yield f"packages.{name}.paths do not exist: {_listed(missing)}"


def _missing_tiers(declared: Declaration) -> Iterable[str]:
    """What a run of everything would report as ``tier_missing``."""
    for tier in _TIERS:
        if declared.packages:
            lacking = [n for n, p in declared.packages.items() if getattr(p, tier) is None]
            if lacking:
                yield f"packages that do not declare the {tier} tier: {_listed(lacking)}"
        elif getattr(declared, tier) is None:
            yield f"the {tier} tier is not declared"


def _cycle(declared: Declaration) -> str | None:
    """One cycle is named; fixing it shows the next."""
    needs = {name: package.depends_on for name, package in declared.packages.items()}
    try:
        graphlib.TopologicalSorter(needs).prepare()
    except graphlib.CycleError as error:
        members = dict.fromkeys(error.args[1])  # in cycle order, each once
        return f"packages depend on each other: {', '.join(n[:_MAX_SHOWN] for n in members)}"
    return None


def _declaration_warnings(declared: Declaration, root: str, origin: str) -> Warnings:
    found = [("path_missing", text) for text in _missing_paths(declared, root)]
    found += [("tier_missing", text) for text in _missing_tiers(declared)]
    cycle = _cycle(declared)
    if cycle is not None:
        found.append(("dependency_cycle", cycle))
    return [(code, f"{origin}: {text}") for code, text in found]


# --- warnings about the repository and the config ---


def _clone_warnings(config: Config) -> Warnings:
    return [
        (
            "clone_missing",
            f"repos.{key[:_MAX_SHOWN]}.clone does not name a usable working tree root"
            " (missing, or no git directory can be derived from it)",
        )
        for key, entry in config.repos.items()
        if entry.clone is not None
        and tree.bound_common_dir(entry.clone)[0] is not tree.Binding.FOUND
    ]


def _require_clone_warnings(config: Config) -> Warnings:
    """``require_clone`` with no entry bound: every entry counts as absent."""
    if (
        config.require_clone
        and config.repos
        and all(e.clone is None for e in config.repos.values())
    ):
        text = (
            "repo_defaults.require_clone is on and no entry has a clone: "
            "every entry counts as absent"
        )
        return [("not_enabled", text)]
    return []


def _mask_warnings(config: Config) -> Warnings:
    return [
        (
            "mask_value_short",
            f"the value of {name[:_MAX_SHOWN]} (mask_env) is shorter than {MIN_SECRET}"
            " characters and is not masked",
        )
        for name in dict.fromkeys(config.mask_env)
        if 0 < len(os.environ.get(name, "")) < MIN_SECRET
    ]


def _attributes_filter(root: str) -> str | None:
    """Why the root ``.gitattributes`` gives ``filters_blanked``, if it does."""
    file = os.path.join(root, ".gitattributes")
    if not os.path.isfile(file) or os.path.islink(file):  # git does not follow a symlink
        return None
    try:
        data = read_regular(file, follow=False)
    except YamlError:
        return ".gitattributes could not be checked for filters (unreadable or over 1 MiB)"
    for line in data.splitlines():
        fields = line.split()
        if fields and not fields[0].startswith(b"#"):
            if any(field.startswith(b"filter=") for field in fields[1:]):
                return ".gitattributes names a filter, which verifyctl does not run"
    return None


def _filter_warnings(found: tree.WorkTree, git: HardGit) -> Warnings:
    reasons = [_attributes_filter(found.root)]
    if filter_names(found.git(git).config_entries()):
        reasons.append("the repository config defines a filter, which verifyctl does not run")
    text = "; ".join(reason for reason in reasons if reason)
    return [("filters_blanked", text)] if text else []


# --- validate ---


def _check_tree(
    config: Config, start: str, probing: bool
) -> tuple[str | None, Source, Warnings, probe.ProbeResult | None]:
    git = _git(config)
    found = tree.locate(start, git)
    identity = tree.identify(found, git, config)
    repo_id = identity.repo_id
    loaded = declaration.load_at_head(found.root, config, repo_id, found.git(git))

    warnings: Warnings = []
    checked: list[tuple[str, Declaration]] = []
    if loaded.declaration is not None:
        origin = "user config" if loaded.source is Source.USER_CONFIG else declaration.FILE_NAME
        checked.append((origin, loaded.declaration))
    if loaded.source is not Source.COMMITTED and declaration.committed_exists(found.root):
        # Parsed to be checked, never run: the file is not enabled or not used.
        unused, _ = declaration.read_committed(found.root)
        checked.append((declaration.FILE_NAME, unused))
        if declaration.needs_base(config, repo_id):
            code, why = (
                "file_unused",
                "it is absent or unreadable at HEAD and declaration_policy is base_only",
            )
        elif loaded.source is Source.USER_CONFIG:
            code, why = "file_unused", "user config holds a declaration for this repository"
        else:
            code, why = "not_enabled", "user config does not enable this repository"
        warnings.append((code, f"{declaration.FILE_NAME} is not used: {why}"))
    if repo_id is None:
        text = "this working tree has no repo id; no entry with a clone is bound to it"
        if identity.note is not None:
            text += f"; {identity.note}"
        warnings.append(("no_repo_id", text))
    warnings += _clone_warnings(config)
    warnings += _require_clone_warnings(config)
    if repo_id is not None and repo_id.startswith("local/"):
        remote = tree.origin_id(found, git)
        if remote is not None and remote in config.repos:
            text = f"repos.{remote[:_MAX_SHOWN]} is not used: {repo_id[:_MAX_SHOWN]} wins over it"
            warnings.append(("remote_entry_shadowed", text))
    for origin, declared in checked:
        warnings += _declaration_warnings(declared, found.root, origin)
    warnings += _mask_warnings(config)
    warnings += _filter_warnings(found, git)
    result = None
    if probing:
        in_force = None
        if loaded.declaration is not None:
            in_force = (checked[0][0], loaded.declaration)
        result = probe.probe(config, repo_id, found.root, in_force, found.git(git))
        warnings += result.findings[: probe.MAX_FINDINGS]
    return repo_id, loaded.source, warnings, result


def validate(config_flag: str | None, tree_flag: str | None, probing: bool = False) -> Report:
    """Raises ``VerifyctlError`` for anything that does not parse. ``probing`` is ``--probe``:
    it adds findings and ``probe`` and changes nothing else."""
    config = load_config(config_flag)
    start = tree_flag or "."
    repo_id: str | None = None
    source = Source.NONE
    result = probe.ProbeResult() if probing else None
    if tree.find_root(start) is None:
        warnings = _require_clone_warnings(config) + _mask_warnings(config)
    else:
        repo_id, source, warnings, found_by_probe = _check_tree(config, start, probing)
        result = found_by_probe
    payload = {
        "schema_version": SCHEMA_VERSION,
        "valid": True,
        "repo": repo_id,
        "source": source.value,
        "warnings": [{"code": c, "message": well_formed(m)} for c, m in warnings],
    }
    lines = [f"valid (repo: {repo_id or 'none'}, source: {source.value})"]
    lines += [f"warning: {code}: {text}" for code, text in warnings]
    if result is not None:
        omitted = max(0, len(result.findings) - probe.MAX_FINDINGS)
        payload["probe"] = {"checked": result.checked, "omitted": omitted}
        lines.append(
            f"probe: {result.checked} checked"
            + (f", {omitted} findings omitted" if omitted else "")
        )
    return Report(payload, "\n".join(map(printable, lines)))


# --- show-declaration ---


def _seconds(value: float) -> int | float:
    return int(value) if value.is_integer() else value


# ``run`` fills in a step's timeout by the same rule (``Config.step_timeout_s``).
def _steps(steps: tuple[Step, ...], timeout: float) -> list[dict[str, Any]]:
    return [
        {
            "name": step.name,
            "run": list(step.run),
            "dir": step.dir,
            "timeout": _seconds(timeout if step.timeout_s is None else step.timeout_s),
        }
        for step in steps
    ]


def _document(declared: Declaration, timeouts: Mapping[str, float]) -> dict[str, Any]:
    """The shape of schemas/declaration.json. A missing tier stays missing."""

    def tiers(owner: Any) -> dict[str, Any]:
        return {
            tier: _steps(getattr(owner, tier), timeouts[tier])
            for tier in _TIERS
            if getattr(owner, tier) is not None
        }

    document: dict[str, Any] = {"version": 1, **tiers(declared)}
    # With neither tier only an empty `packages` says that the declaration is one.
    if declared.packages or len(document) == 1:
        document["packages"] = {
            name: {
                # A package of globs only has no paths (the schema wants at least one).
                **({"paths": list(package.paths)} if package.paths else {}),
                **({"globs": list(package.globs)} if package.globs else {}),
                "depends_on": list(package.depends_on),
                **tiers(package),
            }
            for name, package in declared.packages.items()
        }
    if declared.parallel_packages:  # only when true (#76), so other documents stay as they were
        document["parallel_packages"] = True
    return document


def _step_lines(document: Mapping[str, Any]) -> Iterable[str]:
    if document.get("parallel_packages"):
        yield "parallel_packages: true"
    owners = [("", document)]
    for name, package in document.get("packages", {}).items():
        if "paths" in package:
            yield f"package {name}: paths {json.dumps(package['paths'], ensure_ascii=False)}"
        if "globs" in package:
            yield f"package {name}: globs {json.dumps(package['globs'], ensure_ascii=False)}"
        if package["depends_on"]:
            yield f"package {name}: depends on {', '.join(package['depends_on'])}"
        owners.append((f"{name} ", package))
    for prefix, owner in owners:
        for tier in _TIERS:
            if tier not in owner:
                continue
            if not owner[tier]:
                yield f"{prefix}{tier}: nothing to run"
            for step in owner[tier]:
                argv = json.dumps(step["run"], ensure_ascii=False)
                directory = json.dumps(step["dir"], ensure_ascii=False)
                yield (
                    f"{prefix}{tier} {step['name']}: {argv}"
                    f" (dir {directory}, timeout {step['timeout']}s)"
                )


def show_declaration(config_flag: str | None, tree_flag: str | None) -> Report:
    config = load_config(config_flag)
    git = _git(config)
    found = tree.locate(tree_flag or ".", git)
    identity = tree.identify(found, git, config)
    repo_id = identity.repo_id
    # The file of a repository that is not enabled is not read.
    loaded = declaration.load_at_head(found.root, config, repo_id, found.git(git))
    reason: NotDeclared | None = loaded.reason
    document = None
    if loaded.declaration is not None:
        timeouts = {tier: config.step_timeout_s(repo_id, tier) for tier in _TIERS}
        document = _document(loaded.declaration, timeouts)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "repo": repo_id,
        "tree": well_formed(found.root),
        "source": loaded.source.value,
        "reason": None if reason is None else reason.value,
        "declaration": document,
    }
    source = loaded.source.value + ("" if reason is None else f" ({reason.value})")
    lines = [f"repo: {repo_id or 'none'}", f"tree: {found.root}", f"source: {source}"]
    if document is not None:
        lines += _step_lines(document)
    notes = () if identity.note is None else (f"no repo id: {identity.note}",)
    return Report(payload, "\n".join(map(printable, lines)), document is not None, notes)
