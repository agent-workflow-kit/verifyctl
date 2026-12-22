"""``verifyctl schema``: the schemas of the installed version, and the wheel that carries them."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from hatchling.build import build_wheel

from tests import schema_util
from verifyctl import __version__, cli, schemadoc

ROOT = Path(__file__).resolve().parent.parent


def verify(
    capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0
) -> tuple[dict[str, Any], str]:
    """``verifyctl --json <argv>``: the one JSON line, checked against its schema, and stderr."""
    capsys.readouterr()
    assert cli.main(["--json", *argv]) == code
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1
    document = json.loads(captured.out)
    schema_util.assert_valid("cli/error" if code else "cli/schema-list", document)
    return document, captured.err


def test_list_names_every_schema_of_the_repository(capsys: pytest.CaptureFixture[str]) -> None:
    document, _ = verify(capsys, "schema", "--list")
    schema_util.assert_valid("cli/schema-list", document)
    assert document["schemas"] == schema_util.names()
    assert document["verifyctl_version"] == __version__
    assert "cli/run" in document["schemas"] and "defs" in document["schemas"]


@pytest.mark.parametrize("name", schema_util.names())
def test_a_named_schema_is_the_repository_file(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--json", "schema", name]) == 0
    assert json.loads(capsys.readouterr().out) == schema_util.load(name)
    assert cli.main(["schema", name]) == 0
    assert json.loads(capsys.readouterr().out) == schema_util.load(name)


def test_list_without_json_prints_one_name_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["schema", "--list"]) == 0
    assert capsys.readouterr().out.split() == schema_util.names()


@pytest.mark.parametrize(
    "argv",
    [
        ["schema"],
        ["schema", "--list", "cli/run"],
        ["schema", "nope"],
        ["schema", "cli/run.json"],
        ["schema", "../pyproject"],
        ["schema", "cli/../defs"],
        ["schema", "/etc/passwd"],
        ["schema", ""],
        ["schema", "cli"],
        ["schema", "a", "b"],
    ],
)
def test_a_bad_request_is_a_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    document, _ = verify(capsys, *argv, code=2)
    assert document["error"]["code"] == "usage"


def test_schema_needs_no_working_tree_or_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # not a repository
    assert cli.main(["--json", "schema", "cli/last"]) == 0
    assert json.loads(capsys.readouterr().out)["$id"] == "verifyctl/cli/last.json"


def test_the_help_of_schema_is_shown(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["schema", "--help"]) == 0
    assert "--list" in capsys.readouterr().out


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("wheel")
    mp = pytest.MonkeyPatch()
    mp.chdir(ROOT)
    try:
        return out / build_wheel(str(out))
    finally:
        mp.undo()


def test_the_built_wheel_holds_the_repository_schemas_byte_for_byte(wheel: Path) -> None:
    repo = {
        p.relative_to(ROOT / "schemas").as_posix(): p.read_bytes()
        for p in (ROOT / "schemas").rglob("*")
        if p.is_file()
    }
    assert "cli/run.json" in repo
    with zipfile.ZipFile(wheel) as archive:
        packaged = {
            n.removeprefix("verifyctl/schemas/"): archive.read(n)
            for n in archive.namelist()
            if n.startswith("verifyctl/schemas/") and not n.endswith("/")
        }
    assert packaged == repo


def test_the_installed_copy_is_the_one_read(
    wheel: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(tmp_path)
    packaged = tmp_path / "verifyctl"
    assert (packaged / "schemas" / "cli" / "run.json").is_file()
    monkeypatch.setattr(
        schemadoc.resources, "files", lambda package: packaged
    )  # as an installed package resolves
    assert schemadoc.names() == schema_util.names()
    assert json.loads(schemadoc.read("cli/run")) == schema_util.load("cli/run")
