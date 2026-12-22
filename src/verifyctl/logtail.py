"""The bounded tail of a step's text (interface.md, Failure summary), shared by ``summary`` and,
later, ``show-run --log`` (#64) and ``decide`` (#55).

The text is untrusted, so the tail is made in the order that keeps a masked secret masked: take a
window of the last ``limit`` plus ``WINDOW_EXTRA`` bytes, clean and mask the window, and only then
cut the result to ``limit``. A secret that the share or the window would have cut is masked
before the cut, and a cut can only shorten a masked text.
"""

from __future__ import annotations

from collections.abc import Iterable

from verifyctl.logs import clean_and_mask, cut_tail

WINDOW_EXTRA = 64 * 1024


def window(data: bytes, limit: int, extra: int = WINDOW_EXTRA) -> bytes:
    """The last ``limit`` plus ``extra`` bytes of ``data``, from a character boundary."""
    size = limit + extra
    if len(data) <= size:
        return data
    start = len(data) - size
    while start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1
    return data[start:]


def log_tail(data: bytes, limit: int, secrets: Iterable[str] = ()) -> str:
    """The last part of ``data`` (any bytes), cleaned and masked, of at most ``limit`` UTF-8
    bytes. Cut at a line start where that leaves text, else at a character boundary.

    Cleaning can shrink the window (escape sequences, for one) so that a secret cut by the window
    start is no longer ``WINDOW_EXTRA`` bytes before the cut. Then the window is doubled and the
    work redone, until the cleaned text has that margin or the window is the whole of ``data``;
    the total work is at most twice the last pass, which is at most the size of ``data``."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    extra = WINDOW_EXTRA
    while True:
        taken = window(data, limit, extra)
        cleaned = clean_and_mask(taken, secrets)
        if len(taken) == len(data) or len(cleaned) >= limit + WINDOW_EXTRA:
            break
        extra *= 2
    return cut_tail(cleaned, limit).decode("utf-8")
