"""Changed-file detection against real git (interface.md, Changed files)."""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import detect, open_tree
from verifyctl import changes
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import Completed, SubprocessGateway


def write(root: Path, name: str | bytes, content: str = "x\n") -> None:
    path = Path(os.fsdecode(os.path.join(os.fsencode(root), os.fsencode(name))))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def bad_base(repo: Path, ref: str) -> str:
    with pytest.raises(VerifyctlError) as caught:
        detect(repo, ref)
    assert caught.value.code is ErrorCode.BAD_BASE, caught.value.message
    return caught.value.message


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = make_repo(tmp_path / "repo")
    for name in ("keep", "edit", "gone", "old", "dir/nested"):
        write(path, name, f"{name}\n" * 3)
    write(path, ".gitignore", "*.ignored\n")
    commit_all(path)
    return path


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").decode().strip()


def test_a_clean_tree(repo: Path) -> None:
    found = detect(repo)
    assert found.paths == ()
    assert not found.dirty
    assert found.head == head(repo)
    assert found.base == changes.Base("HEAD", head(repo), head(repo))


def test_staged_unstaged_untracked_and_ignored(repo: Path) -> None:
    write(repo, "staged", "s")
    git(repo, "add", "staged")
    write(repo, "edit", "changed")
    (repo / "gone").unlink()
    write(repo, "new/untracked")
    write(repo, "x.ignored")
    found = detect(repo)
    assert found.paths == (b"edit", b"gone", b"new/untracked", b"staged")
    assert found.dirty


def test_a_rename_lists_both_names(repo: Path) -> None:
    git(repo, "mv", "old", "renamed")
    assert detect(repo).paths == (b"old", b"renamed")
    git(repo, "config", "status.renames", "true")
    assert detect(repo).paths == (b"old", b"renamed")


def test_a_staged_change_undone_in_the_worktree_is_listed(repo: Path) -> None:
    write(repo, "edit", "changed")
    git(repo, "add", "edit")
    write(repo, "edit", "edit\n" * 3)
    assert detect(repo).paths == (b"edit",)


def test_a_staged_deletion_and_a_staged_mode_change(repo: Path) -> None:
    git(repo, "rm", "-q", "--cached", "gone")
    (repo / "keep").chmod(0o755)
    git(repo, "add", "keep")
    assert detect(repo).paths == (b"gone", b"keep")


def test_intent_to_add(repo: Path) -> None:
    write(repo, "later")
    git(repo, "add", "-N", "later")
    assert detect(repo).paths == (b"later",)


def test_unmerged_entries(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "other")
    write(repo, "edit", "theirs")
    commit_all(repo)
    git(repo, "checkout", "-q", "main")
    write(repo, "edit", "ours")
    commit_all(repo)
    argv = ("git", "merge", "-q", "other")
    merge = SubprocessGateway().run(argv, env=os.environ, cwd=str(repo), timeout=60)
    assert merge.returncode == 1
    write(repo, "edit", "ours")  # the worktree agrees with HEAD; only the index is unmerged
    _, git_at = open_tree(repo)
    assert changes.worktree_state(git_at, head(repo)).staged == {b"edit"}
    assert detect(repo).paths == (b"edit",)


def test_committed_changes_since_the_base(repo: Path) -> None:
    start = head(repo)
    git(repo, "mv", "old", "renamed")
    write(repo, "edit", "changed")
    git(repo, "rm", "-q", "gone")
    (repo / "keep").chmod(0o755)
    commit_all(repo)
    assert detect(repo).paths == ()
    found = detect(repo, start)
    assert found.paths == (b"edit", b"gone", b"keep", b"old", b"renamed")
    assert not found.dirty
    assert found.base == changes.Base(start, start, start)


def test_the_comparison_point_is_the_merge_base(repo: Path) -> None:
    fork = head(repo)
    git(repo, "checkout", "-q", "-b", "side")
    write(repo, "side-only")
    commit_all(repo)
    git(repo, "checkout", "-q", "main")
    write(repo, "main-only")
    tip = commit_all(repo)
    found = detect(repo, "side")
    assert found.paths == (b"main-only",)
    assert found.base is not None
    assert found.base.merge_base == fork
    assert found.base.commit != fork
    assert found.head == tip


def test_multiple_merge_bases_take_the_first(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "a")
    write(repo, "from-a")
    a = commit_all(repo)
    git(repo, "checkout", "-q", "main")
    write(repo, "from-b")
    b = commit_all(repo)
    git(repo, "merge", "-q", "--no-ff", "-m", "m1", a)
    git(repo, "checkout", "-q", "a")
    git(repo, "merge", "-q", "--no-ff", "-m", "m2", b)
    bases = git(repo, "merge-base", "--all", "main", "a").decode().split()
    assert len(bases) == 2
    found = detect(repo, "main")
    assert found.base is not None
    assert found.base.merge_base == git(repo, "merge-base", "main", "a").decode().strip()


@pytest.mark.parametrize(
    "ref",
    ["nope", "", "--all", "--help", "-1", "HEAD~99", "HEAD@{99}", "HEAD:edit", "a\0b",
     "$(touch x)", "HEAD HEAD", "ü" * 3, "x" * 5000],
)  # fmt: skip
def test_a_ref_that_is_not_a_commit(repo: Path, ref: str) -> None:
    bad_base(repo, ref)


def test_a_tree_object_is_not_a_base(repo: Path) -> None:
    bad_base(repo, git(repo, "rev-parse", "HEAD^{tree}").decode().strip())


def test_unrelated_histories(repo: Path) -> None:
    git(repo, "checkout", "-q", "--orphan", "lonely")
    commit_all(repo, "lonely")
    assert "no merge base" in bad_base(repo, "main")


def test_no_commit(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "unborn")
    write(repo, "staged")
    git(repo, "add", "staged")
    write(repo, "added-then-gone")
    git(repo, "add", "added-then-gone")
    (repo / "added-then-gone").unlink()
    write(repo, "untracked")
    found = detect(repo)
    assert found.head is None
    assert found.base is None
    assert found.dirty
    assert found.paths == (b"added-then-gone", b"staged", b"untracked")
    bad_base(repo, "main")


UNUSUAL = [
    b"-leading-dash", b"--all", b"new\nline", b"tab\there", b"quo\"te'", b"back\\slash",
    b"spa ce ", b"not-utf8-\xff\xfe", "uni\u00e9\u202e".encode(), b"? question", b"1 one",
    b"# hash", b"dir with space/u nmerged", b":(glob)*",
]  # fmt: skip


@pytest.mark.parametrize("stage", ["untracked", "staged", "unstaged", "committed"])
def test_unusual_names(repo: Path, stage: str) -> None:
    start = head(repo)
    for name in UNUSUAL:
        write(repo, name)
    if stage == "staged":
        git(repo, "add", "-A")
    elif stage in ("unstaged", "committed"):
        commit_all(repo)
        if stage == "unstaged":
            start = head(repo)
            for name in UNUSUAL:
                write(repo, name, "changed")
    assert detect(repo, start).paths == tuple(sorted(UNUSUAL))


def test_repository_status_settings_change_nothing(repo: Path) -> None:
    for key, value in [
        ("status.showUntrackedFiles", "no"),
        ("status.relativePaths", "false"),
        ("status.showStash", "true"),
        ("status.branch", "true"),
        ("diff.ignoreSubmodules", "all"),
        ("core.quotePath", "true"),
    ]:
        git(repo, "config", key, value)
    write(repo, "edit", "stashed")
    git(repo, "stash", "-q")
    write(repo, "a/b")
    assert detect(repo).paths == (b"a/b",)


def test_the_default_user_ignore_file_applies(repo: Path, isolated_env: Path) -> None:
    write(isolated_env, ".config/git/ignore", "mine\n")
    write(repo, "mine")
    assert detect(repo).paths == ()


def test_the_global_config_is_not_read(repo: Path, isolated_env: Path) -> None:
    write(isolated_env, "excludes", "hidden\n")
    with (isolated_env / ".gitconfig").open("a") as handle:
        handle.write(f"[core]\n\texcludesFile = {isolated_env / 'excludes'}\n")
    write(repo, "hidden")
    assert detect(repo).paths == (b"hidden",)


def test_a_nested_repository_is_one_entry(repo: Path) -> None:
    nested = make_repo(repo / "nested")
    write(nested, "inner")
    commit_all(nested)
    git(repo, "worktree", "add", "-q", str(repo / "placed"))
    assert detect(repo).paths == (b"nested/", b"placed/")


def test_submodules(repo: Path, tmp_path: Path) -> None:
    source = make_repo(tmp_path / "source")
    write(source, "inner")
    commit_all(source)
    start = head(repo)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "mod")
    assert detect(repo).paths == (b".gitmodules", b"mod")
    added = commit_all(repo)
    assert detect(repo, start).paths == (b".gitmodules", b"mod")

    write(repo / "mod", "inner", "dirty inside")
    assert detect(repo).paths == ()  # a stated limit
    commit_all(repo / "mod")
    assert detect(repo).paths == ()  # checked out elsewhere, not staged: a stated limit

    # staged, then committed: both seen, also when the repository asks to ignore submodules
    git(repo, "config", "diff.ignoreSubmodules", "all")
    git(repo, "config", "submodule.mod.ignore", "all")
    git(repo, "add", "-f", "mod")
    assert detect(repo).paths == (b"mod",)
    git(repo, "commit", "-q", "--allow-empty", "-m", "bump")
    assert detect(repo, added).paths == (b"mod",)


def test_a_linked_worktree_has_its_own_changes(repo: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "wt", str(linked))
    write(linked, "in-linked")
    write(repo, "in-main")
    assert detect(linked).paths == (b"in-linked",)
    assert detect(repo).paths == (b"in-main",)


def test_a_shallow_clone(repo: Path, tmp_path: Path) -> None:
    write(repo, "edit", "second")
    first = head(repo)
    second = commit_all(repo)
    write(repo, "edit", "third")
    third = commit_all(repo)
    git(tmp_path, "clone", "-q", "--depth", "2", f"file://{repo}", "shallow")
    shallow = tmp_path / "shallow"
    write(shallow, "untracked")
    for ref in ("HEAD", third, "main"):
        assert detect(shallow, ref).paths == (b"untracked",)
    for ref in (second, "HEAD~1"):
        message = bad_base(shallow, ref)
        assert "shallow" in message
        assert "--scope all" in message
        assert "--unshallow" in message
    bad_base(shallow, first)


def test_a_pinned_base_that_head_moved_past_needs_no_history_in_a_shallow_clone(
    repo: Path, tmp_path: Path
) -> None:
    write(repo, "edit", "second")
    commit_all(repo)
    write(repo, "edit", "third")
    commit_all(repo)
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{repo}", "shallow")
    shallow = tmp_path / "shallow"
    pinned = head(shallow)
    write(shallow, "more")
    commit_all(shallow)
    found, repo_git = open_tree(shallow)
    base = changes.resolve_base(repo_git, found, "HEAD", head(shallow), pinned)
    assert base == changes.Base("HEAD", pinned, pinned)
    # a pinned commit that is not an ancestor of HEAD still fails closed
    git(shallow, "checkout", "-q", "-b", "side", "HEAD~1")
    write(shallow, "side")
    side = commit_all(shallow)
    git(shallow, "checkout", "-q", "main")
    with pytest.raises(VerifyctlError) as caught:
        changes.resolve_base(repo_git, found, "side", head(shallow), side)
    assert caught.value.code is ErrorCode.BAD_BASE
    assert "shallow" in caught.value.message


def test_no_remote_and_no_shallow_file_needed(repo: Path) -> None:
    assert git(repo, "remote") == b""
    assert detect(repo, "HEAD").paths == ()


def test_a_planted_shallow_or_replace_ref_does_not_move_the_base(repo: Path) -> None:
    first = head(repo)
    write(repo, "one")
    second = commit_all(repo)
    write(repo, "two")
    commit_all(repo)
    git(repo, "replace", second, first)
    assert detect(repo, first).paths == (b"one", b"two")


def test_nothing_is_written_to_the_index(repo: Path) -> None:
    os.utime(repo / "keep", (1, 1))
    write(repo, "edit", "changed")
    index = repo / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    assert detect(repo).paths == (b"edit",)
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_worktree_state_tells_tracked_from_untracked(repo: Path) -> None:
    _, git_at = open_tree(repo)
    write(repo, "untracked")
    state = changes.worktree_state(git_at, head(repo))
    assert (state.staged, state.unstaged, state.untracked) == (set(), set(), {b"untracked"})
    assert state.dirty
    write(repo, "edit", "changed")
    assert changes.worktree_state(git_at, head(repo)).unstaged == {b"edit"}


def test_a_broken_repository_is_an_internal_error(repo: Path) -> None:
    (repo / ".git" / "index").write_bytes(b"garbage")
    with pytest.raises(VerifyctlError) as caught:
        detect(repo)
    assert caught.value.code is ErrorCode.INTERNAL


def test_the_base_file(repo: Path) -> None:
    write(repo, ".verifyctl.yaml", "version: 1\n")
    commit = commit_all(repo)
    _, git_at = open_tree(repo)
    write(repo, ".verifyctl.yaml", "version: 2\n")
    assert changes.base_file(git_at, commit, ".verifyctl.yaml") == b"version: 1\n"
    assert changes.base_file(git_at, commit, "missing") is None
    assert changes.base_file(git_at, commit, "dir") is None


@pytest.mark.parametrize("size", [256 * 1024, 256 * 1024 + 1])
def test_the_base_file_size_limit(repo: Path, size: int) -> None:
    write(repo, "big", "a" * size)
    commit = commit_all(repo)
    _, git_at = open_tree(repo)
    content = changes.base_file(git_at, commit, "big")
    assert content == (b"a" * size if size <= changes.BASE_FILE_LIMIT else None)


def test_a_symlinked_base_file_is_unreadable(repo: Path) -> None:
    (repo / "link").symlink_to("keep")
    commit = commit_all(repo)
    _, git_at = open_tree(repo)
    assert changes.base_file(git_at, commit, "link") is None


def test_a_missing_blob_is_unreadable(repo: Path) -> None:
    write(repo, "lost", "lost content\n")
    commit = commit_all(repo)
    sha = git(repo, "rev-parse", "HEAD:lost").decode().strip()
    (repo / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    _, git_at = open_tree(repo)
    assert changes.base_file(git_at, commit, "lost") is None


def test_is_ancestor(repo: Path) -> None:
    first = head(repo)
    second = commit_all(repo)
    _, git_at = open_tree(repo)
    assert git_at.is_ancestor(first, second)
    assert not git_at.is_ancestor(second, first)
    assert not git_at.is_ancestor("1" * 40, second)


def test_the_changed_file_list(tmp_path: Path) -> None:
    target = tmp_path / "changed-files"
    changes.write_changed_files(str(target), [b"-a", b"b\nc", b"\xff"])
    assert target.read_bytes() == b"-a\0b\nc\0\xff\0"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        changes.write_changed_files(str(target), [])


def test_an_empty_changed_file_list(tmp_path: Path) -> None:
    changes.write_changed_files(str(tmp_path / "none"), [])
    assert (tmp_path / "none").read_bytes() == b""


def test_a_sha256_repository(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "--object-format=sha256", "sha256")
    repo = tmp_path / "sha256"
    write(repo, "file")
    first = commit_all(repo)
    write(repo, "more")
    commit_all(repo)
    found = detect(repo, first)
    assert len(first) == 64
    assert found.paths == (b"more",)


def add_module(repo: Path, tmp_path: Path, name: str = "mod") -> None:
    source = make_repo(tmp_path / "source")
    write(source, "inner")
    commit_all(source)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), name)
    commit_all(repo)


def remove(path: Path) -> None:
    shutil.rmtree(path)


def replace_with_file(path: Path) -> None:
    shutil.rmtree(path)
    path.write_text("x")


def replace_with_symlink(path: Path) -> None:
    moved = path.parent.parent / "moved-away"
    path.rename(moved)
    path.symlink_to(moved)


def drop_git_entry(path: Path) -> None:
    (path / ".git").unlink()


@pytest.mark.parametrize(
    "damage", [remove, replace_with_file, replace_with_symlink, drop_git_entry]
)
def test_a_damaged_submodule_is_listed(
    repo: Path, tmp_path: Path, damage: Callable[[Path], None]
) -> None:
    add_module(repo, tmp_path)
    damage(repo / "mod")
    found = detect(repo)
    assert b"mod" in found.paths
    assert found.dirty


@pytest.mark.parametrize("parent", ["symlink", "file", "missing"])
def test_a_submodule_under_a_replaced_parent_is_listed(
    repo: Path, tmp_path: Path, parent: str
) -> None:
    add_module(repo, tmp_path, "libs/mod")
    (repo / "libs").rename(tmp_path / "moved")
    if parent == "symlink":
        (repo / "libs").symlink_to(tmp_path / "moved")
    elif parent == "file":
        (repo / "libs").write_text("x")
    found = detect(repo)
    assert b"libs/mod" in found.paths
    assert found.dirty


def test_an_initialised_or_empty_submodule_is_not_listed(repo: Path, tmp_path: Path) -> None:
    add_module(repo, tmp_path)
    assert detect(repo).paths == ()
    git(repo, "submodule", "deinit", "-q", "-f", "mod")
    assert list((repo / "mod").iterdir()) == []
    assert detect(repo).paths == ()
    assert not detect(repo).dirty


def test_a_sparse_checkout_lists_an_absent_submodule(repo: Path, tmp_path: Path) -> None:
    add_module(repo, tmp_path, "dir/mod")
    write(repo, "kept/file")
    commit_all(repo)
    git(repo, "clone", "-q", "--no-checkout", str(repo), str(tmp_path / "sparse"))
    sparse = tmp_path / "sparse"
    git(sparse, "sparse-checkout", "init", "--cone")
    git(sparse, "sparse-checkout", "set", "kept")
    git(sparse, "checkout", "-q", "main")
    assert not (sparse / "dir").exists()
    assert detect(sparse).paths == (b"dir/mod",)  # the stated limit: cannot be told apart


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
@pytest.mark.parametrize("mode", [0o000, 0o111])
def test_an_unreadable_directory_is_internal(repo: Path, mode: int) -> None:
    write(repo, "u/x.py")
    (repo / "u").chmod(mode)
    try:
        with pytest.raises(VerifyctlError) as caught:
            detect(repo)
    finally:
        (repo / "u").chmod(0o755)
    assert caught.value.code is ErrorCode.INTERNAL
    assert "Permission denied" not in caught.value.message


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches any directory")
@pytest.mark.parametrize("mode", [0o444, 0o600])
def test_a_change_under_a_directory_without_search_is_internal(repo: Path, mode: int) -> None:
    """git status exits 0 and leaves the change out; only its standard error says so."""
    write(repo, "dir/nested", "changed")
    (repo / "dir").chmod(mode)
    try:
        with pytest.raises(VerifyctlError) as caught:
            detect(repo)
    finally:
        (repo / "dir").chmod(0o755)
    assert caught.value.code is ErrorCode.INTERNAL
    assert "Permission denied" not in caught.value.message
    assert "nested" not in caught.value.message


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
@pytest.mark.parametrize("mode", [0o000, 0o444, 0o600])
def test_an_unreadable_ignored_directory_stays_clean(repo: Path, mode: int) -> None:
    write(repo, "cache.ignored/file")
    (repo / "cache.ignored").chmod(mode)
    try:
        found = detect(repo)
    finally:
        (repo / "cache.ignored").chmod(0o755)
    assert found.paths == ()
    assert not found.dirty


def break_ref(repo: Path, content: str) -> None:
    (repo / ".git" / "refs" / "heads" / "main").write_text(content)


@pytest.mark.parametrize("kind", ["blob", "tree"])
def test_a_head_that_is_not_a_commit_is_internal(repo: Path, kind: str) -> None:
    spec = "HEAD:edit" if kind == "blob" else "HEAD^{tree}"
    break_ref(repo, git(repo, "rev-parse", spec).decode())
    with pytest.raises(VerifyctlError) as caught:
        detect(repo)
    assert caught.value.code is ErrorCode.INTERNAL


def internal(start: Path) -> None:
    with pytest.raises(VerifyctlError) as caught:
        detect(start)
    assert caught.value.code is ErrorCode.INTERNAL, caught.value.message


@pytest.mark.parametrize("index", ["kept", "emptied"])
@pytest.mark.parametrize("content", ["garbage\n", "zzz", ""])
def test_a_silently_broken_head_is_internal(repo: Path, content: str, index: str) -> None:
    """git reports these like an unborn branch, but the ref is there."""
    if index == "emptied":
        git(repo, "rm", "-rqf", ".")
    break_ref(repo, content)
    internal(repo)


def test_a_broken_packed_head_is_internal(repo: Path) -> None:
    git(repo, "rm", "-rqf", ".")
    (repo / ".git" / "refs" / "heads" / "main").unlink()
    packed = "# pack-refs with: peeled fully-peeled sorted \n" + "0" * 40 + " refs/heads/main\n"
    (repo / ".git" / "packed-refs").write_text(packed)
    internal(repo)


def reftable_repo(path: Path) -> Path:
    path.mkdir()
    done = SubprocessGateway().run(
        ("git", "init", "-q", "-b", "main", "--ref-format=reftable"),
        env=os.environ,
        cwd=str(path),
        timeout=60,
    )
    if done.returncode != 0:
        unsupported = re.search(rb"unknown option|ref.?format", done.stderr, re.IGNORECASE)
        if git_version() < (2, 45) or unsupported:
            pytest.skip("this git has no reftable support (2.45 or later)")
        pytest.fail(f"git init failed: {done.stderr!r}")
    return path


def git_version() -> tuple[int, ...]:
    done = SubprocessGateway().run(("git", "--version"), env=os.environ, cwd=".", timeout=15)
    match = re.search(rb"(\d+)\.(\d+)", done.stdout)
    return (int(match[1]), int(match[2])) if match else (0,)


def test_an_unborn_reftable_branch_has_no_commit(tmp_path: Path) -> None:
    assert_unborn(reftable_repo(tmp_path / "unborn"))


@pytest.mark.parametrize("damage", ["garbage", "truncated", "empty", "missing"])
def test_a_broken_reftable_is_internal(tmp_path: Path, damage: str) -> None:
    """git is silent about an unreadable table, and its ``HEAD`` file never names the branch."""
    repo = reftable_repo(tmp_path / "repo")
    write(repo, "f")
    commit_all(repo)
    for table in (repo / ".git" / "reftable").glob("*.ref"):
        if damage == "missing":
            table.unlink()
        else:
            data = {"garbage": b"not a table", "truncated": table.read_bytes()[:40], "empty": b""}
            table.write_bytes(data[damage])
    internal(repo)


@pytest.mark.parametrize("flip", [0x9A, 0xFF, 0x01, 0x7F])
def test_a_damaged_reftable_that_garbles_the_branch_name_is_internal(
    tmp_path: Path, flip: int
) -> None:
    """One damaged byte in the table can make git print a garbled name and exit 0."""
    repo = reftable_repo(tmp_path / "repo")
    write(repo, "f")
    commit_all(repo)
    (table,) = (repo / ".git" / "reftable").glob("*.ref")
    data = bytearray(table.read_bytes())
    at = data.index(b"refs/heads/main") + len(b"refs/h")  # inside the symref target of HEAD
    data[at] = flip
    table.write_bytes(bytes(data))
    internal(repo)


def test_a_head_naming_the_reftable_stub_in_a_files_repository_is_internal(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/.invalid\n")
    internal(repo)


@pytest.mark.parametrize(
    "target",
    [
        b"refs/../x",
        b"heads/main",
        b"refs/a b",
        b"refs/x\x01y",
        b"refs/x\x7fy",
        b"refs/x.lock",
        b"refs/a/.hidden",
        b"refs/a//b",
        b"refs/a/",
        b"refs/a.",
        b"refs/a..b",
        b"refs/a@{b",
        b"refs/a~b",
        b"refs/a^b",
        b"refs/a:b",
        b"refs/a?b",
        b"refs/a*b",
        b"refs/a[b",
        b"refs/a\\b",
        b"refs/h\x9aads/main",
        b"refs/heads/.invalid",
        b"",
    ],
)
def test_a_reftable_branch_name_that_is_not_a_legal_ref_is_internal(
    tmp_path: Path, target: bytes
) -> None:
    repo = make_repo(tmp_path / "repo")
    _, git_at = open_tree(repo)
    git_at._read = lambda *args: Completed(0, target + b"\n", b"")  # type: ignore[method-assign]
    with pytest.raises(VerifyctlError) as caught:
        git_at._require_reftable_head()
    assert caught.value.code is ErrorCode.INTERNAL


def test_a_legal_reftable_branch_name_is_accepted(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    _, git_at = open_tree(repo)
    name = "refs/heads/feat/\u00e9t\u00e9-1".encode()
    git_at._read = lambda *args: Completed(0, name + b"\n", b"")  # type: ignore[method-assign]
    git_at._require_reftable_head()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads anything")
@pytest.mark.parametrize("name", ["refs/heads", "refs/heads/main"])
def test_an_unreadable_head_ref_is_internal(repo: Path, name: str) -> None:
    git(repo, "rm", "-rqf", ".")
    target = repo / ".git" / name
    mode = stat.S_IMODE(target.stat().st_mode)
    target.chmod(0o000)
    try:
        internal(repo)
    finally:
        target.chmod(mode)


@pytest.mark.parametrize("fifo", ["packed-refs", "refs/heads/unborn"])
def test_a_fifo_where_a_ref_would_be_does_not_block(tmp_path: Path, fifo: str) -> None:
    repo = make_repo(tmp_path / "unborn")
    git(repo, "symbolic-ref", "HEAD", "refs/heads/unborn")
    _, git_at = open_tree(repo)
    os.mkfifo(repo / ".git" / fifo)
    with pytest.raises(VerifyctlError) as caught:
        git_at._require_unborn()
    assert caught.value.code is ErrorCode.INTERNAL


@pytest.mark.parametrize(
    "content",
    ["1" * 40, "ref: refs/../../outside", "ref: /etc/hostname", "ref: main", "ref: refs//x",
     "ref: refs/heads/a\nb", ""],
)  # fmt: skip
def test_only_a_plain_refs_target_is_an_unborn_branch(tmp_path: Path, content: str) -> None:
    repo = make_repo(tmp_path / "unborn")
    _, git_at = open_tree(repo)
    (repo / ".git" / "HEAD").write_text(content + "\n")
    with pytest.raises(VerifyctlError) as caught:
        git_at._require_unborn()
    assert caught.value.code is ErrorCode.INTERNAL


def assert_unborn(start: Path) -> None:
    found = detect(start)
    assert found.head is None
    assert found.base is None


def test_an_orphan_branch_has_no_commit(repo: Path) -> None:
    git(repo, "pack-refs", "--all")  # other refs are packed; the orphan's is nowhere
    git(repo, "checkout", "-q", "--orphan", "lonely")
    assert_unborn(repo)


def test_an_unborn_branch_beside_a_directory_of_refs_has_no_commit(repo: Path) -> None:
    git(repo, "branch", "topic/one")
    git(repo, "symbolic-ref", "HEAD", "refs/heads/topic")
    assert_unborn(repo)


def test_a_symlinked_head_of_an_unborn_branch(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "unborn")
    (repo / ".git" / "HEAD").unlink()
    (repo / ".git" / "HEAD").symlink_to("refs/heads/main")
    assert_unborn(repo)


@pytest.mark.parametrize("broken", [False, True])
def test_a_linked_worktree_on_an_orphan_branch(repo: Path, tmp_path: Path, broken: bool) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(linked))
    git(linked, "checkout", "-q", "--orphan", "lonely")
    if broken:
        git(linked, "rm", "-rqf", ".")
        (repo / ".git" / "refs" / "heads" / "lonely").write_text("zzz")
        internal(linked)
    else:
        assert_unborn(linked)


@pytest.mark.parametrize("where", ["common", "worktree"])
def test_a_broken_ref_behind_a_linked_worktree(repo: Path, tmp_path: Path, where: str) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "wt", str(linked))
    git(linked, "rm", "-rqf", ".")
    if where == "common":
        (repo / ".git" / "refs" / "heads" / "wt").write_text("zzz")
    else:
        git(linked, "symbolic-ref", "HEAD", "refs/worktree/mine")
        ref = repo / ".git" / "worktrees" / "linked" / "refs" / "worktree" / "mine"
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text("zzz")
    internal(linked)


@pytest.mark.parametrize("name", ["0" * 40, "1" * 40])
def test_a_head_naming_a_missing_object_is_internal(repo: Path, name: str) -> None:
    break_ref(repo, name + "\n")
    with pytest.raises(VerifyctlError) as caught:
        detect(repo)
    assert caught.value.code is ErrorCode.INTERNAL


# --- entries: the paths that stand for a whole directory (#77) ---


def test_entries_are_symlinks_submodules_and_nested_repositories(
    repo: Path, tmp_path: Path
) -> None:
    source = make_repo(tmp_path / "source")
    write(source, "inner")
    commit_all(source)
    start = head(repo)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "mod")
    (repo / "link").symlink_to("keep")
    write(repo, "plain")
    make_repo(repo / "nested")
    found = detect(repo)
    assert found.entries == frozenset({b"mod", b"link", b"nested/"})
    assert set(found.paths) >= {b"plain", b".gitmodules", b"mod", b"link", b"nested/"}
    shutil.rmtree(repo / "nested")
    commit_all(repo)
    assert detect(repo, start).entries == frozenset({b"mod", b"link"})
    assert detect(repo).entries == frozenset()


def test_a_symlink_that_replaces_a_directory_is_an_entry_with_its_deleted_files(
    repo: Path,
) -> None:
    shutil.rmtree(repo / "dir")
    (repo / "dir").symlink_to("keep")
    found = detect(repo)
    assert found.paths == (b"dir", b"dir/nested")
    assert found.entries == frozenset({b"dir"})  # dir/nested is a deleted regular file


def test_a_deleted_symlink_is_still_an_entry(repo: Path) -> None:
    (repo / "link").symlink_to("keep")
    commit_all(repo)
    (repo / "link").unlink()
    assert detect(repo).entries == frozenset({b"link"})


def test_a_symlink_in_the_merge_base_and_gone_at_head_is_an_entry(repo: Path) -> None:
    (repo / "link").symlink_to("keep")
    commit_all(repo)
    start = head(repo)
    (repo / "link").unlink()
    commit_all(repo)
    found = detect(repo, start)
    assert b"link" in found.paths
    assert found.entries == frozenset({b"link"})


def test_a_staged_only_symlink_is_an_entry(repo: Path) -> None:
    (repo / "link").symlink_to("keep")
    git(repo, "add", "link")
    found = detect(repo)
    assert found.paths == (b"link",)
    assert found.entries == frozenset({b"link"})


def test_an_unstaged_symlink_replacing_a_tracked_file_is_an_entry(repo: Path) -> None:
    (repo / "edit").unlink()
    (repo / "edit").symlink_to("keep")
    found = detect(repo)
    assert found.paths == (b"edit",)
    assert found.entries == frozenset({b"edit"})
