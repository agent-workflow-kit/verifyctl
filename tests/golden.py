"""Golden files: ``tests/golden/<name>.json`` holds the exact bytes a command prints.

``load`` checks that a file is in the canonical output form and matches its schema;
``assert_output`` compares a command's stdout to it byte for byte. To add a shape, write the file
and add it to ``SHAPES``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests import schema_util
from verifyctl.output import render_json

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"

# golden file stem -> schema name under schemas/
SHAPES: dict[str, str] = {
    "error-usage": "cli/error",
    "error-refused": "cli/error",
    "error-not-implemented": "cli/error",
    "error-interrupted": "cli/error",
    "validate": "cli/validate",
    "show-declaration-none": "cli/show-declaration",
}


def load(name: str) -> tuple[bytes, dict[str, Any]]:
    raw = (GOLDEN_DIR / f"{name}.json").read_bytes()
    document = json.loads(raw)
    assert raw == render_json(document).encode("ascii"), f"{name}: not in canonical output form"
    schema_util.assert_valid(SHAPES[name], document)
    return raw, document


def assert_output(name: str, actual: str) -> None:
    expected, _ = load(name)
    assert actual.encode("utf-8") == expected, f"{name}: output differs from the golden file"
