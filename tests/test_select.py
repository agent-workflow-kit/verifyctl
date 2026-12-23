"""Package selection (interface.md, Selection and Outcomes)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import detect
from verifyctl.declschema import Declaration, parse_declaration
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.select import Selection, Unverified, select

STEPS = [{"run": ["true"]}]


def declared(packages: dict[str, Any] | None = None, **tiers: Any) -> Declaration:
    data: dict[str, Any] = {"version": 1, **tiers}
    if packages is not None:
        data["packages"] = packages
    return parse_declaration(data)


def package(*paths: str, on: tuple[str, ...] = (), **tiers: Any) -> dict[str, Any]:
    tiers = tiers or {"lite": STEPS}
    return {"paths": list(paths), "depends_on": list(on), **tiers}


# api and cli depend on core, web on api; docs stands alone.
SHOP = declared(
    {
        "web": package("apps/web", on=("api",)),
        "api": package("apps/api/", on=("core",)),
        "cli": package("apps/cli", "bin/cli.py", on=("core",)),
        "core": package("libs/core"),
        "docs": package("docs"),
    },
    lite=STEPS,
)
EVERY = ("core", "api", "cli", "docs", "web")


def auto(
    declaration: Declaration, *changed: str | bytes, scope: tuple[str, ...] = ("auto",)
) -> Selection:
    paths = [c if isinstance(c, bytes) else c.encode() for c in changed]
    return select(declaration, "lite", paths, scope, frozenset())


def test_a_shared_package_selects_its_dependents() -> None:
    found = auto(SHOP, "libs/core/x.py")
    assert found.packages == ("core", "api", "cli", "web")
    assert found.repo_wide
    assert found.unverified is None
    assert found.coverage == "partial"
    assert (found.uncovered, found.uncovered_repo_wide) == ((), False)


def test_a_leaf_selects_only_itself_and_not_what_it_depends_on() -> None:
    assert auto(SHOP, "apps/web/x").packages == ("web",)
    assert auto(SHOP, "apps/api/x").packages == ("api", "web")


def test_steps_are_repo_wide_first_then_packages_in_run_order() -> None:
    declaration = declared(
        {
            "b": package("b", on=("a",), lite=[{"run": ["b1"]}, {"run": ["b2"]}]),
            "a": package("a", lite=[{"run": ["a1"]}], full=[{"run": ["not-lite"]}]),
        },
        lite=[{"run": ["top1"]}, {"run": ["top2"]}],
    )
    found = auto(declaration, "a/x")
    assert [(s.package, s.step.run[0]) for s in found.steps] == [
        (None, "top1"),
        (None, "top2"),
        ("a", "a1"),
        ("b", "b1"),
        ("b", "b2"),
    ]


@pytest.mark.parametrize(
    "path",
    [
        "Makefile",
        ".verifyctl.yaml",
        "libs/core2/x",
        "libs",  # the parent of a package path, e.g. replaced by a symlink
        "libs/",  # a nested repository
        "Libs/core/x",
        "apps/web.bak",
        "docs ",
        "x/docs/a",
        "bin/cli.pyc",
        "docs\n/a",
        "d\u00f6cs/a",
    ],
)
def test_a_file_in_no_package_selects_everything(path: str) -> None:
    found = auto(SHOP, "docs/a", path)
    assert found.packages == EVERY
    assert found.repo_wide
    assert found.coverage == "all"


def test_a_name_that_is_not_utf8_is_unmatched_or_matched_by_bytes() -> None:
    assert auto(SHOP, b"\xff\xfe").packages == EVERY
    assert auto(SHOP, b"docs/\xff").packages == ("docs",)


def test_unicode_package_paths_match() -> None:
    declaration = declared({"a": package("d\u00f6cs"), "b": package("b")})
    assert auto(declaration, "d\u00f6cs/x").packages == ("a",)


@pytest.mark.parametrize("path", ["docs", "docs/", "docs/a/b/c", "bin/cli.py"])
def test_a_path_matches_itself_and_what_is_below_it(path: str) -> None:
    expected = ("cli",) if path.startswith("bin") else ("docs",)
    assert auto(SHOP, path).packages == expected


def test_overlapping_paths_match_every_package() -> None:
    declaration = declared({"wide": package("src"), "one": package("src/one"), "z": package("z")})
    assert auto(declaration, "src/one/x").packages == ("one", "wide")


# "outer" owns what git lists as one entry; "inner" and "tool" declare paths below it.
NESTED = declared(
    {
        "outer": package("third_party", "vendor"),
        "inner": package("third_party/proto"),
        "tool": package("vendor/tool/src"),
        "user": package("user", on=("inner",)),
        "other": package("other", "third_party-x/y"),
    }
)


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("third_party/proto", ("inner", "outer", "user")),  # a submodule bump
        ("third_party", ("inner", "outer", "user")),  # a retargeted symlink directory
        ("vendor/", ("outer", "tool")),  # a nested repository
        ("vendor/tool", ("outer", "tool")),
        ("third_party/other", ("outer",)),
    ],
)
def test_an_entry_above_a_package_path_selects_that_package_too(
    entry: str, expected: tuple[str, ...]
) -> None:
    assert auto(NESTED, entry).packages == expected


@pytest.mark.parametrize("entry", ["third_party", "third_party/", "libs"])
def test_a_package_below_an_entry_does_not_own_it(entry: str) -> None:
    declaration = declared(
        {"a": package("third_party/proto", "libs/core"), "b": package("b")},
    )
    assert auto(declaration, entry).packages == ("a", "b")


def test_a_scope_reports_a_package_below_a_changed_entry() -> None:
    found = auto(NESTED, "third_party", scope=("outer",))
    assert found.uncovered == ("inner", "user")


@pytest.mark.parametrize("name", [".verifyctl.yaml", ".Verifyctl.yaml", ".VERIFYCTL.YAML"])
@pytest.mark.parametrize("listed", [".verifyctl.yaml", ".Verifyctl.yaml", "b"])
def test_a_change_to_the_declaration_file_selects_everything(name: str, listed: str) -> None:
    declaration = declared({"a": package(listed), "b": package("b")}, lite=STEPS)
    found = auto(declaration, name)
    assert (found.packages, found.repo_wide, found.coverage) == (("a", "b"), True, "all")
    named = auto(declaration, name, scope=("b",))
    assert (named.uncovered, named.uncovered_repo_wide) == (("a",), True)


def test_a_declaration_file_below_the_root_is_an_ordinary_file() -> None:
    declaration = declared({"a": package("sub"), "b": package("b")})
    assert auto(declaration, "sub/.verifyctl.yaml").packages == ("a",)


def test_no_changed_file_selects_nothing_and_is_not_verified() -> None:
    found = auto(SHOP)
    assert (found.packages, found.steps, found.repo_wide) == ((), (), False)
    assert found.unverified is Unverified.NO_CHANGES
    assert found.coverage == "partial"
    assert (found.uncovered, found.uncovered_repo_wide) == ((), False)


def test_no_changes_is_not_coverage_all_even_with_nothing_to_cover() -> None:
    found = auto(declared(full=STEPS))
    assert (found.unverified, found.coverage) == (Unverified.NO_CHANGES, "partial")


def test_scope_all_ignores_the_changes() -> None:
    for changed in ((), ("docs/a",)):
        found = auto(SHOP, *changed, scope=("all",))
        assert found.packages == EVERY
        assert found.repo_wide
        assert (found.unverified, found.coverage) == (None, "all")
        assert (found.uncovered, found.uncovered_repo_wide) == ((), False)


def test_named_packages_are_exactly_those_and_the_rest_is_reported() -> None:
    found = auto(SHOP, "libs/core/x", scope=("web", "core", "web"))
    assert found.requested == ("web", "core")
    assert found.packages == ("core", "web")  # indirect dependency through unselected api
    assert not found.repo_wide
    assert [s.package for s in found.steps] == ["core", "web"]
    assert found.uncovered == ("api", "cli")
    assert found.uncovered_repo_wide
    assert found.coverage == "partial"


def test_a_scope_that_leaves_out_a_changed_package_reports_it() -> None:
    assert auto(SHOP, "docs/a", scope=("web",)).uncovered == ("docs",)


def test_an_unmatched_file_leaves_every_unnamed_package_uncovered() -> None:
    found = auto(SHOP, "Makefile", scope=("docs",))
    assert found.uncovered == ("core", "api", "cli", "web")
    assert found.uncovered_repo_wide


def test_named_packages_run_without_changes() -> None:
    found = auto(SHOP, scope=("docs",))
    assert found.packages == ("docs",)
    assert found.unverified is None
    assert (found.uncovered, found.uncovered_repo_wide) == ((), False)


def test_naming_every_package_without_repo_wide_steps_is_full_coverage() -> None:
    declaration = declared({"a": package("a"), "b": package("b")})
    found = auto(declaration, "Makefile", scope=("a", "b"))
    assert found.coverage == "all"
    assert (found.uncovered, found.uncovered_repo_wide) == ((), False)


def test_an_unrun_empty_repo_wide_list_is_still_reported() -> None:
    found = auto(declared({"a": package("a")}, lite=[]), "a/x", scope=("a",))
    assert found.coverage == "partial"
    assert found.uncovered_repo_wide


@pytest.mark.parametrize(
    "scope",
    [
        ("nope",),
        ("web", "nope"),
        ("Web",),
        ("",),
        ("apps/web",),
        ("web; rm -rf x",),
        ("x" * 100_000,),
        ("\udcff",),
    ],
)
def test_an_unknown_package_is_a_usage_error(scope: tuple[str, ...]) -> None:
    with pytest.raises(VerifyctlError) as caught:
        auto(SHOP, "docs/a", scope=scope)
    assert caught.value.code is ErrorCode.USAGE
    assert len(caught.value.message) < 300


def test_any_name_is_unknown_without_packages() -> None:
    with pytest.raises(VerifyctlError):
        auto(declared(lite=STEPS), "x", scope=("a",))


@pytest.mark.parametrize("scope", [("auto", "all"), ("all", "web"), ("web", "auto")])
def test_auto_and_all_are_not_mixed(scope: tuple[str, ...]) -> None:
    with pytest.raises(VerifyctlError) as caught:
        auto(SHOP, "docs/a", scope=scope)
    assert caught.value.code is ErrorCode.USAGE


def test_no_scope_is_auto_and_a_repeat_counts_once() -> None:
    assert auto(SHOP, "docs/a", scope=()).requested == ("auto",)
    assert auto(SHOP, "docs/a", scope=("all", "all")).requested == ("all",)


def test_cycles_do_not_loop_and_run_by_name_after_their_dependencies() -> None:
    declaration = declared(
        {
            "z": package("z", on=("y", "base")),
            "y": package("y", on=("z",)),
            "self": package("self", on=("self",)),
            "top": package("top", on=("y",)),
            "base": package("base"),
            "aaa": package("aaa", on=("top",)),
        }
    )
    assert auto(declaration, "y/x").packages == ("y", "z", "top", "aaa")
    assert auto(declaration, "self/x").packages == ("self",)
    assert auto(declaration, "x").packages == ("base", "self", "y", "z", "top", "aaa")
    assert auto(declaration, "x", scope=("aaa", "z")).packages == ("z", "aaa")


def test_a_cycle_runs_together_and_takes_its_place_by_its_first_name() -> None:
    declaration = declared(
        {"m": package("m"), "z": package("z", on=("a",)), "a": package("a", on=("z",))}
    )
    assert auto(declaration, "x").packages == ("a", "z", "m")


def test_unrelated_packages_are_by_name_whatever_unselected_ones_they_need() -> None:
    declaration = declared({"b": package("b"), "a": package("a", on=("zz",)), "zz": package("zz")})
    assert auto(declaration, "x", scope=("b", "a")).packages == ("a", "b")


def test_a_long_dependency_chain() -> None:
    names = [f"p{n:04}" for n in range(1500)]
    packages = {name: package(name, on=tuple(names[i + 1 : i + 2])) for i, name in enumerate(names)}
    found = auto(declared(packages), f"{names[-1]}/x")
    assert found.packages == tuple(reversed(names))


def test_a_selected_package_without_the_tier() -> None:
    declaration = declared(
        {
            "a": package("a", full=STEPS),
            "b": package("b", on=("a",)),
            "c": package("c", on=("b",), full=STEPS),
        },
        lite=STEPS,
    )
    found = auto(declaration, "a/x")
    assert found.unverified is Unverified.TIER_MISSING
    assert found.missing == ("a", "c")
    assert [s.package for s in found.steps] == [None, "b"]  # the declared ones still run
    assert found.coverage == "partial"
    assert auto(declaration, "c/x").unverified is Unverified.TIER_MISSING
    assert auto(declaration, "a/x", scope=("b",)).unverified is None


def full(declaration: Declaration, *changed: str, scope: tuple[str, ...] = ("auto",)) -> Selection:
    return select(declaration, "full", [c.encode() for c in changed], scope, frozenset())


def argv(found: Selection) -> list[tuple[str | None, str]]:
    return [(s.package, s.step.run[0]) for s in found.steps]


def test_the_full_tier_takes_the_full_steps_repo_wide_and_per_package() -> None:
    declaration = declared(
        {"a": package("a", lite=[{"run": ["a-lite"]}], full=[{"run": ["a-full"]}])},
        lite=[{"run": ["top-lite"]}],
        full=[{"run": ["top-full"]}],
    )
    found = full(declaration, "a/x")
    assert argv(found) == [(None, "top-full"), ("a", "a-full")]
    assert (found.unverified, found.coverage, found.missing) == (None, "all", ())
    assert argv(full(declaration, "a/x", scope=("a",))) == [("a", "a-full")]
    assert full(declaration, "a/x", scope=("a",)).uncovered_repo_wide


def test_a_package_with_lite_and_no_full_is_missing_the_full_tier() -> None:
    declaration = declared(
        {"a": package("a", full=[{"run": ["a-full"]}]), "b": package("b", lite=STEPS)},
        full=[{"run": ["top-full"]}],
    )
    found = full(declaration, "x")
    assert argv(found) == [(None, "top-full"), ("a", "a-full")]
    assert (found.unverified, found.missing) == (Unverified.TIER_MISSING, ("b",))
    assert found.coverage == "partial"


def test_an_unselected_package_without_the_tier_is_partial_coverage_only() -> None:
    declaration = declared({"a": package("a"), "b": package("b", full=STEPS)}, lite=STEPS)
    found = auto(declaration, "a/x")
    assert (found.unverified, found.coverage, found.missing) == (None, "partial", ())


@pytest.mark.parametrize(
    "declaration",
    [declared(full=STEPS), declared({}), declared({}, full=STEPS)],
)
def test_nothing_selected_declares_the_tier(declaration: Declaration) -> None:
    found = auto(declaration, "x")
    assert (found.unverified, found.missing) == (Unverified.TIER_MISSING, ())
    assert found.coverage == "partial"


@pytest.mark.parametrize(
    "declaration",
    [
        declared(lite=[]),
        declared({"a": package("a", lite=[])}),
        declared({"a": package("a", lite=[])}, lite=[]),
    ],
)
def test_only_empty_lists_is_no_steps(declaration: Declaration) -> None:
    found = auto(declaration, "a/x")
    assert (found.unverified, found.steps) == (Unverified.NO_STEPS, ())


def test_an_empty_package_list_passes_beside_repo_wide_steps() -> None:
    found = auto(declared({"a": package("a", lite=[])}, lite=STEPS), "a/x")
    assert found.unverified is None
    assert len(found.steps) == 1


def test_the_repo_wide_list_is_optional_beside_packages() -> None:
    assert auto(declared({"a": package("a")}), "a/x").unverified is None


@pytest.mark.parametrize("scope", [("auto",), ("all",), ("docs",)], ids=["auto", "all", "named"])
def test_the_scope_matches_the_schema(scope: tuple[str, ...]) -> None:
    resources = [Resource.from_contents(schema_util.load(n)) for n in schema_util.names()]
    validator = Draft202012Validator(
        {"$ref": "verifyctl/defs.json#/$defs/scope"}, registry=resources @ Registry()
    )
    validator.validate(auto(SHOP, "Makefile", scope=scope).scope_json())


# The paths ``changes.detect`` really gives.


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = make_repo(tmp_path / "repo")
    for name in ("apps/web/a", "apps/cli/b", "docs/c", "libs/core/d", ".verifyctl.yaml", "root"):
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(f"{name}\n" * 5)
    commit_all(path)
    return path


def chosen(repo: Path, base: str = "HEAD") -> tuple[str, ...]:
    return select(SHOP, "lite", detect(repo, base).paths, ("auto",), frozenset()).packages


def test_a_rename_across_packages_selects_both(repo: Path) -> None:
    git(repo, "mv", "apps/web/a", "docs/a")
    assert chosen(repo) == ("docs", "web")
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    commit_all(repo)
    assert chosen(repo, base) == ("docs", "web")


def test_a_move_out_of_every_package_selects_everything(repo: Path) -> None:
    git(repo, "mv", "docs/c", "c")
    assert chosen(repo) == EVERY


@pytest.mark.parametrize("staged", [False, True])
def test_a_delete_selects_its_package(repo: Path, staged: bool) -> None:
    (repo / "libs/core/d").unlink()
    if staged:
        git(repo, "add", "-A")
    assert chosen(repo) == ("core", "api", "cli", "web")


@pytest.mark.parametrize("name", [".verifyctl.yaml", "root"])
def test_the_declaration_and_root_files_select_everything(repo: Path, name: str) -> None:
    (repo / name).write_text("changed\n")
    assert chosen(repo) == EVERY


# --- globs (#77) ---


def gpackage(*globs: str, paths: tuple[str, ...] = (), on: tuple[str, ...] = ()) -> dict[str, Any]:
    data: dict[str, Any] = {"globs": list(globs), "depends_on": list(on), "lite": STEPS}
    if paths:
        data["paths"] = list(paths)
    return data


def gauto(
    declaration: Declaration,
    *changed: str | bytes,
    scope: tuple[str, ...] = ("auto",),
    entries: tuple[str, ...] = (),
) -> Selection:
    """Like ``auto``, but the changed paths are regular files unless listed in ``entries``."""
    paths = [c if isinstance(c, bytes) else c.encode() for c in changed]
    return select(declaration, "lite", paths, scope, [e.encode() for e in entries])


PLUGINS = declared(
    {
        "plug": gpackage("plugins/*/src"),
        "tests": gpackage("**/tests"),
        "app": gpackage("app/*.py", paths=("app/legacy",), on=("plug",)),
        "star": package("libs/*"),  # `paths`: a * is a literal
    }
)


def test_a_package_with_globs_is_selected_by_a_matching_file() -> None:
    assert gauto(PLUGINS, "plugins/a/src/main.c").packages == ("plug", "app")


def test_globs_use_the_prefix_rule_through_an_ancestor() -> None:
    assert gauto(PLUGINS, "x/y/tests/z/q.py").packages == ("tests",)


def test_a_file_a_glob_does_not_match_selects_everything() -> None:
    assert set(gauto(PLUGINS, "plugins/a/lib/x.c").packages) == {"plug", "tests", "app", "star"}


def test_a_star_in_paths_stays_literal() -> None:
    assert gauto(PLUGINS, "libs/*/x").packages == ("star",)
    assert set(gauto(PLUGINS, "libs/core/x").packages) == {"plug", "tests", "app", "star"}


def test_a_package_matches_by_either_paths_or_globs() -> None:
    assert gauto(PLUGINS, "app/legacy/x.txt").packages == ("app",)
    assert gauto(PLUGINS, "app/main.py").packages == ("app",)


def test_dependents_of_a_glob_matched_package_are_selected() -> None:
    declaration = declared(
        {"base": gpackage("mods/*/lib"), "top": package("top", on=("base",)), "z": package("z")}
    )
    assert gauto(declaration, "mods/a/lib/x").packages == ("base", "top")


def test_globs_are_matched_as_bytes() -> None:
    declaration = declared({"u": gpackage("d*/x"), "o": package("o")})
    assert gauto(declaration, "d\u00e9/x/1").packages == ("u",)
    assert gauto(declaration, b"d\xff\xfe/x/1").packages == ("u",)
    assert gauto(declaration, "caf\u00e9/x").packages == ("o", "u")  # unmatched: everything


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("vendor/sub", ("b", "up")),  # a glob could match below it: selected, no unmatched file
        ("vendor/sub/", ("b", "up")),
        ("vendor", ("b", "up")),
        ("other/sub", ("a", "b", "up")),  # nothing below it: an unmatched entry selects everything
    ],
)
def test_a_glob_that_could_match_below_an_entry_selects_its_package(
    entry: str, expected: tuple[str, ...]
) -> None:
    declaration = declared(
        {
            "a": gpackage("a/*"),
            "b": gpackage("vendor/*/src"),
            "up": gpackage("vendor/**", on=()),
        }
    )
    assert gauto(declaration, entry, entries=(entry,)).packages == expected


def test_a_glob_below_an_entry_does_not_own_it() -> None:
    declaration = declared({"b": gpackage("vendor/*/src"), "c": package("c")})
    # b is below the entry but does not own it: nothing owns it, so everything is selected.
    assert gauto(declaration, "vendor/sub", entries=("vendor/sub",)).packages == ("b", "c")


def test_a_symlink_entry_the_glob_matches_itself_is_owned() -> None:
    declaration = declared({"v": gpackage("vendor/**"), "c": package("c")})
    assert gauto(declaration, "vendor/link", entries=("vendor/link",)).packages == ("v",)


def test_a_regular_file_is_not_an_entry_for_a_leading_double_star() -> None:
    # `**/tests` could match below any name, so below-ness is for symlinks and submodules only.
    found = gauto(PLUGINS, "plugins/a/src/main.c")
    assert found.packages == ("plug", "app")
    assert gauto(PLUGINS, "tools/x", entries=("tools/x",)).packages == (
        "plug",
        "app",
        "star",
        "tests",
    )  # tools/x is unowned either way


def test_a_submodule_makes_a_leading_double_star_package_matched() -> None:
    declaration = declared({"t": gpackage("**/tests"), "o": package("vendor")})
    assert gauto(declaration, "vendor/sub", entries=("vendor/sub",)).packages == ("o", "t")
    assert gauto(declaration, "vendor/sub").packages == ("o",)


def test_the_declaration_file_selects_everything_even_if_a_glob_matches_it() -> None:
    declaration = declared({"dots": gpackage(".verifyctl.*"), "c": package("c")})
    assert gauto(declaration, ".verifyctl.yaml").packages == ("c", "dots")
    assert gauto(declaration, ".VERIFYCTL.YAML").packages == ("c", "dots")


def test_hostile_changed_paths_are_matched_as_text() -> None:
    declaration = declared({"g": gpackage("a/*/b"), "c": package("c")})
    for path in (b"a/\xe2\x80\xae/b/x", b"a/\x1b[2J/b", b"a/\n/b", b"a/" + b"\xff" * 300 + b"/b"):
        assert gauto(declaration, path).packages == ("g",)


def test_many_changed_files_and_many_globs() -> None:
    declaration = declared(
        {f"p{n}": gpackage(*[f"d{n}/{i}/*/x" for i in range(32)]) for n in range(8)}
    )
    paths = [f"d3/{i % 32}/m{i}/x/y" for i in range(3000)]
    assert gauto(declaration, *paths).packages == ("p3",)


def test_selection_does_not_use_the_file_system(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("the file system was used")

    with monkeypatch.context() as patched:
        for name in ("stat", "lstat", "scandir", "listdir", "readlink"):
            patched.setattr(os, name, refuse)
        assert gauto(PLUGINS, "plugins/a/src/m.c", "vendor/link").packages


# The dry run's `selection`.


def why(
    selection: Selection,
) -> dict[str, tuple[bool, str | None, int, tuple[tuple[str, int], ...]]]:
    return {d.package: (d.selected, d.reason, d.matched_count, d.globs) for d in selection.details}


def test_the_details_follow_the_serial_order_of_the_whole_declaration() -> None:
    found = gauto(PLUGINS, "plugins/a/src/main.c")
    assert [d.package for d in found.details] == ["plug", "app", "star", "tests"]


def test_the_details_say_why_and_count() -> None:
    found = gauto(PLUGINS, "plugins/a/src/main.c", "plugins/b/src/x/y.c", "plugins/a/tests/t.c")
    assert why(found) == {
        "plug": (True, "matched", 2, (("plugins/*/src", 2),)),
        "tests": (True, "matched", 1, (("**/tests", 1),)),
        "app": (True, "dependent", 0, (("app/*.py", 0),)),
        "star": (False, None, 0, ()),
    }


def test_an_unmatched_file_marks_the_unmatched_packages() -> None:
    found = gauto(PLUGINS, "plugins/a/src/main.c", "zzz")
    assert why(found) == {
        "plug": (True, "matched", 1, (("plugins/*/src", 1),)),
        "tests": (True, "unmatched_file", 0, (("**/tests", 0),)),
        "app": (True, "unmatched_file", 0, (("app/*.py", 0),)),
        "star": (True, "unmatched_file", 0, ()),
    }


def test_named_and_all_reasons() -> None:
    assert [d.reason for d in gauto(PLUGINS, "q", scope=("all",)).details] == ["all"] * 4
    named = gauto(PLUGINS, "plugins/a/src/m.c", scope=("star", "app"))
    assert why(named)["star"][:2] == (True, "named")
    assert why(named)["plug"][:2] == (False, None)
    assert why(named)["plug"][2] == 1  # the count is of the changed files, selected or not


def test_no_changes_selects_nothing_with_zero_counts() -> None:
    found = gauto(PLUGINS)
    assert all(d == (False, None, 0) for d in (v[:3] for v in why(found).values()))


def test_glob_counts_are_sorted_by_bytes_and_count_each_file_once_per_glob() -> None:
    declaration = declared({"g": gpackage("z/*", "a/*", "\u00e9/*", "a/b/*", "z/*")})
    found = gauto(declaration, "a/b/c", "a/x", "z/1", "\u00e9/q")
    assert found.details[0].globs == (
        ("a/*", 2),
        ("a/b/*", 1),
        ("z/*", 1),
        ("z/*", 1),
        ("\u00e9/*", 1),
    )
    assert found.details[0].matched_count == 4  # a file counts once for the package


def test_a_package_selected_only_below_an_entry_owns_no_file() -> None:
    declaration = declared({"b": gpackage("vendor/*/src"), "up": gpackage("vendor/**")})
    found = select(declaration, "lite", [b"vendor/sub"], (), frozenset({b"vendor/sub"}))
    by_name = {d.package: d for d in found.details}
    # b is selected through a glob that could match below the entry; that raises no count.
    assert (by_name["b"].selected, by_name["b"].reason, by_name["b"].matched_count) == (
        True,
        "matched",
        0,
    )
    assert by_name["b"].globs == (("vendor/*/src", 0),)
    assert by_name["up"].matched_count == 1


def test_entries_has_no_default() -> None:
    with pytest.raises(TypeError):
        select(PLUGINS, "lite", [b"x"], ())  # type: ignore[call-arg]


def test_a_real_run_stops_at_the_first_path_that_selects_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from verifyctl import globs

    calls = 0
    real = globs.matches

    def counting(pattern: str, path: bytes) -> bool:
        nonlocal calls
        calls += 1
        return real(pattern, path)

    monkeypatch.setattr(globs, "matches", counting)
    declaration = declared({"a": gpackage("a/*"), "b": gpackage("**/tests")})
    paths = [b"unowned/%d" % n for n in range(50000)]
    found = select(declaration, "lite", paths, (), frozenset(), detail=False)
    assert set(found.packages) == {"a", "b"} and found.details == ()
    assert calls <= 2  # one path was looked at (only the `**` glob is tried: first component)


def test_the_selection_of_many_unowned_paths_is_fast_in_either_mode() -> None:
    import time

    packages = {f"p{n}": gpackage(f"d{n}/*/x", paths=(f"q{n}",)) for n in range(100)}
    declaration = declared(packages)
    paths = [b"unowned/%d" % n for n in range(50000)]
    for detail in (False, True):
        start = time.monotonic()
        found = select(declaration, "lite", paths, (), frozenset(), detail=detail)
        assert len(found.packages) == 100
        assert time.monotonic() - start < 5  # generous: it was 6.9 s and linear in packages
