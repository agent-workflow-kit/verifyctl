"""Repo identity (interface.md, Repo identity) on real repositories."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import hard_git
from verifyctl import config, tree
from verifyctl.errors import ErrorCode, VerifyctlError


def load(repos: dict) -> config.Config:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"repos": repos}), encoding="utf-8")
    return config.load_config(None)


def repo_id(start: Path, repos: dict | None = None) -> str | None:
    hard = hard_git()
    return tree.repo_id(tree.locate(str(start), hard), hard, load(repos or {}))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = make_repo(tmp_path / "repo")
    commit_all(path)
    return path


# --- the URL forms ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/example/shop", "github.com/example/shop"),
        ("https://github.com/example/shop.git", "github.com/example/shop"),
        ("http://GitHub.COM:80/Example/Shop", "github.com/Example/Shop"),
        ("https://github.com:443/example/shop", "github.com/example/shop"),
        ("https://user:pa55@github.com/example/shop", "github.com/example/shop"),
        ("ssh://git@github.com:22/example/shop.git", "github.com/example/shop"),
        ("ssh://git@github.com:2222/example/shop", "github.com:2222/example/shop"),
        ("git://host.example:9418/shop", "host.example/shop"),
        ("https://host.example:22/shop", "host.example:22/shop"),
        ("git@github.com:example/shop.git", "github.com/example/shop"),
        ("git@github.com:/example/shop", "github.com/example/shop"),
        ("github.com:example/shop", "github.com/example/shop"),
        ("https://gitlab.example/group/sub/shop", "gitlab.example/group/sub/shop"),
        ("https://host.example/shop.git.git", "host.example/shop.git"),
    ],
)
def test_remote_id_of_a_url(url: str, expected: str) -> None:
    assert tree.remote_id(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/srv/git/shop.git",
        "../shop",
        "shop",
        "./a:b",
        "dir/x@github.com:example/shop",
        "file:///srv/git/shop",
        "file://github.com/example/shop",
        "file:/srv/shop",
        "https:/github.com/example/shop",
        "ftp://github.com/example/shop",
        "HTTPS://github.com/example/shop",
        "ext::sh -c id",
        "foo::https://github.com/example/shop",
        "https://",
        "https:///example/shop",
        "https://github.com",
        "https://github.com/",
        "https://github.com/example/shop/",
        "https://github.com//example/shop",
        "https://github.com/example/../shop",
        "https://github.com/example/./shop",
        "https://github.com/example/.git",
        "https://github.com/example/shop/.git",
        "https://github.com/example/..git",
        "https://github.com/~user/shop",
        "https://github.com/exa mple/shop",
        "https://github.com/example/shop\nx",
        "https://github.com/example/shop\x1b[2J",
        # text that another parser could read as a different host
        "https://evil.example#@github.com/example/shop",
        "https://evil.example?@github.com/example/shop",
        "https://evil.example\\@github.com/example/shop",
        "https://a@evil.example@github.com/example/shop",
        "ssh://evil.example%2f@github.com/example/shop",
        "evil.example:x@github.com/example/shop",
        "a@evil.example@github.com:example/shop",
        "git@[github.com]:example/shop",
        "https://[::1]/example/shop",
        "https://github.com:/example/shop",
        "https://github.com:0/example/shop",
        "https://github.com:65536/example/shop",
        "https://github.com:0443/example/shop",
        "https://github.com:x/example/shop",
        "https://-oProxyCommand=x/example/shop",
        "-oProxyCommand=x:example/shop",
        "https://../example/shop",
        "https://git_hub.com/example/shop",
        "https://gith\u00fcb.com/example/shop",
        "https://githu\u212a.com/example/shop",  # KELVIN SIGN lowers to "k"
        "https://local/notes",
        "https://LOCAL/notes",
        "ssh://git@local:2222/notes",
        "git@local:notes",
        "local:notes",
        "https://github.com/" + "a" * 5000,
    ],
)
def test_a_url_that_gives_no_id(url: str) -> None:
    assert tree.remote_id(url) is None


# --- real repositories ---


def test_the_id_comes_from_origin(repo: Path) -> None:
    git(repo, "remote", "add", "origin", "git@github.com:example/shop.git")
    assert repo_id(repo) == "github.com/example/shop"
    (repo / "a" / "b").mkdir(parents=True)
    assert repo_id(repo / "a" / "b") == "github.com/example/shop"


def test_no_remote_local_remote_and_other_remote_names_give_no_id(repo: Path) -> None:
    assert repo_id(repo) is None
    git(repo, "remote", "add", "upstream", "https://github.com/example/shop")
    assert repo_id(repo) is None
    git(repo, "remote", "add", "origin", str(repo.parent / "other"))
    assert repo_id(repo) is None


def test_insteadof_is_not_applied(repo: Path) -> None:
    git(repo, "remote", "add", "origin", "gh:example/shop")
    git(repo, "config", "url.https://github.com/.insteadOf", "gh:")
    assert repo_id(repo) == "gh/example/shop"


def test_a_value_holding_a_newline_gives_no_id(repo: Path) -> None:
    git(repo, "config", "remote.origin.url", "https://github.com/example/shop\n.evil")
    assert repo_id(repo) is None


def test_a_linked_worktree_has_the_main_checkouts_id(repo: Path, tmp_path: Path) -> None:
    git(repo, "remote", "add", "origin", "https://github.com/example/shop")
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "side")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(tmp_path / "linked", "config", "--worktree", "remote.origin.url", "https://x.test/o/other")
    assert repo_id(tmp_path / "linked") == "github.com/example/shop"


# --- local/ entries ---


def test_a_local_entry_names_a_repository_without_a_remote(repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "side")
    (repo / "sub").mkdir()
    for clone in (repo, repo / "sub", tmp_path / "linked"):
        repos = {"local/notes": {"clone": str(clone)}}
        assert repo_id(repo, repos) == "local/notes"
        assert repo_id(tmp_path / "linked", repos) == "local/notes"


def test_a_local_entry_wins_over_the_remote(repo: Path) -> None:
    git(repo, "remote", "add", "origin", "https://github.com/example/shop")
    repos = {"local/notes": {"clone": str(repo)}, "github.com/example/shop": {"enabled": True}}
    assert repo_id(repo, repos) == "local/notes"


def test_a_local_entry_is_for_one_clone_only(repo: Path, tmp_path: Path) -> None:
    git(tmp_path, "clone", "-q", str(repo), str(tmp_path / "second"))
    repos = {"local/notes": {"clone": str(repo)}}
    assert repo_id(tmp_path / "second", repos) is None
    git(tmp_path / "second", "remote", "set-url", "origin", "https://local/notes")
    assert repo_id(tmp_path / "second", repos) is None


def test_clone_may_start_with_tilde_or_be_a_symlink(isolated_env: Path, tmp_path: Path) -> None:
    repo = make_repo(isolated_env / "src" / "notes")
    assert repo_id(repo, {"local/notes": {"clone": "~/src/notes"}}) == "local/notes"
    (tmp_path / "link").symlink_to(repo)
    assert repo_id(repo, {"local/notes": {"clone": str(tmp_path / "link")}}) == "local/notes"


def test_two_local_entries_for_one_repository_are_invalid(repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "side")
    repos = {"local/a": {"clone": str(repo)}, "local/b": {"clone": str(tmp_path / "linked")}}
    with pytest.raises(VerifyctlError) as caught:
        repo_id(repo, repos)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert "local/a" in caught.value.message and "local/b" in caught.value.message
    assert str(tmp_path) not in caught.value.message


def test_a_clone_that_is_missing_or_no_repository_matches_nothing(
    repo: Path, tmp_path: Path
) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "file").write_text("x")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    bare = tmp_path / "bare.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    clones = [tmp_path / "gone", tmp_path / "plain", tmp_path / "file", tmp_path / "dangling"]
    clones += [bare, repo / ".git"]
    repos = {f"local/{i}": {"clone": str(c)} for i, c in enumerate(clones)}
    assert repo_id(repo, repos) is None


def test_a_tree_cannot_borrow_a_local_entry_by_pointing_at_its_git_dir(
    repo: Path, tmp_path: Path
) -> None:
    thief = tmp_path / "thief"
    thief.mkdir()
    (thief / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    with pytest.raises(VerifyctlError) as caught:
        repo_id(thief, {"local/notes": {"clone": str(repo)}})
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE
