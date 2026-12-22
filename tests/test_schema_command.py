"""``verifyctl schema``: the schemas of the installed version, and the wheel that carries them."""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
from hatchling.build import build_wheel

from tests import schema_util
from verifyctl import __version__, cli, schemadoc
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.output import SCHEMA_VERSION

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
    # A file only the packaged copy has: the checkout at ROOT must not be what is read.
    (packaged / "schemas" / "zzz.json").write_text('{"packaged": true}\n')
    monkeypatch.setattr(
        schemadoc.resources, "files", lambda package: packaged
    )  # as an installed package resolves
    assert schemadoc._root() == packaged / "schemas"
    assert schemadoc.names() == sorted([*schema_util.names(), "zzz"])
    assert json.loads(schemadoc.read("zzz")) == {"packaged": True}
    assert json.loads(schemadoc.read("cli/run")) == schema_util.load("cli/run")


def _no_package(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(schemadoc.resources, "files", lambda package: tmp_path / "absent")


def test_a_symlink_never_lists_or_reads_outside_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.json").write_text("{}")
    root = tmp_path / "pkg" / "schemas"
    root.mkdir(parents=True)
    (root / "ok.json").write_text("{}")
    (root / "dir").symlink_to(outside, target_is_directory=True)
    (root / "file.json").symlink_to(outside / "secret.json")
    monkeypatch.setattr(schemadoc.resources, "files", lambda package: tmp_path / "pkg")
    assert schemadoc.names() == ["ok"]
    with pytest.raises(VerifyctlError) as caught:
        schemadoc.read("dir/secret")
    assert caught.value.code is ErrorCode.USAGE


def test_a_stray_schemas_directory_is_not_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a packaged copy, ``schemas/`` two levels above the module counts only beside a
    ``pyproject.toml``: an installation lacking its schemas is an internal error."""
    site = tmp_path / "lib" / "site-packages"
    (site / "verifyctl").mkdir(parents=True)
    (tmp_path / "lib" / "schemas").mkdir()  # a stray directory
    _no_package(monkeypatch, tmp_path)
    monkeypatch.setattr(schemadoc, "__file__", str(site / "verifyctl" / "schemadoc.py"))
    with pytest.raises(VerifyctlError) as caught:
        schemadoc.names()
    assert caught.value.code is ErrorCode.INTERNAL
    assert "lacks its schemas" in caught.value.message
    (tmp_path / "lib" / "pyproject.toml").write_text("")  # now it is a source checkout
    assert schemadoc.names() == []


def test_an_unparseable_schema_file_is_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "pkg" / "schemas"
    root.mkdir(parents=True)
    (root / "broken.json").write_text("{not json")
    monkeypatch.setattr(schemadoc.resources, "files", lambda package: tmp_path / "pkg")
    document, _ = verify(capsys, "schema", "broken", code=1)
    assert document["error"]["code"] == "internal"
    assert document["error"]["message"] == "schema 'broken' is not valid JSON"


def _versions(node: Any) -> list[Any]:
    if isinstance(node, dict):
        own = (
            [node["properties"]["schema_version"]["const"]]
            if (
                isinstance(node.get("properties"), dict)
                and isinstance(node["properties"].get("schema_version"), dict)
                and "const" in node["properties"]["schema_version"]
            )
            else []
        )
        return own + [v for child in node.values() for v in _versions(child)]
    if isinstance(node, list):
        return [v for child in node for v in _versions(child)]
    return []


def test_every_schema_version_const_is_the_one_constant() -> None:
    found = {name: _versions(schema_util.load(name)) for name in schema_util.names()}
    assert any(found.values())
    for name, versions in found.items():
        assert all(v == SCHEMA_VERSION for v in versions), name


def _caller() -> Any:
    spec = importlib.util.spec_from_file_location("caller", ROOT / "examples/caller/caller.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["caller"] = module
    spec.loader.exec_module(module)
    return module


def test_the_example_caller_tells_an_error_envelope_from_a_result(
    capsys: pytest.CaptureFixture[str],
) -> None:
    caller = _caller()
    assert cli.main(["--json", "schema", "nope"]) == 2
    envelope = json.loads(capsys.readouterr().out)
    assert caller.is_error_envelope(envelope)
    assert not caller.is_error_envelope({"schema_version": 1, "result": "pass"})
    assert caller.Caller.schema_for(None, "schema", envelope) == "cli/error"
    assert caller.Caller.schema_for(None, "run", {"schema_version": 1, "dry_run": True}) == (
        "cli/run-dry-run"
    )


def test_the_example_caller_reports_a_verifyctl_that_cannot_list_schemas(tmp_path: Path) -> None:
    caller = _caller()
    for exe in (str(tmp_path / "missing"), "false"):
        with pytest.raises(caller.SchemasUnreadable):
            caller.schemas_of_installed(exe)
