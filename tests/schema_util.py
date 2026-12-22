"""Validate documents against the repo's ``schemas/`` (draft 2020-12, cross-file ``$ref``).

A schema is named by its path under ``schemas/`` without the suffix, for example ``cli/error``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"


def names() -> list[str]:
    return sorted(
        p.relative_to(SCHEMAS).with_suffix("").as_posix() for p in SCHEMAS.rglob("*.json")
    )


def load(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / f"{name}.json").read_text(encoding="utf-8"))


def validator(name: str) -> Draft202012Validator:
    # Every ``$ref`` is relative and resolves against the ``verifyctl/...`` ``$id`` of its file.
    resources = [Resource.from_contents(load(n)) for n in names()]
    return Draft202012Validator(load(name), registry=resources @ Registry())


def errors(name: str, document: Any) -> list[str]:
    return [e.message for e in validator(name).iter_errors(document)]


def assert_valid(name: str, document: Any) -> None:
    found = errors(name, document)
    assert not found, found


def assert_valid_def(name: str, document: Any) -> None:
    """``document`` against ``$defs/<name>`` of ``defs.json``."""
    resources = [Resource.from_contents(load(n)) for n in names()]
    schema = {"$ref": f"verifyctl/defs.json#/$defs/{name}"}
    found = [
        e.message
        for e in Draft202012Validator(schema, registry=resources @ Registry()).iter_errors(document)
    ]
    assert not found, found
