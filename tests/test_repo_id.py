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
    for clone in (repo, tmp_path / "linked"):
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


# --- which origin URL ---

SHOP = "https://github.com/example/shop"
OTHER = "https://github.com/example/other"


def include(repo: Path, path: str, key: str = "include.path") -> None:
    git(repo, "config", "--add", key, path)


def origin_file(path: Path, url: str = SHOP) -> Path:
    path.write_text(f'[remote "origin"]\n\turl = {url}\n')
    return path


def test_the_first_of_several_origin_urls_counts_as_for_a_fetch(repo: Path) -> None:
    git(repo, "config", "--add", "remote.origin.url", SHOP)
    git(repo, "config", "--add", "remote.origin.url", OTHER)
    assert repo_id(repo) == "github.com/example/shop"


@pytest.mark.parametrize(
    "lines",
    [f"url =\n\turl = {SHOP}", f"url = {SHOP}\n\turl =", f"url = {SHOP}\n\turl"],
)
def test_an_empty_origin_url_value_gives_no_id(repo: Path, lines: str) -> None:
    with (repo / ".git" / "config").open("a") as config_file:
        config_file.write(f'[remote "origin"]\n\t{lines}\n')
    assert repo_id(repo) is None


@pytest.mark.parametrize("branch", ["main", "side"])
def test_every_worktree_evaluates_a_conditional_include_alike(
    repo: Path, tmp_path: Path, branch: str
) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "side")
    origin_file(repo / ".git" / "extra")
    include(repo, "extra", f"includeIf.onbranch:{branch}.path")
    # the branch of the main checkout decides
    expected = "github.com/example/shop" if branch == "main" else None
    assert repo_id(repo) == expected
    assert repo_id(tmp_path / "linked") == expected


@pytest.mark.parametrize("path", ["../.gitconfig", "TREE/.gitconfig", "../sub/../.gitconfig"])
def test_an_origin_url_from_a_file_of_the_tree_gives_no_id(repo: Path, path: str) -> None:
    (repo / "sub").mkdir()
    origin_file(repo / ".gitconfig")
    include(repo, path.replace("TREE", str(repo)))
    assert repo_id(repo) is None


def test_one_value_from_the_tree_is_enough(repo: Path) -> None:
    git(repo, "config", "remote.origin.url", SHOP)
    origin_file(repo / ".gitconfig", OTHER)
    include(repo, "../.gitconfig")
    assert repo_id(repo) is None


@pytest.mark.parametrize("direction", ["out of the tree", "into the tree"])
def test_a_symlink_does_not_move_an_included_file_out_of_the_tree(
    repo: Path, tmp_path: Path, direction: str
) -> None:
    if direction == "out of the tree":
        (repo / "link").symlink_to(origin_file(tmp_path / "elsewhere"))
        include(repo, "../link")
    else:
        origin_file(repo / ".gitconfig")
        (tmp_path / "link").symlink_to(repo / ".gitconfig")
        include(repo, str(tmp_path / "link"))
    assert repo_id(repo) is None


@pytest.mark.parametrize("separate", [False, True])
def test_the_main_checkouts_files_count_from_a_linked_worktree(
    tmp_path: Path, separate: bool
) -> None:
    repo = tmp_path / "main"
    if separate:
        git(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / 'gitdir'}", str(repo))
        git(repo, "config", "core.worktree", str(repo))
    else:
        make_repo(repo)
    commit_all(repo)
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "side")
    include(repo, str(origin_file(repo / ".gitconfig")))
    assert repo_id(repo) is None
    assert repo_id(tmp_path / "linked") is None


@pytest.mark.parametrize("where", ["outside", "git dir", "home"])
def test_an_include_of_a_file_no_branch_can_write_still_works(
    repo: Path, tmp_path: Path, isolated_env: Path, where: str
) -> None:
    if where == "outside":
        include(repo, str(origin_file(tmp_path / "extra")))
    elif where == "git dir":
        origin_file(repo / ".git" / "extra")
        include(repo, "extra")
    else:
        origin_file(isolated_env / "extra")
        include(repo, "~/extra")
    assert repo_id(repo) == "github.com/example/shop"


@pytest.mark.parametrize("key", ["include.path", "includeIf.onbranch:nowhere.path"])
def test_an_include_directive_in_a_file_of_the_tree_gives_no_id(
    repo: Path, tmp_path: Path, key: str
) -> None:
    git(repo, "config", "remote.origin.url", SHOP)
    extra = origin_file(tmp_path / "extra", OTHER)
    git(repo, "config", "--file", str(repo / ".gitconfig"), key, str(extra))
    include(repo, "../.gitconfig")
    assert repo_id(repo) is None


def test_a_file_of_the_tree_that_includes_nothing_keeps_the_id(repo: Path) -> None:
    git(repo, "config", "remote.origin.url", SHOP)
    git(repo, "config", "--file", str(repo / ".gitconfig"), "alias.st", "status")
    include(repo, "../.gitconfig")
    assert repo_id(repo) == "github.com/example/shop"


@pytest.mark.parametrize("link", ["the file", "a directory above it"])
def test_an_alias_of_the_tree_does_not_hide_a_symlink_in_it(
    repo: Path, tmp_path: Path, link: str
) -> None:
    (tmp_path / "elsewhere").mkdir()
    target = origin_file(tmp_path / "elsewhere" / "extra")
    (tmp_path / "alias").symlink_to(repo)
    if link == "the file":
        (repo / ".gitconfig").symlink_to(target)
        include(repo, str(tmp_path / "alias" / ".gitconfig"))
    else:
        (repo / "dir").symlink_to(target.parent)
        include(repo, str(tmp_path / "alias" / "dir" / "extra"))
    assert repo_id(repo) is None


@pytest.mark.parametrize("pointer", ["as git wrote it", "relative"])
def test_a_linked_worktrees_files_count_from_the_main_checkout(
    repo: Path, tmp_path: Path, pointer: str
) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "-b", "side")
    if pointer == "relative":
        (repo / ".git" / "worktrees" / "linked" / "gitdir").write_text("../../../../linked/.git\n")
    include(repo, str(origin_file(linked / ".gitconfig")))
    assert repo_id(repo) is None


def test_a_broken_worktree_entry_is_passed_over(repo: Path, tmp_path: Path) -> None:
    worktrees = repo / ".git" / "worktrees"
    (worktrees / "directory" / "gitdir").mkdir(parents=True)
    contents = {"empty": b"", "nul": b"a\0b", "junk": f"{tmp_path}/junk\n".encode()}
    contents["long"] = b"/" + b"a" * 5000 + b"/.git\n"
    for name, data in contents.items():
        (worktrees / name).mkdir()
        (worktrees / name / "gitdir").write_bytes(data)
    (worktrees / "bare-entry").mkdir()
    (worktrees / "stray-file").write_text("x")
    include(repo, str(origin_file(tmp_path / "extra")))
    assert repo_id(repo) == "github.com/example/shop"


# --- local/ clones that match nothing ---


def test_a_clone_with_a_broken_git_config_matches_nothing(repo: Path, tmp_path: Path) -> None:
    git(repo, "remote", "add", "origin", SHOP)
    broken = tmp_path / "broken"
    git(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / 'broken.git'}", str(broken))
    (tmp_path / "broken.git" / "config").write_text("[core\n")
    assert repo_id(repo, {"local/notes": {"clone": str(broken)}}) == "github.com/example/shop"


def test_git_that_cannot_run_is_not_a_clone_that_matches_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hard = hard_git()
    found = tree.locate(str(repo), hard)

    def unavailable(*args: object, **kwargs: object) -> None:
        raise VerifyctlError(ErrorCode.GIT_UNAVAILABLE, "gone")

    monkeypatch.setattr(tree, "locate", unavailable)
    with pytest.raises(VerifyctlError) as caught:
        tree.repo_id(found, hard, load({"local/notes": {"clone": str(repo)}}))
    assert caught.value.code is ErrorCode.GIT_UNAVAILABLE


def test_a_clone_owned_by_another_user_matches_nothing(repo: Path, tmp_path: Path) -> None:
    second = make_repo(tmp_path / "second")
    hard = hard_git()
    found = tree.locate(str(repo), hard)
    settings = load({"local/notes": {"clone": str(second)}, "local/mine": {"clone": str(repo)}})
    asked: list[str] = []

    def owner_of(path: str) -> int:
        asked.append(path)
        return os.geteuid() + path.startswith(str(second))

    assert tree.repo_id(found, hard, settings, owner_of=owner_of) == "local/mine"
    assert str(second) in asked


@pytest.mark.parametrize("state", ["emptied", "plain subdirectory"])
def test_a_clone_that_is_not_a_tree_root_matches_nothing(repo: Path, state: str) -> None:
    nested = repo / "vendor" / "dep"
    nested.mkdir(parents=True)  # a deinitialized submodule, or a removed nested repository
    if state == "plain subdirectory":
        (nested / "file").write_text("x")
    assert repo_id(repo, {"local/dep": {"clone": str(nested)}}) is None
