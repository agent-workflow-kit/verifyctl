"""What is printed: the one JSON form of ``--json``, and text made safe for a terminal."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from typing import Any


def render_json(payload: Mapping[str, Any]) -> str:
    """Compact, ASCII only, one line, newline last. Key order is the producer's."""
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"


# Control, format (bidirectional and invisible), surrogate, private-use, unassigned and the
# line and paragraph separators.
_UNPRINTABLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def printable(text: str) -> str:
    """``text`` as one line for a person: what could drive a terminal becomes ``U+FFFD``."""
    return "".join("\ufffd" if unicodedata.category(c) in _UNPRINTABLE else c for c in text)
