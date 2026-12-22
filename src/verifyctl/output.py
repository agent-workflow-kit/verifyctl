"""What is printed: the one JSON form of ``--json``, and text made safe for a terminal."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

# The ``schema_version`` of every JSON document verifyctl prints or stores (interface.md, Versions).
SCHEMA_VERSION = 1

_SURROGATE = re.compile("[\ud800-\udfff]")


def well_formed(text: str) -> str:
    """``text`` as it can stand in JSON: a lone surrogate (a non-UTF-8 byte of an argument or
    file name) becomes ``U+FFFD``."""
    return _SURROGATE.sub("\ufffd", text)


def render_json(payload: Mapping[str, Any]) -> str:
    """Compact, ASCII only, one line, newline last. Key order is the producer's."""
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"


# Control, format (bidirectional and invisible), surrogate, private-use, unassigned and the
# line and paragraph separators.
_UNPRINTABLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


def printable(text: str) -> str:
    """``text`` as one line for a person: what could drive a terminal becomes ``U+FFFD``."""
    return "".join("\ufffd" if unicodedata.category(c) in _UNPRINTABLE else c for c in text)
