"""``validate`` and ``show-declaration``, through the command line, on real repositories."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import golden, schema_util
from tests.git_util import commit_all, git, make_repo
from verifyctl import cli

ID = "github.com/example/shop"
FILE = "version: 1\nlite:\n  - run: [make, lint]\nfull: []\n"
MINE = {"version": 1, "lite": [{"run": ["make", "mine"]}], "full": []}
ENABLED = {ID: {"enabled": True}}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = make_repo(tmp_path / "shop")
    git(path, "remote", "add", "origin", f"https://{ID}.git")
    monkeypatch.chdir(path)
    return path


def configure(repos: dict | None = None, **other: Any) -> Path:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"repos": repos or {}, **other}), encoding="utf-8")
    return path


def put(root: Path, text: str = FILE) -> None:
    (root / ".verifyctl.yaml").write_text(text, encoding="utf-8")


def out_of(capsys: pytest.CaptureFixture[str], schema: str, *argv: str, code: int = 0) -> Any:
    capsys.readouterr()
    assert cli.main([*argv, "--json"]) == code
    out = capsys.readouterr().out
    assert out.endswith("\n") and out.count("\n") == 1
    document = json.loads(out)
    schema_util.assert_valid(schema, document)
    return document


def validate(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    return out_of(capsys, "cli/validate", "validate", *argv)


def codes(document: dict[str, Any]) -> list[str]:
    return [w["code"] for w in document["warnings"]]


def message(document: dict[str, Any], code: str) -> str:
    return " | ".join(w["message"] for w in document["warnings"] if w["code"] == code)


def refused(capsys: pytest.CaptureFixture[str], command: str, code: str, exit_code: int = 2) -> str:
    error = out_of(capsys, "cli/error", command, code=exit_code)["error"]
    assert error["code"] == code
    return error["message"]


def show(capsys: pytest.CaptureFixture[str], code: int = 0, *argv: str) -> dict[str, Any]:
    return out_of(capsys, "cli/show-declaration", "show-declaration", *argv, code=code)


# --- validate ---


def test_an_enabled_committed_file_is_valid(repo: Path, capsys) -> None:
    put(repo)
    configure(ENABLED)
    assert validate(capsys) == {
        "schema_version": 1,
        "valid": True,
        "repo": ID,
        "source": "committed",
        "warnings": [],
    }


def test_validate_outside_a_tree_checks_only_the_config(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    configure({"local/x": {"clone": "/nonexistent"}})
    document = validate(capsys)
    assert (document["repo"], document["source"], document["warnings"]) == (None, "none", [])
    assert validate(capsys, "--tree", str(tmp_path))["source"] == "none"


def test_a_bare_repository_is_not_a_working_tree(tmp_path: Path, capsys, monkeypatch) -> None:
    git(tmp_path, "init", "-q", "--bare", "bare")
    monkeypatch.chdir(tmp_path / "bare")
    assert validate(capsys)["source"] == "none"


def test_a_broken_git_entry_is_not_skipped(tmp_path: Path, capsys, monkeypatch) -> None:
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / ".git").write_text("junk\n")
    monkeypatch.chdir(tmp_path / "broken")
    refused(capsys, "validate", "not_a_work_tree")


def test_a_tree_that_does_not_exist_is_a_usage_error(repo: Path, capsys) -> None:
    error = out_of(capsys, "cli/error", "validate", "--tree", "nope", code=2)["error"]
    assert error["code"] == "usage"


@pytest.mark.parametrize("command", ["validate", "show-declaration"])
def test_bad_config_is_reported(repo: Path, capsys, command: str) -> None:
    configure({ID: {"enabled": "yes please"}})
    assert "enabled" in refused(capsys, command, "invalid_config")


@pytest.mark.parametrize(
    "repos, source",
    [(ENABLED, "committed"), ({}, "none"), ({ID: {"declaration": MINE}}, "user_config")],
)
def test_a_bad_committed_file_fails_even_when_unused(
    repo: Path, capsys, repos: dict, source: str
) -> None:
    put(repo, "version: 1\nlite: [{run: hunter2}]\n")
    configure(repos)
    found = refused(capsys, "validate", "invalid_declaration")
    assert "lite.0.run" in found and "hunter2" not in found


def test_a_symlinked_file_is_invalid(repo: Path, capsys) -> None:
    (repo / ".verifyctl.yaml").symlink_to("/dev/zero")
    refused(capsys, "validate", "invalid_declaration")


def test_a_bad_dir_of_a_user_declaration(repo: Path, capsys) -> None:
    mine = {"version": 1, "lite": [{"run": ["x"], "dir": "nope"}]}
    configure({ID: {"declaration": mine}})
    assert "lite.0.dir" in refused(capsys, "validate", "invalid_declaration")


def test_not_enabled_and_file_unused(repo: Path, capsys) -> None:
    put(repo)
    document = validate(capsys)
    assert (document["source"], codes(document)) == ("none", ["not_enabled"])
    configure({ID: {"declaration": MINE}})
    document = validate(capsys)
    assert (document["source"], codes(document)) == ("user_config", ["file_unused"])


def test_no_file_and_nothing_declared_warns_nothing(repo: Path, capsys) -> None:
    assert validate(capsys)["warnings"] == []


def test_no_repo_id(repo: Path, capsys) -> None:
    git(repo, "remote", "remove", "origin")
    document = validate(capsys)
    assert (document["repo"], codes(document)) == (None, ["no_repo_id"])
    put(repo)
    assert codes(validate(capsys)) == ["not_enabled", "no_repo_id"]


def test_clone_missing(repo: Path, tmp_path: Path, capsys) -> None:
    (repo / "sub").mkdir()
    # an empty directory would count as missing
    (repo / "sub" / "file").write_text("x", encoding="utf-8")
    configure(
        {
            "local/gone": {"clone": str(tmp_path / "gone")},
            "local/below": {"clone": str(repo / "sub")},
        }
    )
    document = validate(capsys)
    # `below` exists but has no git dir: it also makes this tree have no repo id (fail closed)
    assert codes(document) == ["no_repo_id", "clone_missing", "clone_missing"]
    assert "local/below" in message(document, "no_repo_id")
    assert "local/gone" in message(document, "clone_missing")
    assert "local/below" in message(document, "clone_missing")


def test_clone_missing_message_covers_underivable(repo: Path, tmp_path: Path, capsys) -> None:
    configure({"local/gone": {"clone": str(tmp_path / "gone")}})
    text = message(validate(capsys), "clone_missing")
    assert "(missing, or no git directory can be derived from it)" in text


def test_a_local_entry_shadows_the_remote_entry(repo: Path, capsys) -> None:
    configure({"local/shop": {"clone": str(repo)}})
    assert validate(capsys)["warnings"] == []
    configure({"local/shop": {"clone": str(repo)}, **ENABLED})
    document = validate(capsys)
    assert (document["repo"], codes(document)) == ("local/shop", ["remote_entry_shadowed"])
    assert ID in message(document, "remote_entry_shadowed")


def test_path_missing_and_tier_missing(repo: Path, capsys) -> None:
    (repo / "here").mkdir()
    (repo / "dangling").symlink_to("nowhere")
    put(
        repo,
        "version: 1\npackages:\n"
        "  a: {paths: [here, dangling, gone, gone2], lite: []}\n"
        "  b: {paths: [here], full: []}\n",
    )
    configure(ENABLED)
    document = validate(capsys)
    assert codes(document) == ["path_missing", "tier_missing", "tier_missing"]
    missing = message(document, "path_missing")
    assert "gone, gone2" in missing and "dangling" not in missing
    lite, full = [w["message"] for w in document["warnings"][1:]]
    assert "lite" in lite and lite.endswith(": b")
    assert "full" in full and full.endswith(": a")


def test_path_missing_does_not_follow_a_symlink_out_of_the_tree(
    repo: Path, tmp_path: Path, capsys
) -> None:
    outside = tmp_path / "outside"
    (outside / "exists").mkdir(parents=True)
    (repo / "link").symlink_to(outside)
    put(repo, "version: 1\npackages:\n  a: {paths: [link/exists, link/nope], lite: [], full: []}\n")
    configure(ENABLED)
    text = message(validate(capsys), "path_missing")
    assert "link/exists" in text and "link/nope" in text


def test_path_missing_follows_a_symlink_inside_the_tree(repo: Path, capsys) -> None:
    (repo / "real" / "exists").mkdir(parents=True)
    (repo / "link").symlink_to("real")
    put(repo, "version: 1\npackages:\n  a: {paths: [link/exists], lite: [], full: []}\n")
    configure(ENABLED)
    assert validate(capsys)["warnings"] == []


@pytest.mark.parametrize(
    "text, missing",
    [
        ("version: 1\nlite: []\n", ["full"]),
        ("version: 1\nlite: []\npackages: {}\n", ["full"]),
        ("version: 1\npackages: {}\n", ["lite", "full"]),
        ("version: 1\nfull: []\npackages: {a: {paths: [x], lite: [], full: []}}\n", []),
    ],
)
def test_which_tiers_are_missing(repo: Path, capsys, text: str, missing: list[str]) -> None:
    (repo / "x").mkdir()
    put(repo, text)
    configure(ENABLED)
    found = [w["message"] for w in validate(capsys)["warnings"]]
    assert len(found) == len(missing)
    assert all(tier in line for tier, line in zip(missing, found, strict=True))


def test_warnings_also_cover_an_unused_file(repo: Path, capsys) -> None:
    put(repo, "version: 1\nlite: []\n")
    assert codes(validate(capsys)) == ["not_enabled", "tier_missing"]


def test_declaration_warnings_start_with_their_origin(repo: Path, capsys) -> None:
    put(repo, "version: 1\nlite: []\n")
    document = validate(capsys)
    assert codes(document) == ["not_enabled", "tier_missing"]
    assert document["warnings"][1]["message"].startswith(".verifyctl.yaml: ")
    mine = {"version": 1, "lite": []}
    configure({ID: {"declaration": mine}})
    document = validate(capsys)
    assert codes(document) == ["file_unused", "tier_missing", "tier_missing"]
    origins = [w["message"].split(": ")[0] for w in document["warnings"][1:]]
    assert origins == ["user config", ".verifyctl.yaml"]
    assert document["warnings"][1]["message"].startswith("user config: ")


@pytest.mark.parametrize("size", [1, 2, 400])
def test_dependency_cycle(repo: Path, capsys, size: int) -> None:
    packages = {
        f"p{i}": {"paths": ["x"], "depends_on": [f"p{(i + 1) % size}"]} for i in range(size)
    }
    for package in packages.values():
        package.update(lite=[], full=[])
    configure({ID: {"declaration": {"version": 1, "packages": packages}}})
    (repo / "x").mkdir()
    document = validate(capsys)
    assert codes(document) == ["dependency_cycle"]
    text = message(document, "dependency_cycle")
    assert all(f"p{i}" in text.replace(",", " ").split() for i in range(size))


def test_a_cycle_of_eight_names_every_member(repo: Path, capsys) -> None:
    packages = {
        f"pkg{i}": {"paths": ["x"], "depends_on": [f"pkg{(i + 1) % 8}"], "lite": [], "full": []}
        for i in range(8)
    }
    configure({ID: {"declaration": {"version": 1, "packages": packages}}})
    (repo / "x").mkdir()
    text = message(validate(capsys), "dependency_cycle")
    assert all(f"pkg{i}" in text for i in range(8)) and "more" not in text


def test_no_cycle_in_a_diamond(repo: Path, capsys) -> None:
    tiers = {"paths": ["x"], "lite": [], "full": []}
    packages = {
        "a": {**tiers, "depends_on": ["b", "c"]},
        "b": {**tiers, "depends_on": ["d"]},
        "c": {**tiers, "depends_on": ["d"]},
        "d": tiers,
    }
    (repo / "x").mkdir()
    configure({ID: {"declaration": {"version": 1, "packages": packages}}})
    assert validate(capsys)["warnings"] == []


def test_a_short_mask_value(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHORT_ONE", "qzj7")
    monkeypatch.setenv("LONG_ONE", "12345678")
    monkeypatch.setenv("EMPTY_ONE", "")
    configure(mask_env=["SHORT_ONE", "LONG_ONE", "EMPTY_ONE", "UNSET_ONE", "SHORT_ONE"])
    document = validate(capsys)
    assert codes(document) == ["mask_value_short"]
    assert "SHORT_ONE" in message(document, "mask_value_short")
    assert "qzj7" not in json.dumps(document)


@pytest.mark.parametrize(
    "attributes", ["*.bin filter=lfs diff=lfs\n", "[attr]big filter=x\n", "a\tfilter=y"]
)
def test_filters_in_gitattributes(repo: Path, capsys, attributes: str) -> None:
    (repo / ".gitattributes").write_text(attributes)
    assert codes(validate(capsys)) == ["filters_blanked"]


@pytest.mark.parametrize("attributes", ["# *.bin filter=lfs\n", "*.a -filter\n", "filter=x text\n"])
def test_gitattributes_without_a_filter(repo: Path, capsys, attributes: str) -> None:
    (repo / ".gitattributes").write_text(attributes)
    assert validate(capsys)["warnings"] == []


def test_a_symlinked_gitattributes_is_not_followed(repo: Path, tmp_path: Path, capsys) -> None:
    target = tmp_path / "attrs"
    target.write_text("* filter=x\n")
    (repo / ".gitattributes").symlink_to(target)
    assert validate(capsys)["warnings"] == []


def test_an_unsearchable_tree_is_not_valid(repo: Path, capsys) -> None:
    if os.geteuid() == 0:
        pytest.skip("root searches every directory")
    repo.chmod(0o600)
    try:
        error = out_of(capsys, "cli/error", "validate", "--tree", str(repo), code=2)["error"]
    finally:
        repo.chmod(0o700)
    assert error["code"] == "not_a_work_tree"


def test_an_oversized_gitattributes_is_said_to_be_unchecked(repo: Path, capsys) -> None:
    (repo / ".gitattributes").write_bytes(b"#" * (1024 * 1024 + 1))
    assert "could not be checked" in message(validate(capsys), "filters_blanked")


def test_filters_in_the_repo_config_run_nothing(repo: Path, tmp_path: Path, capsys) -> None:
    marker = tmp_path / "marker"
    for var in ("clean", "smudge", "process"):
        git(repo, "config", f"filter.x.{var}", f"touch {marker}")
    git(repo, "config", "core.fsmonitor", f"touch {marker}")
    assert codes(validate(capsys)) == ["filters_blanked"]
    assert not marker.exists()


@pytest.mark.parametrize("command", ["validate", "show-declaration"])
@pytest.mark.parametrize("repos", [ENABLED, {}, {ID: {"declaration": None}}])
def test_no_declared_command_runs(
    repo: Path, tmp_path: Path, capsys, command: str, repos: dict
) -> None:
    marker = tmp_path / "marker"
    steps = [{"run": [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]}]
    declared = {"version": 1, "lite": steps, "full": steps}
    put(repo, json.dumps(declared))
    if repos.get(ID, {}).get("declaration", 0) is None:
        repos = {ID: {"declaration": declared}}
    configure(repos)
    commit_all(repo)
    cli.main([command, "--json"])
    cli.main([command])
    assert not marker.exists()


def test_validate_writes_nothing(repo: Path, capsys) -> None:
    put(repo)
    configure(ENABLED)

    def snapshot() -> dict[str, tuple[int, int]]:
        top = repo.parent
        return {str(p): (p.lstat().st_mtime_ns, p.lstat().st_size) for p in top.rglob("*")}

    before = snapshot()
    validate(capsys)
    show(capsys)
    assert snapshot() == before


HOSTILE = "a\x1b[2J\nwarning: fake\u2028b\u202ec"


def test_human_validate_output_is_sanitised(repo: Path, capsys) -> None:
    put(repo, json.dumps({"version": 1, "packages": {"a": {"paths": [HOSTILE]}}}))
    configure(ENABLED)
    assert cli.main(["validate"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("valid")
    assert not {"\x1b", "\u2028", "\u202e"} & set(out)
    assert not any(line.startswith("warning: fake") for line in out.split("\n"))


def test_human_show_output_is_sanitised(repo: Path, capsys) -> None:
    put(repo, json.dumps({"version": 1, "lite": [{"run": [HOSTILE]}]}))
    configure(ENABLED)
    assert cli.main(["show-declaration"]) == 0
    out = capsys.readouterr().out
    assert "lite" in out and not {"\x1b", "\u2028", "\u202e"} & set(out)
    assert not any(line.startswith("warning: fake") for line in out.split("\n"))


def test_a_tree_path_that_is_not_utf8(tmp_path: Path, capsys) -> None:
    root = Path(os.fsdecode(os.fsencode(tmp_path) + b"/bad\xff"))
    make_repo(root)
    document = show(capsys, 10, "--tree", str(root))
    assert document["tree"].endswith("bad\ufffd")


# --- show-declaration ---


def test_show_fills_in_the_defaults(repo: Path, capsys) -> None:
    (repo / "web").mkdir()
    put(
        repo,
        "version: 1\n"
        "lite:\n  - run: [a]\n  - {run: [b], name: bee, dir: web, timeout: 90s}\n"
        "packages:\n  w: {paths: [web/], full: [{run: [c]}]}\n",
    )
    configure({ID: {"enabled": True, "step_timeout": {"full": "30m"}}})
    assert show(capsys) == {
        "schema_version": 1,
        "repo": ID,
        "tree": str(repo.resolve()),
        "source": "committed",
        "reason": None,
        "declaration": {
            "version": 1,
            "lite": [
                {"name": "step-1", "run": ["a"], "dir": ".", "timeout": 600},
                {"name": "bee", "run": ["b"], "dir": "web", "timeout": 90},
            ],
            "packages": {
                "w": {
                    "paths": ["web"],
                    "depends_on": [],
                    "full": [{"name": "step-1", "run": ["c"], "dir": ".", "timeout": 1800}],
                }
            },
        },
    }


@pytest.mark.parametrize("text", ["version: 1\npackages: {}\n", "version: 1\nfull: []\n"])
def test_show_keeps_which_tiers_are_declared(repo: Path, capsys, text: str) -> None:
    put(repo, text)
    configure(ENABLED)
    shown = show(capsys)["declaration"]
    assert "lite" not in shown
    assert ("full" in shown) == ("full" in text)


def test_show_does_not_read_a_file_that_is_not_enabled(repo: Path, capsys) -> None:
    put(repo, "not yaml: [ secret-token")
    document = show(capsys, 10)
    assert (document["reason"], document["declaration"]) == ("not_enabled", None)
    assert cli.main(["show-declaration"]) == 10
    captured = capsys.readouterr()
    assert "secret-token" not in captured.out + captured.err
    assert "not_enabled" in captured.out


def test_show_without_a_declaration(repo: Path, capsys) -> None:
    document = show(capsys, 10)
    assert (document["source"], document["reason"]) == ("none", "no_declaration")


def test_show_a_user_config_declaration(repo: Path, capsys) -> None:
    put(repo, "junk: [")
    configure({ID: {"declaration": MINE}})
    document = show(capsys)
    assert document["source"] == "user_config"
    assert document["declaration"]["lite"][0]["run"] == ["make", "mine"]


def test_show_errors(repo: Path, tmp_path: Path, capsys, monkeypatch) -> None:
    put(repo, "junk: [")
    configure(ENABLED)
    refused(capsys, "show-declaration", "invalid_declaration")
    monkeypatch.chdir(tmp_path)
    refused(capsys, "show-declaration", "not_a_work_tree")


@pytest.mark.parametrize("command", ["validate", "show-declaration"])
def test_git_unavailable(repo: Path, capsys, command: str) -> None:
    configure(git_bin="/nonexistent/git")
    refused(capsys, command, "git_unavailable", 1)


# --- golden ---


@pytest.mark.parametrize(
    "name, command, code",
    [("validate", "validate", 0), ("show-declaration-none", "show-declaration", 10)],
)
def test_golden(repo: Path, capsys, name: str, command: str, code: int) -> None:
    git(repo, "remote", "remove", "origin")
    put(repo)
    assert cli.main(["--json", command]) == code
    actual = capsys.readouterr().out.replace(json.dumps(str(repo.resolve()))[1:-1], "/repo")
    golden.assert_output(name, actual)
