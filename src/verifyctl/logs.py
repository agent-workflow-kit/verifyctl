"""One step's log (interface.md, Step logs and Masking).

``StepLog.write`` is the runner's sink: it only keeps the last raw bytes in memory, so it never
blocks the loop that watches the timeout. All processing happens after the step, and only its
result is written.

Masking looks for secrets twice, before and after escape sequences are removed, and masks what
either look finds. A stray introducer in front of a secret would otherwise swallow its first
character, and a secret with a colour code inside it is only whole afterwards. Characters that
are replaced by U+FFFD are replaced last, so a secret holding one is still found.
"""

from __future__ import annotations

import os
import re
from array import array
from bisect import bisect_right
from collections.abc import Iterable, Mapping
from contextlib import suppress
from typing import NamedTuple

from verifyctl.errors import ErrorCode, VerifyctlError

MASK = "[masked]"
MIN_SECRET = 8
HELD_BACK = 64 * 1024  # of raw output beyond log_max_bytes; discarded when bytes were dropped
FILE_MODE = 0o600
_write = os.write  # tests replace these names, not the ones in ``os``
_close = os.close

Span = tuple[int, int]

_STEP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

# --- cleaning ---

# Removed whole. A string sequence without its terminator ends before the line does.
_ESCAPES = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b[\]PX^_]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c\r\n]*(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b[ -/]+[0-~]"
    r"|\x1b[0-~]"
)
# Control (but tab and newline), bidirectional and invisible characters, and the lone
# surrogates that stand for bytes that are not UTF-8.
_UNSAFE = re.compile(
    "["
    "\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u034f\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2"
    "\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f"
    "\u3164\ud800-\udfff\ufdd0-\ufdef\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb\ufffe\uffff"
    "\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    "\U000e0000-\U000e0fff"
    "]"
)

UNSAFE = _UNSAFE  # also used for the path text of ``changes.shown_paths``
# What a shown path may not hold: the class above and tab, newline and carriage return.
PATH_UNSAFE = re.compile("[\t\n\r]|" + _UNSAFE.pattern)


class _Removed:
    """The removed spans, held as machine integers: escape-heavy output has very many."""

    def __init__(self) -> None:
        self.starts = array("q")
        self.ends = array("q")
        self.before = array("q", [0])  # how much the first n spans removed

    def drop(self, match: re.Match[str]) -> str:
        start, end = match.span()
        self.starts.append(start)
        self.ends.append(end)
        self.before.append(self.before[-1] + end - start)
        return ""


def _strip_escapes(text: str) -> tuple[str, _Removed]:
    """``text`` without escape sequences and with ``\\r`` as ``\\n``, and what was removed."""
    removed = _Removed()
    return _ESCAPES.sub(removed.drop, text).replace("\r", "\n"), removed


class _Mapper:
    """A position before removal, as a position after it."""

    def __init__(self, removed: _Removed) -> None:
        self._removed = removed

    def __call__(self, position: int) -> int:
        removed = self._removed
        index = bisect_right(removed.starts, position)
        if index and position < removed.ends[index - 1]:
            return removed.starts[index - 1] - removed.before[index - 1]
        return position - removed.before[index]


# --- masking ---

# The group is what is replaced.
_TOKENS = re.compile(
    r"(?<![A-Za-z0-9_])("
    r"gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}"
    r")"
)
_SLACK = re.compile(r"(?i:https://hooks\.slack\.com(?::[0-9]+)?/services/)([^\s\"'<>`]+)")
_AUTHORITY = re.compile(r"://([^\s/?#\"<>]+)")
# A password holding "/", "?" or "#", which ends the authority above. Digits before one of those
# are a port. Every repetition is bounded: each "://" is looked at for a bounded length.
_URL_PASSWORD = re.compile(
    r"://([^\s/?#:@\[\]\"<>]{0,256}:(?![0-9]{1,256}[/?#])[^\s@\"<>]{1,256})@"
)
# Backslashes are a quote escaped in JSON; a second colon makes it a path ("authorization::").
_AUTHORIZATION = re.compile(r"(?i:authorization)\\*[\"']?[ \t]*:(?!:)[ \t]*([^\n]+)")
_KEY_MARKER = re.compile(r"-----(BEGIN|END) (?:[A-Z0-9]+ ){0,4}PRIVATE KEY(?: BLOCK)?-----")
# One run of blanks can only be read one way: no backtracking over them.
_BASE64_LINE = re.compile(r"[ \t]*(?:[A-Za-z0-9+/=]+[ \t]*)?")
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{16}")
_BASE64_TOKEN = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_KEY_HEADER = re.compile(r"[ \t]*(?:Proc-Type|DEK-Info|Comment|Version|Charset|MessageID|Hash):")


def secret_values(env: Mapping[str, str], names: Iterable[str]) -> tuple[str, ...]:
    """What ``mask_env`` hides: the values, of 8 characters or more, that the caller had."""
    values = (env.get(name, "") for name in names)
    # Decoded as the output is, whatever the locale made of the environment.
    return tuple(
        os.fsencode(value).decode("utf-8", "surrogateescape")
        for value in values
        if len(value) >= MIN_SECRET
    )


def _needles(secrets: Iterable[str]) -> tuple[str, ...]:
    """Each secret as it can appear before and after cleaning, and each long line of it."""
    found: set[str] = set()
    for secret in secrets:
        lf = secret.replace("\r\n", "\n")
        # A terminal's CRLF is cleaned to two newlines.
        doubled = lf.replace("\n", "\n\n")
        for form in (secret, _strip_escapes(secret)[0], lf, doubled):
            found.add(form)
            found.update(line.strip() for line in form.splitlines())
    return tuple(needle for needle in found if len(needle) >= MIN_SECRET)


def _value_spans(text: str, needle: str) -> Iterable[Span]:
    """Every occurrence, those that overlap or touch joined."""
    size = len(needle)
    start = text.find(needle)
    while start >= 0:
        end = start + size
        # The furthest occurrence that begins inside this run; jumps, so repetitive output
        # does not cost one step per character.
        while (further := text.rfind(needle, end - size + 1, end + size)) >= 0:
            end = further + size
        yield start, end
        start = text.find(needle, end)


def _key_line(text: str, start: int, end: int) -> bool:
    """Whether ``text[start:end]`` can be a line of a private key, maybe behind a prefix."""
    if _BASE64_LINE.fullmatch(text, start, end) or _KEY_HEADER.match(text, start, end):
        return True
    last = end
    while last > start and text[last - 1] in " \t\"',":
        last -= 1
    return last - 16 >= start and _BASE64_RUN.match(text, last - 16, last) is not None


def _last_line(text: str, start: int, end: int) -> bool:
    """Whether ``text[start:end]``, just before an END line, can be the key's short last line
    behind a prefix."""
    words = text[start:end].rsplit(maxsplit=1)
    if not words or len(words[-1]) < 4 or len(words[-1]) % 4:
        return False
    return _BASE64_TOKEN.fullmatch(words[-1]) is not None


def _open_block(text: str, begin: Span, limit: int) -> Span:
    """A block without its last line: the rest of its first line, then what looks like key
    material, never past ``limit`` (the next BEGIN, or the end of the text)."""
    end = text.find("\n", begin[1], limit)
    if end < 0:
        return begin[0], limit
    while end < limit:
        newline = text.find("\n", end + 1, limit)
        if newline < 0:
            # The last line, or what a cut key left in front of the next BEGIN.
            if (limit == len(text) or text[end + 1 : limit].strip()) and _key_line(
                text, end + 1, limit
            ):
                end = limit
            break
        if not _key_line(text, end + 1, newline):
            break
        end = newline
    return begin[0], end


def _key_spans(text: str) -> Iterable[Span]:
    """PEM private key blocks. Without its last line a block runs on over what looks like key
    material; without its first line it is taken back over the same."""
    begin: Span | None = None  # the open block
    floor = 0  # nothing before this is looked at again
    for marker in _KEY_MARKER.finditer(text):
        if marker[1] == "BEGIN":
            if begin is not None:
                yield _open_block(text, begin, marker.start())
            begin = marker.span()
            continue
        if begin is not None:
            start = begin[0]
        else:
            newline = text.rfind("\n", floor, marker.start())
            start = floor if newline < 0 else newline + 1
            just_before_end = True
            while start > floor:
                previous = text.rfind("\n", floor, start - 1)
                previous = floor if previous < 0 else previous + 1
                if not (
                    _key_line(text, previous, start - 1)
                    or (just_before_end and _last_line(text, previous, start - 1))
                ):
                    break
                start = previous
                just_before_end = False
        yield start, marker.end()
        begin, floor = None, marker.end()
    if begin is not None:
        yield _open_block(text, begin, len(text))


def _secret_spans(text: str, needles: tuple[str, ...]) -> Iterable[Span]:
    for needle in needles:
        yield from _value_spans(text, needle)
    for pattern in (_TOKENS, _SLACK, _URL_PASSWORD, _AUTHORIZATION):
        for match in pattern.finditer(text):
            yield match.span(1)
    for match in _AUTHORITY.finditer(text):
        userinfo, at, _ = match[1].rpartition("@")
        if at and userinfo.partition(":")[2]:
            yield match.start(1), match.start(1) + len(userinfo)
    yield from _key_spans(text)


def _merged(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if start >= end:
            continue
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _process(decoded: str, needles: tuple[str, ...], discard: int) -> str:
    """Steps 2 and 3, then what came of ``decoded[:discard]`` is left out."""
    text, removed = _strip_escapes(decoded)
    position = _Mapper(removed)
    spans = list(_secret_spans(text, needles))
    # "\r" ends a line here too; one character for one, so positions stay.
    early = _secret_spans(decoded.replace("\r", "\n"), needles)
    spans.extend((position(s), position(e)) for s, e in early)
    cursor = boundary = position(discard)
    parts: list[str] = []
    for start, end in _merged(spans):
        if start < boundary:  # begins in what is discarded: all of it goes
            cursor = max(cursor, end)
            continue
        parts.append(text[cursor:start])
        parts.append(MASK)
        cursor = end
    parts.append(text[cursor:])
    return _UNSAFE.sub("\ufffd", "".join(parts))


# --- the log ---

_NON_BLANK = re.compile(rb"\S")
_DROPPED_PREFIX = b"[verifyctl: earlier output dropped;"


def strip_dropped(data: bytes) -> bytes:
    """``data`` of a stored log without its first line when that is the line that says earlier
    output was dropped (it is not output of the step)."""
    if data.startswith(_DROPPED_PREFIX) and b"\n" in data:
        return data[data.find(b"\n") + 1 :]
    return data


def cut_tail(data: bytes, limit: int) -> bytes:
    """The last ``limit`` bytes of ``data`` or fewer: from a line start when one leaves some
    text, else from a character boundary. ``data`` is UTF-8."""
    start = len(data) - limit
    if start <= 0:
        return data
    newline = data.find(b"\n", start - 1)
    if newline >= 0 and _NON_BLANK.search(data, newline + 1):
        start = newline + 1
    else:
        while start < len(data) and data[start] & 0xC0 == 0x80:
            start += 1
    return data[start:]


def clean_and_mask(raw: bytes, secrets: Iterable[str] = ()) -> bytes:
    """Steps 2 and 3 of a log (escape sequences, masking, unsafe characters) for ``raw``, which
    is UTF-8 or not. The result is UTF-8."""
    decoded = raw.decode("utf-8", "surrogateescape")
    return _process(decoded, _needles(secrets), 0).encode("utf-8")


class Rendered(NamedTuple):
    data: bytes
    truncated: bool

    @property
    def body(self) -> bytes:
        """``data`` without the line that says earlier output was dropped."""
        if self.truncated and self.data.startswith(_DROPPED_PREFIX):
            return self.data[self.data.find(b"\n") + 1 :]
        return self.data


class LogFile(NamedTuple):
    path: str
    truncated: bool


def log_name(position: int, step_name: str) -> str:
    """``<nnn>-<step>.log``; ``position`` is the step's place in the run, from 1."""
    if not _STEP_NAME.fullmatch(step_name):
        raise ValueError(f"not a step name: {step_name!r}")
    return f"{position:03d}-{step_name}.log"


class StepLog:
    """The output of one step. Give ``write`` to ``StepRunner.run`` as its sink, then
    ``save``."""

    def __init__(self, max_bytes: int, secrets: Iterable[str] = ()) -> None:
        self._max = max_bytes
        self._needles = _needles(secrets)
        self._raw = bytearray()
        self._received = 0

    @property
    def buffered(self) -> int:
        return len(self._raw)

    def write(self, chunk: bytes) -> None:
        capacity = self._max + HELD_BACK
        self._received += len(chunk)
        self._raw += chunk[-capacity:]
        if (excess := len(self._raw) - capacity) > 0:
            del self._raw[:excess]

    def render(self) -> Rendered:
        """The processed log: what is safe to store."""
        dropped = self._received > len(self._raw)
        discard = 0
        if dropped:
            mark = min(HELD_BACK, len(self._raw))
            # Not inside a character.
            for _ in range(3):  # a character has at most three continuation bytes
                if mark < len(self._raw) and self._raw[mark] & 0xC0 == 0x80:
                    mark += 1
            discard = len(self._raw[:mark].decode("utf-8", "surrogateescape"))
        decoded = self._raw.decode("utf-8", "surrogateescape")
        data = _process(decoded, self._needles, discard).encode("utf-8")
        if len(data) > self._max:
            data = cut_tail(data, self._max)
            dropped = True
        if dropped:
            header = f"[verifyctl: earlier output dropped; {self._received} bytes received]\n"
            data = header.encode("ascii") + data
        return Rendered(data, dropped)

    def save(
        self, directory_fd: int, directory: str, name: str, rendered: Rendered | None = None
    ) -> LogFile:
        """Write the log as ``name`` in the directory open as ``directory_fd`` (``directory`` is
        its path, for the result). Nothing that is already there is written to or followed; a
        failed write leaves no file and raises ``internal``.

        ``run`` calls this when a step ends; a failed write is a warning, the step keeps its status.
        """
        data, truncated = self.render() if rendered is None else rendered
        path = os.path.join(directory, name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(name, flags, FILE_MODE, dir_fd=directory_fd)
            closed = False
            try:
                os.fchmod(fd, FILE_MODE)
                view = memoryview(data)
                while view:
                    view = view[_write(fd, view) :]
                closed = True  # before the call: a descriptor is never closed twice
                _close(fd)
            except BaseException:
                if not closed:
                    with suppress(OSError):
                        _close(fd)
                os.unlink(name, dir_fd=directory_fd)
                raise
        except OSError as error:
            raise VerifyctlError(
                ErrorCode.INTERNAL, f"cannot write the step log {path}: {error.strerror}"
            ) from None
        return LogFile(path, truncated)
