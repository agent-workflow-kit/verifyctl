"""Durations (interface.md, Durations), for config keys, flags and step timeouts."""

from __future__ import annotations

import math
import re

# Far beyond any real timeout or retention, and still safe for sleeps and date arithmetic.
MAX_SECONDS = 1_000_000_000

_TEXT = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h|d)?")
_UNITS = {None: 1.0, "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_FORM = "must be a number of seconds or a string like 500ms, 30s or 10m"


def parse_duration(value: object, *, zero: bool = False, days: bool = False) -> float:
    """``value`` in seconds. ``zero`` allows 0; ``days`` allows the ``h`` and ``d`` suffixes.

    ``ValueError`` messages never hold the value.
    """
    if isinstance(value, str):
        match = _TEXT.fullmatch(value)
        if match is None:
            raise ValueError(_FORM)
        number, unit = match.groups()
        if unit in ("h", "d") and not days:
            raise ValueError("h and d are not allowed here; use minutes")
        seconds = float(number) * _UNITS[unit]
    elif isinstance(value, int | float) and not isinstance(value, bool):
        seconds = value  # compared before conversion: a huge int has no float
    else:
        raise ValueError(_FORM)
    if isinstance(seconds, float) and math.isnan(seconds):
        raise ValueError(_FORM)
    if seconds < 0 or seconds > MAX_SECONDS:
        raise ValueError(f"must be between 0 and {MAX_SECONDS} seconds")
    if seconds == 0 and not zero:
        raise ValueError("must be above zero")
    return abs(float(seconds))  # abs: not -0.0
