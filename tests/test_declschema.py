"""The shape of a declaration (interface.md, Declaration), from a parsed mapping."""

from __future__ import annotations

from typing import Any

import pytest

from tests import schema_util
from verifyctl.declschema import Declaration, DeclarationError, Package, Step, parse_declaration

STEP = {"run": ["make"]}


def doc(**keys: Any) -> dict[str, Any]:
    return {"version": 1, **keys}


def package(**keys: Any) -> dict[str, Any]:
    return doc(packages={"core": {"paths": ["libs/core"], **keys}})


def step(**keys: Any) -> dict[str, Any]:
    return doc(lite=[{"run": ["make"], **keys}])


def test_the_model_with_defaults_filled_in() -> None:
    parsed = parse_declaration(
        doc(
            lite=[STEP, {"run": ["sh", "-c", ""], "name": "x", "dir": "web", "timeout": "2m"}],
            full=[],
            packages={
                "api": {"paths": ["services/api/"], "depends_on": ["core"], "full": [STEP]},
                "core": {"paths": ["libs/core"]},
            },
        )
    )
    assert parsed == Declaration(
        lite=(
            Step("step-1", ("make",), ".", None),
            Step("x", ("sh", "-c", ""), "web", 120.0),
        ),
        full=(),
        packages={
            "api": Package(("services/api",), ("core",), None, (Step("step-1", ("make",)),)),
            "core": Package(("libs/core",), (), None, None),
        },
    )
    assert list(parsed.packages) == ["api", "core"]


def test_a_missing_tier_differs_from_an_empty_one() -> None:
    parsed = parse_declaration(doc(lite=[]))
    assert (parsed.lite, parsed.full) == ((), None)


def test_dependency_cycles_are_allowed() -> None:
    parse_declaration(
        doc(
            packages={
                "a": {"paths": ["a"], "depends_on": ["b", "a"]},
                "b": {"paths": ["b"], "depends_on": ["a"]},
            }
        )
    )


VALID = [
    doc(lite=[STEP]),
    doc(full=[]),
    doc(packages={}),
    package(paths=["a/", "b c", "h\u00e9", "-x", "...", ".github", "a/.gitignore"]),
    doc(packages={"p": {"globs": ["libs/*", "**/tests/"]}}),
    doc(packages={"p": {"paths": ["a"], "globs": ["libs/*"], "depends_on": []}}),
    package(globs=["plugins/*/src", "a/.*", "h\u00e9/*"]),
    step(timeout=1.5),
    step(timeout=1_000_000_000),
    step(timeout="500ms"),
    step(dir="a/b"),
    doc(lite=[{"run": ["x", "", "a b", "$(id)", "; rm -rf /", "\u2603"]}]),
]

INVALID: list[tuple[dict[str, Any], str]] = [
    ({}, "version"),
    ({"version": 1}, "lite"),
    (doc(lite=[STEP]) | {"version": 2}, "version"),
    (doc(lite=[STEP]) | {"version": "1"}, "version"),
    (doc(lite=[STEP]) | {"version": True}, "version"),
    (doc(lite=[STEP]) | {"version": 1.0}, "version"),
    (doc(lite=[STEP], enabled=True), "enabled"),
    (doc(lite=[STEP], repos={}), "repos"),
    (doc(lite=None), "lite"),
    (doc(lite=[STEP], packages=None), "packages"),
    (doc(lite="make verify"), "lite"),
    (doc(lite=["make verify"]), "lite.0"),
    (doc(lite=[["make"]]), "lite.0"),
    (doc(lite=[{}]), "lite.0.run"),
    (step(run="make verify"), "lite.0.run"),
    (step(run=[]), "lite.0.run"),
    (step(run=[""]), "lite.0.run"),
    (step(run=[1]), "lite.0.run.0"),
    (step(run=["a", True]), "lite.0.run.1"),
    (step(run=["a", None]), "lite.0.run.1"),
    (step(run=["a", b"x"]), "lite.0.run.1"),
    (step(run=["a\0b"]), "lite.0.run.0"),
    (step(run=["a", "\ud800"]), "lite.0.run.1"),
    (step(shell=True), "lite.0.shell"),
    (step(env={"A": "1"}), "lite.0.env"),
    (step(name=""), "lite.0.name"),
    (step(name="-x"), "lite.0.name"),
    (step(name="a b"), "lite.0.name"),
    (step(name="a\n"), "lite.0.name"),
    (step(name="a" * 65), "lite.0.name"),
    (step(name="\u00e9"), "lite.0.name"),
    (step(name=None), "lite.0: name"),
    (doc(lite=[{"run": ["a"], "name": "step-2"}, STEP]), "lite"),
    (doc(lite=[{"run": ["a"], "name": "x"}, {"run": ["b"], "name": "x"}]), "lite"),
    (step(dir=""), "lite.0.dir"),
    (step(dir="/etc"), "lite.0.dir"),
    (step(dir=".."), "lite.0.dir"),
    (step(dir="a/../.."), "lite.0.dir"),
    (step(dir="a\0"), "lite.0.dir"),
    (step(dir=None), "lite.0: dir"),
    (step(timeout=0), "lite.0.timeout"),
    (step(timeout=-1), "lite.0.timeout"),
    (step(timeout="1h"), "lite.0.timeout"),
    (step(timeout=True), "lite.0.timeout"),
    (step(timeout=float("inf")), "lite.0.timeout"),
    (step(timeout=float("nan")), "lite.0.timeout"),
    (step(timeout=10**400), "lite.0.timeout"),
    (step(timeout=None), "lite.0: timeout"),
    (doc(packages=[]), "packages"),
    (doc(packages={"auto": {"paths": ["a"]}}), "packages"),
    (doc(packages={"all": {"paths": ["a"]}}), "packages"),
    (doc(packages={"a b": {"paths": ["a"]}}), "packages"),
    (doc(packages={"a/b": {"paths": ["a"]}}), "packages"),
    (doc(packages={"core": None}), "packages.core"),
    (doc(packages={"core": {}}), "packages.core"),
    (doc(packages={"core": {"depends_on": []}}), "packages.core"),
    (package(paths=[]), "packages.core.paths"),
    (package(paths="libs"), "packages.core.paths"),
    *[
        (package(paths=[bad]), "packages.core.paths.0")
        for bad in (
            "",
            "/",
            "/abs",
            ".",
            "..",
            "./a",
            "a/.",
            "a/..",
            "../a",
            "a/../b",
            ".git",
            "a/.git",
            ".git/hooks",
            "a//b",
            "a//",
            "a\0",
            "a\udcff",
        )
    ],
    (package(globs=[]), "packages.core.globs"),
    (package(globs="libs/*"), "packages.core.globs"),
    (package(globs=None), "packages.core: globs"),
    (package(globs=["a/*"] * 33), "packages.core.globs"),
    (doc(packages={"p": {"globs": []}}), "packages.p.globs"),
    *[
        (package(globs=[bad]), "packages.core.globs.0")
        for bad in (
            "",
            "/",
            "/a",
            ".",
            "a/..",
            "a/.git",
            "a//b",
            "a?",
            "a[b]",
            "a{b,c}",
            "a\\b",
            "!a",
            "a**",
            "a/***",
            "*",
            "**",
            "*/**",
            "**/*/",
            "a\0",
            "a\n",
            "a\udcff",
            "a" * 257,
            "/".join(["a"] * 17),
            "a*b*c*d*e*f",
            "/".join(["**"] * 5 + ["a"]),
            1,
        )
    ],
    (package(depends_on=["nope"]), "packages.core.depends_on"),
    (package(depends_on=["core", "core"]), "packages.core.depends_on"),
    (package(depends_on="core"), "packages.core.depends_on"),
    (package(extra=1), "packages.core.extra"),
    (package(lite=[{"run": "x"}]), "packages.core.lite.0.run"),
]


@pytest.mark.parametrize("data", VALID)
def test_valid_documents_agree_with_the_schema(data: dict[str, Any]) -> None:
    parse_declaration(data)
    schema_util.assert_valid("declaration", data)


# refused by the schema as well as by the code
SCHEMA_REFUSED: list[tuple[dict[str, Any], str]] = [
    (step(dir="a\n/../b"), "lite.0.dir"),
    (step(dir="\n/.."), "lite.0.dir"),
    (package(paths=["a\n//b"]), "packages.core.paths.0"),
    (package(paths=["a\n/../b"]), "packages.core.paths.0"),
    (package(paths=["a\n/.git"]), "packages.core.paths.0"),
    (step(timeout=1_000_000_001), "lite.0.timeout"),
    (step(timeout=1e10), "lite.0.timeout"),
]


@pytest.mark.parametrize(("data", "key"), SCHEMA_REFUSED)
def test_the_schema_refuses_what_the_code_refuses(data: dict[str, Any], key: str) -> None:
    with pytest.raises(DeclarationError) as caught:
        parse_declaration(data)
    assert str(caught.value).startswith(key)
    assert schema_util.errors("declaration", data)


@pytest.mark.parametrize(("data", "key"), INVALID)
def test_invalid_documents_name_the_key(data: dict[str, Any], key: str) -> None:
    with pytest.raises(DeclarationError) as caught:
        parse_declaration(data)
    assert str(caught.value).startswith(key) or f"; {key}" in str(caught.value), str(caught.value)


def test_the_message_holds_no_value_and_no_control_character() -> None:
    hostile = doc(lite=[{"run": "s3cret-value", "name": "s3cret value"}])
    hostile["\x1b[2J\nkey"] = 1
    hostile["k" * 10_000] = 1
    with pytest.raises(DeclarationError) as caught:
        parse_declaration(hostile)
    message = str(caught.value)
    assert "s3cret" not in message
    assert message.isprintable() and len(message) < 2000


def test_globs_are_in_the_model_and_a_package_may_have_only_globs() -> None:
    parsed = parse_declaration(
        doc(
            packages={
                "a": {"globs": ["libs/*", "x/"]},
                "b": {"paths": ["p"], "globs": ["q/*"]},
                "c": {"paths": ["r"]},
            }
        )
    )
    assert parsed.packages["a"] == Package((), (), None, None, ("libs/*", "x"))
    assert parsed.packages["b"].paths == ("p",)
    assert parsed.packages["b"].globs == ("q/*",)
    assert parsed.packages["c"].globs == ()


def test_a_declaration_holds_at_most_256_globs() -> None:
    def many(count: int) -> dict[str, Any]:
        packages = {
            f"p{n}": {"globs": [f"d{n}/{i}/*" for i in range(32)]} for n in range(count // 32)
        }
        return doc(packages=packages)

    parse_declaration(many(256))
    data = many(256)
    data["packages"]["extra"] = {"globs": ["z/*"]}
    with pytest.raises(DeclarationError, match=r"^packages: .*256"):
        parse_declaration(data)


def test_the_error_for_a_glob_names_the_key_and_never_the_value() -> None:
    with pytest.raises(DeclarationError) as caught:
        parse_declaration(package(globs=["s3cret?value/*"]))
    assert str(caught.value).startswith("packages.core.globs.0:")
    assert "s3cret" not in str(caught.value)


GLOB_SCHEMA_REFUSED: list[Any] = [
    package(globs=[]),
    package(globs=["/a"]),
    package(globs=["a/../b"]),
    package(globs=["a/.git"]),
    package(globs=["a//b"]),
    package(globs=["a?"]),
    package(globs=["a[b]"]),
    package(globs=["a\\b"]),
    package(globs=["a" * 257]),
    package(globs=["a/*"] * 33),
    doc(packages={"core": {"depends_on": []}}),
]


@pytest.mark.parametrize("data", GLOB_SCHEMA_REFUSED)
def test_the_schema_refuses_bad_globs_too(data: dict[str, Any]) -> None:
    assert schema_util.errors("declaration", data)


def test_a_glob_of_129_two_byte_characters_passes_the_schema_but_not_the_loader() -> None:
    """The schema counts characters, the loader bytes (interface.md, Globs)."""
    data = package(globs=["\u00e9" * 129])
    schema_util.assert_valid("declaration", data)
    with pytest.raises(DeclarationError, match=r"^packages\.core\.globs\.0: .*256 bytes"):
        parse_declaration(data)
    parse_declaration(package(globs=["\u00e9" * 128]))


def test_a_glob_with_a_trailing_newline_passes_the_schema_but_not_the_loader() -> None:
    data = package(globs=["libs/*\n"])
    schema_util.assert_valid("declaration", data)
    with pytest.raises(DeclarationError, match=r"^packages\.core\.globs\.0:"):
        parse_declaration(data)
