"""The one JSON form of everything printed on stdout under ``--json``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def render_json(payload: Mapping[str, Any]) -> str:
    """Compact, ASCII only, one line, newline last. Key order is the producer's."""
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"
