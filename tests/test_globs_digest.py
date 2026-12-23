"""The declaration digest and ``globs`` (interface.md, Declaration digest; #77)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from verifyctl import declaration
from verifyctl.config import Config
from verifyctl.declaration import Loaded, Source
from verifyctl.declschema import parse_declaration

STEP = {"name": "s", "run": ["true"], "timeout": "5m"}
STEP_FORM = {"name": "s", "run": ["true"], "dir": ".", "timeout_s": 300.0}


def digest(packages: dict[str, Any]) -> str | None:
    loaded = Loaded(
        Source.COMMITTED,
        declaration=parse_declaration({"version": 1, "packages": packages}),
    )
    return declaration.digest(loaded, Config(), None)


def canonical(packages: dict[str, Any]) -> str:
    """The documented canonical form written out by hand, hashed."""
    form = {
        "version": 1,
        "source": "committed",
        "drop_env": sorted(set(Config().drop_env)),
        "lite": None,
        "full": None,
        "packages": packages,
    }
    text = json.dumps(form, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(text.encode("ascii")).hexdigest()


def pkg(**keys: Any) -> dict[str, Any]:
    return {"depends_on": [], "lite": None, "full": [STEP_FORM], **keys}


def test_a_declaration_without_globs_has_the_digest_it_always_had() -> None:
    declared = {
        "a": {"paths": ["b", "a/"], "full": [STEP]},
        "c": {"paths": ["c"], "depends_on": ["a"], "full": [STEP]},
    }
    assert digest(declared) == canonical(
        {"a": pkg(paths=["a", "b"]), "c": pkg(paths=["c"], depends_on=["a"])}
    )


def test_the_canonical_form_has_globs_only_for_a_package_that_has_them() -> None:
    declared = {
        "a": {"paths": ["a"], "full": [STEP]},
        "g": {"globs": ["z/*", "a/*", "\u00e9/*"], "full": [STEP]},
        "m": {"paths": ["m"], "globs": ["m2/*"], "full": [STEP]},
    }
    assert digest(declared) == canonical(
        {
            "a": pkg(paths=["a"]),
            "g": pkg(paths=[], globs=["a/*", "z/*", "\u00e9/*"]),
            "m": pkg(paths=["m"], globs=["m2/*"]),
        }
    )


def test_globs_change_the_digest_and_their_order_and_a_trailing_slash_do_not() -> None:
    base = {"g": {"globs": ["a/*", "b/*"], "full": [STEP]}}
    same = {"g": {"globs": ["b/*/", "a/*"], "full": [STEP]}}
    other = {"g": {"globs": ["a/*", "c/*"], "full": [STEP]}}
    none = {"g": {"paths": ["a"], "full": [STEP]}}
    assert digest(base) == digest(same)
    assert len({digest(base), digest(other), digest(none)}) == 3


def test_adding_a_glob_to_paths_changes_the_digest() -> None:
    plain = {"g": {"paths": ["a"], "full": [STEP]}}
    both = {"g": {"paths": ["a"], "globs": ["a/*"], "full": [STEP]}}
    assert digest(plain) != digest(both)
