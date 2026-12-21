"""Declared-or-not, loading and ``differs_from_base`` on real repositories."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import open_tree
from verifyctl import config, declaration
from verifyctl.declaration import NotDeclared, Source
from verifyctl.declschema import Step
from verifyctl.errors import ErrorCode, VerifyctlError

ID = "github.com/example/shop"
FILE = "version: 1\nlite:\n  - run: [make, lint]\n"
MINE = {"version": 1, "lite": [{"run": ["make", "mine"]}]}


def load_config(repos: dict) -> config.Config:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"repos": repos}), encoding="utf-8")
    return config.load_config(None)


ENABLED = {ID: {"enabled": True}}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    return path


def put(root: Path, text: str | bytes = FILE) -> Path:
    path = root / ".verifyctl.yaml"
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return path


def load(root: Path, repos: dict = ENABLED, repo_id: str | None = ID) -> declaration.Loaded:
    return declaration.load(str(root), load_config(repos), repo_id)


def invalid(root: Path, repos: dict = ENABLED) -> str:
    with pytest.raises(VerifyctlError) as caught:
        load(root, repos)
    assert caught.value.code is ErrorCode.INVALID_DECLARATION
    return caught.value.message


def nothing(loaded: declaration.Loaded, reason: NotDeclared) -> None:
    assert (loaded.source, loaded.reason) == (Source.NONE, reason)
    assert loaded.declaration is None and loaded.parsed is None


# --- declared or not ---


def test_an_enabled_repo_uses_its_committed_file(root: Path) -> None:
    put(root)
    loaded = load(root)
    assert (loaded.source, loaded.reason) == (Source.COMMITTED, None)
    assert loaded.declaration is not None
    assert loaded.declaration.lite == (Step("step-1", ("make", "lint")),)


def test_without_a_file_nothing_is_declared(root: Path) -> None:
    nothing(load(root), NotDeclared.NO_DECLARATION)
    nothing(load(root, {}), NotDeclared.NO_DECLARATION)


@pytest.mark.parametrize(
    ("repos", "repo_id"),
    [
        ({}, ID),
        ({ID: {}}, ID),
        ({ID: {"enabled": False}}, ID),
        ({"github.com/example/Shop": {"enabled": True}}, ID),
        ({"github.com/example/other": {"enabled": True}}, ID),
        (ENABLED, None),
        (ENABLED, "local/shop"),
    ],
)
def test_a_file_of_a_repo_that_is_not_enabled_is_never_opened(
    root: Path, monkeypatch: pytest.MonkeyPatch, repos: dict, repo_id: str | None
) -> None:
    put(root, "version: 1\nlite: [{run: [make]}]\n")
    settings = load_config(repos)

    def opened(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("the file was read")

    monkeypatch.setattr(declaration, "read_regular", opened)
    nothing(declaration.load(str(root), settings, repo_id), NotDeclared.NOT_ENABLED)


@pytest.mark.parametrize("kind", ["garbage", "directory", "dangling", "fifo"])
def test_anything_of_that_name_exists(root: Path, kind: str) -> None:
    path = root / ".verifyctl.yaml"
    if kind == "garbage":
        path.write_bytes(b"\xff{{{")
    elif kind == "directory":
        path.mkdir()
    elif kind == "dangling":
        path.symlink_to(root / "nowhere")
    else:
        os.mkfifo(path)
    nothing(load(root, {}), NotDeclared.NOT_ENABLED)
    invalid(root)


def test_a_repository_cannot_enable_itself(root: Path) -> None:
    put(root, FILE + "enabled: true\n")
    for name in (".verifyctl", ".config/verifyctl"):
        (root / name).mkdir(parents=True)
        (root / name / "config.yaml").write_text(json.dumps({"repos": ENABLED}))
    nothing(load(root, {}), NotDeclared.NOT_ENABLED)


def test_a_user_config_declaration_needs_no_enable_and_replaces_the_file(root: Path) -> None:
    put(root, b"\xff not even read")
    for enabled in ({}, {"enabled": True}):
        loaded = load(root, {ID: {"declaration": MINE, **enabled}})
        assert (loaded.source, loaded.reason, loaded.parsed) == (Source.USER_CONFIG, None, None)
        assert loaded.declaration is not None and loaded.declaration.lite is not None
        assert loaded.declaration.lite[0].run == ("make", "mine")


# --- the committed file is hostile ---


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        "version: 1",
        "version: 1\nlite: make verify\n",
        "version: 1\nlite: [{run: make verify}]\n",
        "version: 1\nversion: 1\nlite: []\n",
        "version: 1\nlite: []\nlite: [{run: [x]}]\n",
        "version: 1\nlite: &a []\nfull: *a\n",
        "version: 1\nlite: [{<<: {run: [x]}}]\n",
        "version: 1\nlite: !!python/object/apply:os.system [id]\n",
        "version: 1\nlite: [{run: [x], timeout: !!int ''}]\n",
        "version: 1\nlite: []\n---\nversion: 1\n",
        "version: 1\nlite: [{run: [yes]}]\n",
        'version: 1\nlite: [{run: ["\\ud800"]}]\n',
        'version: 1\nlite: [{run: ["a\\0"]}]\n',
        "version: 1\nlite: " + "[" * 5000 + "]" * 5000 + "\n",
        "version: 1\nlite: [" + "{run: [x]}," * 20_000 + "]\n",
    ],
)
def test_a_bad_file_is_invalid_declaration(root: Path, text: str) -> None:
    path = put(root, text)
    assert str(path) in invalid(root)


def test_the_size_limit(root: Path) -> None:
    put(root, FILE + "#" * (256 * 1024 - len(FILE)))
    assert load(root).source is Source.COMMITTED
    put(root, FILE + "#" * (256 * 1024 - len(FILE) + 1))
    assert "too large" in invalid(root)


def test_a_symlinked_file_is_refused(root: Path, tmp_path: Path) -> None:
    (tmp_path / "real.yaml").write_text(FILE)
    (root / ".verifyctl.yaml").symlink_to(tmp_path / "real.yaml")
    assert "symlink" in invalid(root)


def test_the_message_names_file_and_key_and_no_value(root: Path) -> None:
    path = put(root, "version: 1\nlite: [{run: hunter2}]\n")
    message = invalid(root)
    assert str(path) in message and "lite.0.run" in message and "hunter2" not in message


# --- dir ---


def in_dir(value: str) -> str:
    return f"version: 1\nlite: [{{run: [x], dir: {json.dumps(value)}}}]\n"


def test_a_dir_inside_the_tree(root: Path) -> None:
    (root / "web" / "app").mkdir(parents=True)
    (root / "alias").symlink_to("web")
    for value in (".", "web", "web/app/", "alias/app", "./web"):
        put(root, in_dir(value))
        assert load(root).source is Source.COMMITTED


@pytest.mark.parametrize(
    "value",
    ["out", "out/sub", "web/up", "missing", "file", "dotgit", ".git", ".GIT", "a" * 5000],
)
def test_a_dir_outside_the_tree_or_not_a_directory(root: Path, tmp_path: Path, value: str) -> None:
    (tmp_path / "elsewhere" / "sub").mkdir(parents=True)
    (root / "web").mkdir()
    (root / ".git").mkdir()
    (root / ".GIT").mkdir()
    (root / "file").write_text("x")
    (root / "out").symlink_to(tmp_path / "elsewhere")
    (root / "web" / "up").symlink_to("../..")
    (root / "dotgit").symlink_to(".git")
    put(root, in_dir(value))
    assert "dir" in invalid(root)


def test_a_sibling_with_the_trees_name_as_prefix_is_outside(root: Path) -> None:
    (root.parent / "tree2").mkdir()
    (root / "out").symlink_to(root.parent / "tree2")
    assert declaration.resolve_dir(str(root), "out") is None


def test_package_steps_and_user_config_dirs_are_checked(root: Path) -> None:
    put(root, "version: 1\npackages: {a: {paths: [a], full: [{run: [x], dir: nope}]}}\n")
    assert "packages.a.full.0.dir" in invalid(root)
    mine = {"version": 1, "lite": [{"run": ["x"], "dir": "nope"}]}
    message = invalid(root, {ID: {"declaration": mine}})
    assert "config.yaml" in message and f"repos.{ID}.declaration.lite.0.dir" in message


@pytest.mark.parametrize(
    "mine",
    [{}, {"version": 1}, {"version": 1, "lite": "make"}, {"version": 1, "lite": [], "x": 1}],
)
def test_a_bad_user_config_declaration_is_invalid_config(mine: dict) -> None:
    with pytest.raises(VerifyctlError) as caught:
        load_config({ID: {"declaration": mine}})
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert f"repos.{ID}.declaration" in caught.value.message


# --- differs_from_base ---


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "repo")


def differs(repo: Path, repos: dict = ENABLED) -> bool | None:
    _, git_at = open_tree(repo)
    return declaration.differs_from_base(git_at, git_at.head(), load(repo, repos))


def test_the_same_parsed_file_does_not_differ(repo: Path) -> None:
    put(repo)
    commit_all(repo)
    assert differs(repo) is False
    put(repo, "# a comment\nlite: [{run: [make, lint]}]\nversion: 1\n")
    assert differs(repo) is False
    put(repo, FILE.replace("lint", "test"))
    assert differs(repo) is True


@pytest.mark.parametrize(
    "base",
    [
        None,
        "symlink",
        "directory",
        b"\xff{",
        b"version: true\nlite: [{run: [make, lint]}]\n",
        "big",
    ],
)
def test_a_missing_or_unreadable_base_differs(repo: Path, base: str | bytes | None) -> None:
    path = repo / ".verifyctl.yaml"
    if base == "symlink":
        path.symlink_to("other")
    elif base == "directory":
        path.mkdir()
        (path / "x").write_text(FILE)
    elif base == "big":
        put(repo, FILE + "#" * 300_000)
    elif isinstance(base, bytes):
        put(repo, base)
    commit_all(repo)
    if path.is_dir() and not path.is_symlink():
        (path / "x").unlink()
        path.rmdir()
    path.unlink(missing_ok=True)
    put(repo)
    assert differs(repo) is True


def test_differs_is_null_without_a_base_a_file_or_anything_declared(repo: Path) -> None:
    put(repo)
    assert differs(repo) is None  # no commit
    commit_all(repo)
    assert differs(repo, {ID: {"declaration": MINE}}) is None
    assert differs(repo, {}) is None
    git(repo, "rm", "-q", ".verifyctl.yaml")
    assert differs(repo) is None


@pytest.mark.parametrize(
    ("links", "value"),
    [
        # a symlink loop must not hide what follows it from the check
        ({"l": "l", "d": "l/../evil", "evil": "OUTSIDE"}, "d"),
        ({"l": "l", "g": ".git", "d2": "l/../g"}, "d2"),
    ],
)
def test_a_symlink_loop_does_not_hide_where_a_dir_leads(
    root: Path, tmp_path: Path, links: dict[str, str], value: str
) -> None:
    (tmp_path / "outside").mkdir()
    (root / ".git").mkdir()
    for name, target in links.items():
        (root / name).symlink_to(str(tmp_path / "outside") if target == "OUTSIDE" else target)
    assert declaration.resolve_dir(str(root), value) is None
    put(root, in_dir(value))
    assert "dir" in invalid(root)


def test_a_very_long_symlink_chain_is_refused(root: Path) -> None:
    (root / "web").mkdir()
    for index in range(1500):
        (root / f"c{index}").symlink_to(f"c{index + 1}" if index < 1499 else "web")
    put(root, in_dir("c0"))
    assert "dir" in invalid(root)
