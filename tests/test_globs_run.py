"""``globs`` through the command line, on real repositories (interface.md, Globs; #77)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import schema_util
from tests.git_util import commit_all
from tests.run_util import project, verify
from verifyctl import cli

DECLARATION = """\
version: 1
lite:
  - {name: top, run: ['true']}
packages:
  plug:
    globs: ["plugins/*/src", "plugins/*/include"]
    lite: [{name: plug, run: ['true']}]
  app:
    paths: [app]
    globs: ["app-*"]
    depends_on: [plug]
    lite: [{name: app, run: ['true']}]
  docs:
    paths: [docs]
    lite: [{name: docs, run: ['true']}]
"""
FILES = {
    "plugins/a/src/m.c": "x\n",
    "plugins/b/include/h.h": "x\n",
    "app/x": "x\n",
    "docs/d.md": "x\n",
}


def dry(capsys: pytest.CaptureFixture[str], *argv: str) -> dict:
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", *argv)
    return document


def test_the_dry_run_selection_says_why_and_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION, files=FILES)
    (repo / "plugins/a/src/m.c").write_text("changed\n")
    (repo / "plugins/b/include/h.h").write_text("changed\n")
    document = dry(capsys)
    assert document["packages"] == ["plug", "app"]
    assert document["selection"] == [
        {"package": "docs", "selected": False, "reason": None, "matched_count": 0},
        {
            "package": "plug",
            "selected": True,
            "reason": "matched",
            "matched_count": 2,
            "globs": [
                {"glob": "plugins/*/include", "count": 1},
                {"glob": "plugins/*/src", "count": 1},
            ],
        },
        {
            "package": "app",
            "selected": True,
            "reason": "dependent",
            "matched_count": 0,
            "globs": [{"glob": "app-*", "count": 0}],
        },
]


def test_an_unmatched_file_is_why_everything_is_selected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION, files=FILES)
    (repo / "plugins/a/lib").mkdir()
    (repo / "plugins/a/lib/z.c").write_text("x")
    reasons = {s["package"]: s["reason"] for s in dry(capsys)["selection"]}
    assert reasons == {"plug": "unmatched_file", "app": "unmatched_file", "docs": "unmatched_file"}


def test_named_and_all_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, DECLARATION, files=FILES)
    named = dry(capsys, "--scope", "docs")["selection"]
    assert [(s["package"], s["reason"]) for s in named] == [
        ("docs", "named"),
        ("plug", None),
        ("app", None),
    ]
    everything = dry(capsys, "--scope", "all")["selection"]
    assert {s["reason"] for s in everything} == {"all"}


def test_a_declaration_without_packages_has_an_empty_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, "version: 1\nlite: [{run: ['true']}]\n")
    assert dry(capsys, "--scope", "all")["selection"] == []


def test_not_declared_has_an_empty_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=None)
    assert document["selection"] == []


def test_hostile_globs_and_paths_are_cleaned_in_the_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        'version: 1\npackages:\n  p:\n    globs: ["a/\\u202e\\u200b*", "\\u00e9/*"]\n'
        "    lite: [{run: ['true']}]\n"
    )
    repo = project(tmp_path, monkeypatch, text, files={"a/x": "1"})
    (repo / "a" / "\u202e\u200bz").write_text("c")  # bidi in the changed path
    document = dry(capsys)
    shown = document["selection"][0]
    assert shown["reason"] == "matched"
    assert [g["glob"] for g in shown["globs"]] == ["a/\ufffd\ufffd*", "\u00e9/*"]
    assert [g["count"] for g in shown["globs"]] == [1, 0]
    assert all("\u202e" not in g["glob"] for g in shown["globs"])
    assert document["changed_files"] == ["a/\ufffd\ufffdz"]


@pytest.mark.parametrize(
    "glob",
    ["*", "**", "*/**", "a?b", "a[1]", "a{b,c}", "a\\\\b", "!a", "/a", "a/../b", "a/.git", "a**"],
)
def test_a_bad_glob_is_an_invalid_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], glob: str
) -> None:
    text = (
        f"version: 1\npackages:\n  p:\n    globs: [{json.dumps(glob)}]\n"
        "    lite: [{run: ['true']}]\n"
    )
    project(tmp_path, monkeypatch, text)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=None)
    assert document["error"]["code"] == "invalid_declaration"
    assert "packages.p.globs.0" in document["error"]["message"]


def test_a_package_with_neither_paths_nor_globs_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\npackages:\n  p:\n    lite: [{run: ['true']}]\n"
    project(tmp_path, monkeypatch, text)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=None)
    assert document["error"]["code"] == "invalid_declaration"


def test_show_declaration_prints_globs_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, DECLARATION, files=FILES)
    capsys.readouterr()
    assert cli.main(["--json", "show-declaration"]) == 0
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/show-declaration", document)
    packages = document["declaration"]["packages"]
    assert "paths" not in packages["plug"]
    assert packages["plug"]["globs"] == ["plugins/*/src", "plugins/*/include"]
    assert packages["app"]["paths"] == ["app"] and packages["app"]["globs"] == ["app-*"]
    assert "globs" not in packages["docs"]
    assert cli.main(["show-declaration"]) == 0
    assert 'package plug: globs ["plugins/*/src", "plugins/*/include"]' in capsys.readouterr().out


def test_validate_accepts_a_package_of_globs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, DECLARATION, files=FILES)
    capsys.readouterr()
    assert cli.main(["--json", "validate"]) == 0
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/validate", document)
    assert document["valid"] is True
    assert not [w for w in document["warnings"] if w["code"] == "path_missing"]  # no paths to miss


def test_a_symlink_selects_a_package_with_a_glob_that_could_match_below_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\npackages:\n"
        "  v: {globs: ['vendor/*/src'], lite: [{run: ['true']}]}\n"
        "  w: {paths: [vendor], lite: [{run: ['true']}]}\n"
        "  o: {paths: [other], lite: [{run: ['true']}]}\n"
    )
    repo = project(tmp_path, monkeypatch, text, files={"vendor/keep": "1", "other/x": "1"})
    (repo / "vendor" / "link").symlink_to(tmp_path)  # untracked: told by an lstat
    document = dry(capsys)
    assert document["packages"] == ["v", "w"]
    shown = {s["package"]: (s["reason"], s["matched_count"]) for s in document["selection"]}
    assert shown == {"v": ("matched", 0), "w": ("matched", 1), "o": (None, 0)}
    # A regular file of the same name selects only the package that owns it.
    (repo / "vendor" / "link").unlink()
    (repo / "vendor" / "link").write_text("file")
    assert dry(capsys)["packages"] == ["w"]


def test_a_file_name_that_is_not_utf8_is_matched_by_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    text = "version: 1\npackages:\n  p: {globs: ['d/*/x'], lite: [{run: ['true']}]}\n"
    repo = project(tmp_path, monkeypatch, text)
    os.makedirs(os.path.join(os.fsencode(repo), b"d", b"\xff\xfe"))
    with open(os.path.join(os.fsencode(repo), b"d", b"\xff\xfe", b"x"), "wb") as handle:
        handle.write(b"x")
    document = dry(capsys)
    assert document["packages"] == ["p"]
    assert document["selection"][0]["globs"] == [{"glob": "d/*/x", "count": 1}]
