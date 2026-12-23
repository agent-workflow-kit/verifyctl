"""Caller labels of a run (interface.md, Labels; design D48).

``parse`` checks the command line, ``masked`` gives the stored form. A label is the caller's
own text: it never reaches a digest, a counter key, a lock, an environment or ``log.jsonl``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence

from verifyctl.logs import clean_and_mask

MAX_LABELS = 8
MAX_VALUE = 128
STORED_MAX_VALUE = 1024  # the schemas' bound: headroom over MAX_VALUE (masking never lengthens)

KEY = re.compile(r"[a-z][a-z0-9_.-]{0,31}")
VALUE = re.compile(rf"[\x20-\x7e]{{1,{MAX_VALUE}}}")


def parse(given: Sequence[str] | None) -> dict[str, str]:
    """The labels of ``--label KEY=VALUE`` arguments. ``ValueError`` (a message that does not
    repeat a value, which may be a secret) for anything the form does not allow."""
    found: dict[str, str] = {}
    for position, text in enumerate(given or (), 1):
        key, separator, value = text.partition("=")
        if not separator:
            raise ValueError(f"--label {position}: must be KEY=VALUE")
        if KEY.fullmatch(key) is None:
            raise ValueError(
                f"--label {position}: the key must be 1 to 32 characters, a lower-case letter"
                " then lower-case letters, digits, '_', '.' or '-'"
            )
        if VALUE.fullmatch(value) is None or value != value.strip(" "):
            raise ValueError(
                f"--label {position}: the value must be 1 to {MAX_VALUE} printable ASCII characters"
                " without a leading or trailing space"
            )
        if key in found:
            raise ValueError(f"--label {position}: the key was given before")
        found[key] = value
    if len(found) > MAX_LABELS:
        raise ValueError(f"--label: at most {MAX_LABELS} labels")
    return found


def masked(labels: Mapping[str, str], secrets: Iterable[str]) -> dict[str, str]:
    """``labels`` with every value masked like step output; this is the stored form. A key is
    never masked: ``ValueError`` (without the key) if it holds a secret, as it would be stored."""
    needles = tuple(secrets)
    for position, key in enumerate(labels, 1):
        if clean_and_mask(key.encode("ascii"), needles).decode("utf-8") != key:
            raise ValueError(f"--label {position}: the key must not hold a configured secret")
    return {
        key: clean_and_mask(value.encode("ascii"), needles).decode("utf-8")
        for key, value in labels.items()
    }
