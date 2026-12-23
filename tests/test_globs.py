"""The glob dialect of package ``globs`` (interface.md, Globs)."""

from __future__ import annotations

import os
import time

import pytest

from verifyctl import globs


def hit(pattern: str, path: str | bytes) -> bool:
    raw = path if isinstance(path, bytes) else path.encode("utf-8", errors="surrogateescape")
    return globs.matches(globs.check(pattern), raw)


# --- the dialect ---


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("libs/*", "libs/core", True),
        ("libs/*", "libs/core/a.py", True),  # the ancestor libs/core matches
        ("libs/*", "libs", False),  # nothing below libs matched yet
        ("libs/*", "other/core", False),
        ("plugins/*/src", "plugins/a/src/main.c", True),
        ("plugins/*/src", "plugins/a/lib/main.c", False),
        ("plugins/*/src", "plugins/a/b/src/main.c", False),  # `*` is one component
        ("**/tests", "a/b/tests/x.py", True),
        ("**/tests", "tests/x.py", True),  # `**` takes zero components
        ("**/tests", "a/b/test/x.py", False),
        ("a/**/z", "a/z", True),
        ("a/**/z", "a/b/c/z", True),
        ("a/**/z", "a/b/c", False),
        ("a/**/z/y", "a/z/q/z/y/w", True),  # `**` absorbs z/q
        ("a/**", "a", True),  # `**` may take nothing: the prefix rule accepts a itself
        ("a/**", "a/b/c", True),
        ("a/**/**/b", "a/b", True),
        ("src/*.py", "src/main.py", True),
        ("src/*.py", "src/main.pyc", False),
        ("src/*.py", "src/sub/main.py", False),
        ("src/*.py", "src/.py", True),  # `*` may be empty
        ("*/src", ".hidden/src", True),  # `*` matches a leading dot
        ("src/.*", "src/.cfg", True),
        ("src/a*b*c", "src/aXbYc", True),
        ("src/a*b*c", "src/abc", True),
        ("src/a*b*c", "src/acb", False),
        ("src/*a*", "src/xax", True),
        ("src/pre*", "src/pre", True),
        ("src/*suf", "src/xsuf", True),
        ("src/*suf", "src/suf2", False),
        ("a/*a", "a/a", True),
        ("a/*aa", "a/a", False),  # prefix and suffix may not overlap
        ("Libs/*", "libs/core", False),  # case-sensitive
        ("libs/core/", "libs/core/a", True),  # a trailing / is dropped
    ],
)
def test_matching(pattern: str, path: str, expected: bool) -> None:
    assert hit(pattern, path) is expected


def test_matching_is_on_bytes_with_no_normalisation() -> None:
    assert hit("caf\u00e9/*", "caf\u00e9/x")
    assert not hit("caf\u00e9/*", "cafe\u0301/x")  # decomposed spelling does not match
    assert hit("*/x", b"\xff\xfe/x")  # invalid UTF-8 is matched by `*`
    assert hit("*/x", "\udcff/x")  # a surrogate-escaped name is the same bytes
    assert not hit("a\u00e9", b"a\xc3")
    assert hit("d*/x", "d\u00e9/x")  # `*` matches the two bytes of one character


def test_a_component_is_never_split_on_a_slash_inside_text() -> None:
    assert not hit("a*b", "a/b")
    assert not hit("a/*/c", "a/c")  # `*` needs a component


def test_no_wildcard_in_the_path_is_special() -> None:
    assert hit("a/b", "a/b")
    assert not hit("a/b", "a/*")
    assert hit("lib/x", "lib/x")


# --- refused patterns ---


@pytest.mark.parametrize(
    "pattern",
    [
        "",
        "/",
        "/abs/x",
        "a//b",
        ".",
        "./a",
        "a/./b",
        "..",
        "a/../b",
        "a/.git/b",
        ".git",
        ".git/x",
        "a/.git",
        "a?b",
        "a/[ab]",
        "a]",
        "a/{x,y}",
        "a}",
        "a\\b",
        "!a",
        "a/!b",
        "a/**b",
        "a/b**",
        "a/***",
        "a/x**y/z",
        "a\0b",
        "a\nb",
        "a\tb",
        "a\x7fb",
        "a\x85b",
        "a\ud800b",
        "*",
        "**",
        "*/*",
        "**/*",
        "**/**",
        "*/**/*",
        "*/",
        "**/",
    ],
)
def test_refused(pattern: str) -> None:
    with pytest.raises(ValueError, match=r"^[^\n]*$") as error:
        globs.check(pattern)
    assert len(pattern) < 6 or pattern not in str(error.value)  # no value in the message


@pytest.mark.parametrize(
    "pattern",
    [
        "a",
        "a/b",
        "libs/*",
        "**/tests",
        "a/**/b",
        "\u00e9/*",
        ".github/*",
        "a b/c",
        "-x/*",
        "a/\u202e/*",  # bidi is not a control character: allowed, cleaned when shown
    ],
)
def test_accepted(pattern: str) -> None:
    assert globs.check(pattern) == pattern


def test_a_real_component_in_front_allows_wildcards_after_it() -> None:
    assert globs.check("x/*/**") == "x/*/**"
    assert globs.check("**/x/*") == "**/x/*"


def test_a_trailing_slash_is_dropped_once() -> None:
    assert globs.check("a/b/") == "a/b"
    with pytest.raises(ValueError, match="empty"):
        globs.check("a/b//")


def test_limits() -> None:
    assert globs.check("a" * 256) == "a" * 256
    with pytest.raises(ValueError, match="256"):
        globs.check("a" * 257)
    with pytest.raises(ValueError, match="256"):
        globs.check("\u00e9" * 129)  # 258 bytes
    assert globs.check("/".join(["a"] * 16))
    with pytest.raises(ValueError, match="16"):
        globs.check("/".join(["a"] * 17))
    assert globs.check("a*b*c*d*e/x")  # 4 stars
    with pytest.raises(ValueError, match="4"):
        globs.check("a*b*c*d*e*f/x")
    four = "/".join(["**"] * 4 + ["x"])
    assert globs.check(four)
    with pytest.raises(ValueError, match="4"):
        globs.check("/".join(["**"] * 5 + ["x"]))


# --- the below test of a single changed entry ---


def below(pattern: str, entry: str | bytes) -> bool:
    raw = entry if isinstance(entry, bytes) else entry.encode()
    return globs.below(globs.check(pattern), raw)


@pytest.mark.parametrize(
    ("pattern", "entry", "expected"),
    [
        ("vendor/*/src", "vendor/sub", True),  # the entry is consumed, src remains
        ("vendor/**", "vendor/sub", False),  # nothing real remains
        ("vendor/**/x", "vendor/sub", True),
        ("vendor/sub/x", "vendor/sub", True),
        ("vendor/sub/*", "vendor/sub", True),
        ("vendor/sub", "vendor/sub", False),  # matches it, not below it
        ("vendor/*", "vendor/sub", False),
        ("vendor/sub/**/**", "vendor/sub", False),
        ("vendor/sub/**/*", "vendor/sub", True),
        ("vendor/other/x", "vendor/sub", False),
        ("vendor/*/x/y", "vendor/sub", True),
        ("a/b/c", "a", True),  # entry components consumed, b/c remain
        ("a/b/c", "a/b/", True),  # nested repository entries carry a trailing slash
        ("**/x", "a/b", True),  # ** takes a/b, x remains
        ("a/**/b/x", "a/b", True),
        ("a/b", "a/b/c", False),  # the pattern is shorter than the entry
        ("a/*/b", "a/b", True),  # a/* consumes a/b and b remains: a/b/b matches
    ],
)
def test_below(pattern: str, entry: str, expected: bool) -> None:
    assert below(pattern, entry) is expected


# --- no filesystem, no catastrophic matching ---


def test_matching_never_touches_the_filesystem(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the file system was used")

    # Only inside the block: the harness scans /proc at teardown.
    with monkeypatch.context() as patched:
        for name in ("stat", "lstat", "scandir", "listdir", "readlink", "access"):
            patched.setattr(os, name, refuse)
        assert hit("libs/*/src", "libs/a/src/x")
        assert not below("a/b", "a/b/c")
        assert globs.below(globs.check("v/*/x"), b"v/link")


def test_many_stars_do_not_backtrack() -> None:
    pattern = "a*a*a*a*b"
    start = time.monotonic()
    assert not hit(pattern, "a" * 400)
    assert not hit("**/**/**/**/x/*a*a*a*b", "/".join(["a" * 60] * 50))
    assert time.monotonic() - start < 2


def test_a_long_path_is_fine() -> None:
    assert hit("**/x", "/".join(["d"] * 5000) + "/x")
    assert not hit("a/**/**/**/**/x", "a/" + "/".join(["d"] * 3000))
