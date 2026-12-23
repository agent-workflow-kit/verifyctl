"""A bare repository as a bound ``clone`` (issue #85, design D46).

Real git in scratch repositories under the private HOME and git config of ``isolated_env``. The
bare repository is the common git dir; the attack variants of #69 (test_binding.py) are run again
for it.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import hard_git
from tests.run_util import configure
from verifyctl import config, tree
from verifyctl.errors import ErrorCode, VerifyctlError

A = "github.com/example/shop"
B = "github.com/example/other"
A_URL = f"https://{A}.git"
B_URL = f"https://{B}.git"


def identify(start: Path, repos: dict[str, Any], **top: Any) -> tree.Identity:
    hard = hard_git()
    loaded = config.load_config(str(configure(repos, **top)))
    return tree.identify(tree.locate(str(start), hard), hard, loaded)


def repo_id(start: Path, repos: dict[str, Any], **top: Any) -> str | None:
    return identify(start, repos, **top).repo_id


def bound(path: Path, **more: Any) -> dict[str, Any]:
    return {A: {"enabled": True, "clone": str(path), **more}}


def unbound_b() -> dict[str, Any]:
    return {B: {"enabled": True}}


@pytest.fixture
def bare(tmp_path: Path) -> Path:
    """A bare repository with one commit and the URL of A."""
    seed = make_repo(tmp_path / "seed")
    (seed / "f").write_text("x", encoding="utf-8")
    commit_all(seed)
    path = tmp_path / "shop.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(path))
    git(path, "remote", "set-url", "origin", A_URL)
    return path


@pytest.fixture
def linked(bare: Path, tmp_path: Path) -> Path:
    """A linked worktree of the bare repository."""
    path = tmp_path / "linked"
    git(bare, "worktree", "add", "-q", str(path), "-b", "side")
    return path


def gitdir_of_worktree(bare: Path) -> Path:
    return next((bare / "worktrees").iterdir())


# --- a bound bare repository matches the worktrees made from it ---


def test_a_bare_clone_binds_a_linked_worktree_whatever_its_url_says(
    bare: Path, linked: Path
) -> None:
    repos = {**bound(bare), **unbound_b()}
    assert tree.bound_common_dir(str(bare)) == (tree.Binding.FOUND, tree._dir_id(str(bare)))
    assert identify(linked, repos) == tree.Identity(A)
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    assert repo_id(linked, repos) == A
    git(bare, "remote", "remove", "origin")
    assert repo_id(linked, repos) == A


def test_every_worktree_added_from_a_bare_repository_matches(bare: Path, tmp_path: Path) -> None:
    repos = {**bound(bare), **unbound_b()}
    for name in ("one", "two"):
        path = tmp_path / name
        git(bare, "worktree", "add", "-q", str(path), "-b", name)
        assert repo_id(path, repos) == A


def test_a_symlinked_bare_clone_path_matches(bare: Path, linked: Path, tmp_path: Path) -> None:
    link = tmp_path / "link.git"
    link.symlink_to(bare)
    assert repo_id(linked, bound(link)) == A


def test_a_moved_bare_repository_matches_its_new_path_only(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    moved = tmp_path / "moved.git"
    shutil.move(str(bare), str(moved))
    # the worktree's pointers now dangle: it is no tree at all, and no entry is reached
    with pytest.raises(VerifyctlError):
        tree.locate(str(linked), hard_git())
    assert tree.bound_common_dir(str(bare)) == (tree.Binding.MISSING, None)


def test_a_normal_clone_still_matches_a_worktree_of_it(tmp_path: Path) -> None:
    main = make_repo(tmp_path / "main")
    git(main, "remote", "add", "origin", A_URL)
    commit_all(main)
    other = tmp_path / "other"
    git(main, "worktree", "add", "-q", str(other), "-b", "side")
    git(main, "remote", "set-url", "origin", B_URL)
    assert repo_id(other, {**bound(main), **unbound_b()}) == A


def test_a_bare_clone_does_not_match_another_repository(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    stranger = tmp_path / "stranger"
    git(tmp_path, "clone", "-q", str(bare), str(stranger))
    git(stranger, "remote", "set-url", "origin", A_URL)
    result = identify(stranger, bound(bare))
    assert result.repo_id is None
    assert result.note is not None and "bound to another checkout" in result.note
    git(stranger, "remote", "set-url", "origin", B_URL)
    repos = {**bound(bare), **unbound_b()}
    assert repo_id(stranger, repos) == B  # documented: binding alone does not stop an unbound entry
    assert repo_id(stranger, repos, repo_defaults={"require_clone": True}) is None


# --- the attack variants of #69, for a bare clone ---


def test_a_replaced_git_dir_in_a_worktree_of_a_bare_clone_cannot_reach_b_with_require_clone(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    thief = tmp_path / "thief"
    thief.mkdir()
    copy = tmp_path / "thief.gitcopy"
    shutil.copytree(bare, copy)
    git(thief, "config", "--file", str(copy / "config"), "core.bare", "false")
    git(thief, "config", "--file", str(copy / "config"), "core.worktree", str(thief))
    git(thief, "config", "--file", str(copy / "config"), "remote.origin.url", B_URL)
    (thief / ".git").write_text(f"gitdir: {copy}\n", encoding="utf-8")
    repos = {**bound(bare), **unbound_b()}
    assert repo_id(thief, repos) == B  # documented, as for a normal clone
    assert repo_id(thief, repos, repo_defaults={"require_clone": True}) is None


def test_a_redirected_worktree_commondir_cannot_shed_a_bare_binding(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    copy = tmp_path / "gitcopy"
    shutil.copytree(bare, copy)
    (gitdir_of_worktree(bare) / "commondir").write_text(f"{copy}\n", encoding="utf-8")
    kind, found = tree.bound_common_dir(str(bare))
    assert (kind, found) == (tree.Binding.FOUND, tree._dir_id(str(bare)))
    # locate follows the forged file to the copy, which has no worktrees/<n> back-pointer: the
    # tree is refused, and it is not any other entry
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    with pytest.raises(VerifyctlError) as caught:
        identify(linked, {**bound(bare), **unbound_b()}, repo_defaults={"require_clone": True})
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE


@pytest.mark.parametrize("junk", ["commondir", "garbage", ".", "../../nowhere"])
def test_a_commondir_file_in_the_bare_repository_is_ignored(
    bare: Path, linked: Path, junk: str
) -> None:
    (bare / "commondir").write_text(f"{junk}\n", encoding="utf-8")
    assert tree.bound_common_dir(str(bare)) == (tree.Binding.FOUND, tree._dir_id(str(bare)))
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    assert repo_id(linked, {**bound(bare), **unbound_b()}) == A


def test_a_forged_worktrees_entry_without_a_back_pointer_is_no_tree(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    """A tree cannot borrow the bound bare repository by naming a git dir below it."""
    forged = bare / "worktrees" / "forged"
    shutil.copytree(gitdir_of_worktree(bare), forged)
    (forged / "gitdir").unlink()
    thief = tmp_path / "thief"
    thief.mkdir()
    (thief / ".git").write_text(f"gitdir: {forged}\n", encoding="utf-8")
    with pytest.raises(VerifyctlError) as caught:
        repo_id(thief, bound(bare))
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE


def test_a_forged_worktrees_entry_pointing_at_another_tree_is_no_tree(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    forged = bare / "worktrees" / "forged"
    shutil.copytree(gitdir_of_worktree(bare), forged)
    thief = tmp_path / "thief"
    thief.mkdir()
    (forged / "gitdir").write_text(f"{tmp_path / 'elsewhere' / '.git'}\n", encoding="utf-8")
    (thief / ".git").write_text(f"gitdir: {forged}\n", encoding="utf-8")
    with pytest.raises(VerifyctlError) as caught:
        repo_id(thief, bound(bare))
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE


def test_a_tree_cannot_borrow_the_bare_binding_by_pointing_at_it(
    bare: Path, tmp_path: Path
) -> None:
    thief = tmp_path / "thief"
    thief.mkdir()
    (thief / ".git").write_text(f"gitdir: {bare}\n", encoding="utf-8")
    with pytest.raises(VerifyctlError):
        repo_id(thief, bound(bare))


# --- what is not a bare repository fails closed ---


def test_a_dot_git_entry_beside_the_bare_shape_is_read_as_before(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    """With any ``.git`` entry only the old ``.git`` logic applies; the bare shape is read only
    when there is none. A session that writes ``<bare>/.git`` can repoint the binding (documented,
    same class as the #69 cases); a symlink, fifo, dangling or garbage entry fails closed."""
    other = tmp_path / "other-gitdir"
    shutil.copytree(bare, other)
    git(tmp_path, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    for how in ("file", "dir", "symlink", "dangling", "garbage", "fifo"):
        dot_git = bare / ".git"
        if dot_git.is_symlink() or dot_git.is_file():
            dot_git.unlink()
        elif dot_git.is_dir():
            shutil.rmtree(dot_git)
        if how == "file":
            dot_git.write_text(f"gitdir: {other}\n", encoding="utf-8")
        elif how == "dir":
            shutil.copytree(bare / "refs", dot_git)
        elif how == "symlink":
            dot_git.symlink_to(other)
        elif how == "dangling":
            dot_git.write_text(f"gitdir: {tmp_path / 'nowhere'}\n", encoding="utf-8")
        elif how == "garbage":
            dot_git.write_text("not a pointer\n", encoding="utf-8")
        else:
            os.mkfifo(dot_git)
        found = tree.bound_common_dir(str(bare))
        if how == "file":
            assert found == (tree.Binding.FOUND, tree._dir_id(str(other))), how
        elif how == "dir":
            assert found == (tree.Binding.FOUND, tree._dir_id(str(dot_git))), how
        else:
            assert found == (tree.Binding.UNREADABLE, None), how
            result = identify(linked, {**bound(bare), **unbound_b()})
            assert result.repo_id is None, how
            assert result.note is not None and "cannot be read" in result.note, how


def test_the_git_dir_of_a_linked_worktree_is_not_a_bare_repository(
    bare: Path, linked: Path
) -> None:
    """The clone path equal to ``<bare>/worktrees/<n>``: a ``commondir`` file, no ``objects``."""
    entry = gitdir_of_worktree(bare)
    assert tree.bound_common_dir(str(entry)) == (tree.Binding.UNREADABLE, None)
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    result = identify(linked, {**bound(entry), **unbound_b()})
    assert result.repo_id is None and result.note is not None


def test_a_worktrees_entry_given_objects_and_refs_still_matches_nothing(
    bare: Path, linked: Path
) -> None:
    entry = gitdir_of_worktree(bare)
    (entry / "objects").mkdir()
    (entry / "refs").mkdir(exist_ok=True)
    kind, found = tree.bound_common_dir(str(entry))
    assert kind is tree.Binding.FOUND and found == tree._dir_id(str(entry))
    assert found != tree._dir_id(str(bare))  # it names itself, never the repository it belongs to
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    result = identify(
        linked, {**bound(entry), **unbound_b()}, repo_defaults={"require_clone": True}
    )
    assert result.repo_id is None


@pytest.mark.parametrize(
    "damage",
    [
        "no HEAD",
        "HEAD is a directory",
        "HEAD is a fifo",
        "no objects",
        "objects is a file",
        "no refs",
        "refs is a file",
    ],
)
def test_a_directory_that_is_not_shaped_like_a_git_dir_fails_closed(
    bare: Path, linked: Path, damage: str
) -> None:
    if damage == "no HEAD":
        (bare / "HEAD").unlink()
    elif damage == "HEAD is a directory":
        (bare / "HEAD").unlink()
        (bare / "HEAD").mkdir()
    elif damage == "HEAD is a fifo":
        (bare / "HEAD").unlink()
        os.mkfifo(bare / "HEAD")
    elif damage == "no objects":
        shutil.rmtree(bare / "objects")
    elif damage == "objects is a file":
        shutil.rmtree(bare / "objects")
        (bare / "objects").write_text("x", encoding="utf-8")
    elif damage == "no refs":
        shutil.rmtree(bare / "refs")
    else:
        shutil.rmtree(bare / "refs")
        (bare / "refs").write_text("x", encoding="utf-8")
    assert tree.bound_common_dir(str(bare)) == (tree.Binding.UNREADABLE, None)


def test_a_plain_directory_and_a_subdirectory_of_a_work_tree_fail_closed(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "readme").write_text("x", encoding="utf-8")
    main = make_repo(tmp_path / "main")
    sub = main / "sub"
    sub.mkdir()
    (sub / "f").write_text("x", encoding="utf-8")
    for clone in (plain, sub):
        assert tree.bound_common_dir(str(clone)) == (tree.Binding.UNREADABLE, None)


def test_the_git_dir_of_a_non_bare_checkout_is_not_a_bare_repository(tmp_path: Path) -> None:
    """A non-bare repository mistaken for a bare one: its ``.git`` directory named as the clone
    stays unreadable, also through a link (bind the checkout)."""
    main = make_repo(tmp_path / "main")
    commit_all(main)
    (tmp_path / "alias").symlink_to(main / ".git")
    for clone in (main / ".git", tmp_path / "alias"):
        assert tree.bound_common_dir(str(clone)) == (tree.Binding.UNREADABLE, None)


def test_a_bare_looking_core_setting_does_not_change_the_reading(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    """``core.bare`` is never read: a non-bare repository that says ``bare = true`` is read by its
    ``.git`` entry, a bare one that says ``bare = false`` by its shape."""
    git(bare, "config", "core.bare", "false")
    assert tree.bound_common_dir(str(bare)) == (tree.Binding.FOUND, tree._dir_id(str(bare)))
    main = make_repo(tmp_path / "main")
    commit_all(main)
    git(main, "config", "core.bare", "true")
    assert tree.bound_common_dir(str(main)) == (
        tree.Binding.FOUND,
        tree._dir_id(str(main / ".git")),
    )


def test_a_work_tree_that_holds_files_named_like_a_git_dir_binds_as_before(
    tmp_path: Path,
) -> None:
    """A checkout with ``HEAD``, ``objects/`` and ``refs/`` at its root beside its ``.git``
    directory is read by ``.git`` alone, as on 1.0: found, the same common dir, the same id."""
    main = make_repo(tmp_path / "main")
    commit_all(main)
    git(main, "remote", "add", "origin", A_URL)
    before = tree.bound_common_dir(str(main))
    assert before == (tree.Binding.FOUND, tree._dir_id(str(main / ".git")))
    (main / "HEAD").write_text("ref: refs/heads/x\n", encoding="utf-8")
    (main / "objects").mkdir()
    (main / "refs").mkdir()
    assert tree.bound_common_dir(str(main)) == before
    git(main, "remote", "set-url", "origin", B_URL)
    result = identify(main, {**bound(main), **unbound_b()})
    assert result.repo_id == A


def test_files_named_like_a_git_dir_do_not_shed_a_bound_checkout_binding(tmp_path: Path) -> None:
    """``touch HEAD; mkdir objects refs`` in a bound work tree still matches its worktrees."""
    main = make_repo(tmp_path / "main")
    commit_all(main)
    side = tmp_path / "side"
    git(main, "worktree", "add", "-q", str(side), "-b", "side")
    git(main, "remote", "add", "origin", B_URL)
    repos = {**bound(main), **unbound_b()}
    assert repo_id(side, repos) == A
    (main / "HEAD").write_text("x\n", encoding="utf-8")
    (main / "objects").mkdir()
    (main / "refs").mkdir()
    assert repo_id(side, repos) == A
    assert repo_id(main, repos) == A


def test_a_dot_git_file_beside_the_shape_reads_the_pointer(tmp_path: Path) -> None:
    main = make_repo(tmp_path / "main")
    commit_all(main)
    moved = tmp_path / "moved-gitdir"
    shutil.move(str(main / ".git"), str(moved))
    (main / ".git").write_text(f"gitdir: {moved}\n", encoding="utf-8")
    (main / "HEAD").write_text("x\n", encoding="utf-8")
    (main / "objects").mkdir()
    (main / "refs").mkdir()
    assert tree.bound_common_dir(str(main)) == (tree.Binding.FOUND, tree._dir_id(str(moved)))


# --- missing, empty, several entries ---


def test_a_missing_or_empty_bare_clone_only_warns(bare: Path, linked: Path, tmp_path: Path) -> None:
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    empty = tmp_path / "mount.git"
    empty.mkdir()
    for clone in (tmp_path / "nothing.git", empty):
        assert tree.bound_common_dir(str(clone)) == (tree.Binding.MISSING, None)
        assert repo_id(linked, {**unbound_b(), "local/x": {"clone": str(clone)}}) == B


def test_an_unreadable_bound_bare_clone_fails_closed(bare: Path, linked: Path) -> None:
    git(bare, "config", "--file", str(bare / "config"), "remote.origin.url", B_URL)
    (bare / "HEAD").unlink()
    result = identify(linked, {**bound(bare), **unbound_b()})
    assert result.repo_id is None
    assert result.note is not None and "cannot be read" in result.note


def test_two_bound_entries_matching_one_tree_are_invalid(
    bare: Path, linked: Path, tmp_path: Path
) -> None:
    repos = {**bound(bare), B: {"enabled": True, "clone": str(linked)}}
    with pytest.raises(VerifyctlError) as caught:
        repo_id(linked, repos)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    link = tmp_path / "again.git"
    link.symlink_to(bare)
    with pytest.raises(VerifyctlError) as caught:
        repo_id(linked, {**bound(bare), B: {"enabled": True, "clone": str(link)}})
    assert caught.value.code is ErrorCode.INVALID_CONFIG


def test_a_local_entry_with_a_bare_clone_wins_over_a_bound_one(bare: Path, linked: Path) -> None:
    repos = {**bound(bare), "local/mine": {"clone": str(bare)}}
    assert repo_id(linked, repos) == "local/mine"


def test_require_clone_counts_an_unbound_entry_as_absent_beside_a_bare_binding(
    bare: Path, linked: Path
) -> None:
    other = {B: {"enabled": True}}
    assert repo_id(linked, {**bound(bare), **other}, repo_defaults={"require_clone": True}) == A
