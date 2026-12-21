"""Locating the working tree without git discovery (interface.md, Working tree)."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import hard_git
from verifyctl import tree
from verifyctl.errors import ErrorCode, RefusalReason, VerifyctlError


def locate(start: Path | str, **kwargs) -> tree.WorkTree:
    return tree.locate(str(start), hard_git(), **kwargs)


def refused(start: Path | str, code: ErrorCode = ErrorCode.NOT_A_WORK_TREE) -> VerifyctlError:
    with pytest.raises(VerifyctlError) as caught:
        locate(start)
    assert caught.value.code is code, caught.value.message
    return caught.value


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = make_repo(tmp_path / "repo")
    (path / "sub" / "deeper").mkdir(parents=True)
    (path / "sub" / "file").write_text("x")
    commit_all(path)
    return path


@pytest.mark.parametrize("start", ["", "sub", "sub/deeper", "sub/file"])
def test_walks_up_to_the_git_entry(repo: Path, start: str) -> None:
    root = str(repo.resolve())
    dot_git = f"{root}/.git"
    assert locate(repo / start) == tree.WorkTree(root, dot_git, dot_git)


def test_a_symlinked_start_gives_the_canonical_root(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(repo / "sub")
    assert locate(tmp_path / "link").root == str(repo.resolve())


def test_a_relative_start_is_taken_from_the_current_directory(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo / "sub")
    assert locate(".").root == str(repo.resolve())


@pytest.mark.parametrize("start", ["/nonexistent-verifyctl/x", "a\0b", ""])
def test_a_missing_start_is_a_usage_error(start: str) -> None:
    refused(start, ErrorCode.USAGE)


def test_a_deleted_current_directory_is_not_a_work_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "doomed").mkdir()
    monkeypatch.chdir(tmp_path / "doomed")
    (tmp_path / "doomed").rmdir()
    refused(".")


def test_outside_any_repository(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    refused(tmp_path / "plain")


@pytest.mark.parametrize("inside", [".git", ".git/objects", ".git/refs/heads"])
def test_inside_a_git_dir(repo: Path, inside: str) -> None:
    refused(repo / inside)


def test_a_bare_repository(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "--bare", "bare.git")
    refused(tmp_path / "bare.git")
    refused(tmp_path / "bare.git" / "objects")


@pytest.mark.parametrize("relative", [False, True])
def test_a_linked_worktree(repo: Path, tmp_path: Path, relative: bool) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"))
    admin = repo.resolve() / ".git" / "worktrees" / "linked"
    if relative:  # newer git can write relative pointers
        dot_git = tmp_path / "linked" / ".git"
        dot_git.write_text(f"gitdir: {os.path.relpath(admin, tmp_path / 'linked')}\n")
        (admin / "gitdir").write_text(os.path.relpath(dot_git, admin) + "\n")
    found = locate(tmp_path / "linked")
    assert found.root == str((tmp_path / "linked").resolve())
    assert found.git_dir == str(admin)
    assert found.common_dir == str(repo.resolve() / ".git")


def test_a_copy_of_a_linked_worktree_is_not_accepted(repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"))
    shutil.copytree(tmp_path / "linked", tmp_path / "copy")
    refused(tmp_path / "copy")


def test_a_git_file_borrowing_a_repository_is_not_accepted(repo: Path, tmp_path: Path) -> None:
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    refused(planted)


def test_a_git_symlink_is_not_accepted(repo: Path, tmp_path: Path) -> None:
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / ".git").symlink_to(repo / ".git")
    refused(planted)


def test_a_commondir_in_a_git_directory_is_not_accepted(repo: Path, tmp_path: Path) -> None:
    other = make_repo(tmp_path / "other")
    (other / ".git" / "commondir").write_text(str(repo / ".git") + "\n")
    refused(other)


def test_a_worktree_admin_dir_must_be_under_its_common_dir(repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"))
    moved = tmp_path / "admin"
    shutil.copytree(repo / ".git" / "worktrees" / "linked", moved)
    (moved / "commondir").write_text(str(repo / ".git") + "\n")
    (tmp_path / "linked" / ".git").write_text(f"gitdir: {moved}\n")
    refused(tmp_path / "linked")


@pytest.mark.parametrize(
    "content",
    [b"", b"\n", b"gitdir:\n", b"gitdir: \n", b"nonsense\n", b"gitdir: a\0b\n",
     b"gitdir: " + b"x" * 70000, b"gitdir: /nonexistent\n", b"gitdir: .\n", b"gitdir: \xff\n"],
)  # fmt: skip
def test_a_malformed_git_file(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / ".git").write_bytes(content)
    refused(tmp_path / "t")


def test_a_git_fifo_is_not_opened(tmp_path: Path) -> None:
    (tmp_path / "t").mkdir()
    os.mkfifo(tmp_path / "t" / ".git")
    refused(tmp_path / "t")


def test_an_empty_git_directory(tmp_path: Path) -> None:
    (tmp_path / "t" / ".git").mkdir(parents=True)
    refused(tmp_path / "t")


def add_submodule(repo: Path, tmp_path: Path) -> Path:
    source = make_repo(tmp_path / "source")
    commit_all(source)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "mod")
    return repo / "mod"


def test_a_submodule(repo: Path, tmp_path: Path) -> None:
    module = add_submodule(repo, tmp_path)
    found = locate(module)
    assert found.root == str(module.resolve())
    assert found.git_dir == found.common_dir == str(repo.resolve() / ".git" / "modules" / "mod")


def test_a_copy_of_a_submodule_pointer_is_not_accepted(repo: Path, tmp_path: Path) -> None:
    add_submodule(repo, tmp_path)
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / ".git").write_text(f"gitdir: {repo / '.git' / 'modules' / 'mod'}\n")
    refused(planted)


def test_a_separate_git_dir_needs_core_worktree(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "--separate-git-dir", str(tmp_path / "gd"), "work")
    refused(tmp_path / "work")
    git(tmp_path / "work", "config", "core.worktree", str(tmp_path / "work"))
    assert locate(tmp_path / "work").git_dir == str((tmp_path / "gd").resolve())


def test_the_core_worktree_of_a_git_directory_is_ignored(repo: Path, tmp_path: Path) -> None:
    git(repo, "config", "core.worktree", str(tmp_path))
    assert locate(repo).root == str(repo.resolve())


@pytest.mark.parametrize("which", ["root", "git_dir", "common_dir"])
def test_another_users_directory_is_refused(repo: Path, tmp_path: Path, which: str) -> None:
    git(repo, "worktree", "add", "-q", str(tmp_path / "linked"))
    foreign = getattr(locate(tmp_path / "linked"), which)
    with pytest.raises(VerifyctlError) as caught:
        locate(
            tmp_path / "linked",
            owner_of=lambda path: os.geteuid() + (1 if path == foreign else 0),
        )
    assert caught.value.code is ErrorCode.REFUSED
    assert caught.value.reason is RefusalReason.UNTRUSTED_TREE


def test_unusual_directory_names(tmp_path: Path) -> None:
    base = Path(os.fsdecode(os.fsencode(tmp_path) + b"/-a b\n'\"\xff"))
    repo = make_repo(base)
    commit_all(repo)
    git(repo, "worktree", "add", "-q", "-b", "odd", str(tmp_path / "-l\nk"))
    assert locate(tmp_path / "-l\nk").common_dir == str(repo.resolve() / ".git")
