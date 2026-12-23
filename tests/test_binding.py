"""Binding an entry to its repository and ``repo_defaults`` (issue #69, design D46).

Real git in scratch repositories under the private HOME and git config of ``isolated_env``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import hard_git
from tests.run_util import configure, verify
from verifyctl import cli, config, declaration, tree
from verifyctl.errors import ErrorCode, ExitCode, VerifyctlError

A = "github.com/example/shop"  # the entry the user binds
B = "github.com/example/other"  # another entry, never bound
A_URL = f"https://{A}.git"
B_URL = f"https://{B}.git"
PASSES = "version: 1\nlite: [{run: [sh, -c, 'echo ran']}]\nfull: []\n"


def load(repos: dict[str, Any], **top: Any) -> config.Config:
    return config.load_config(str(configure(repos, **top)))


def identify(start: Path, repos: dict[str, Any], **top: Any) -> tree.Identity:
    hard = hard_git()
    return tree.identify(tree.locate(str(start), hard), hard, load(repos, **top))


def repo_id(start: Path, repos: dict[str, Any], **top: Any) -> str | None:
    return identify(start, repos, **top).repo_id


@pytest.fixture
def main(tmp_path: Path) -> Path:
    path = make_repo(tmp_path / "main")
    git(path, "remote", "add", "origin", A_URL)
    (path / ".verifyctl.yaml").write_text(PASSES, encoding="utf-8")
    commit_all(path)
    return path


def bound(path: Path, **more: Any) -> dict[str, Any]:
    return {A: {"enabled": True, "clone": str(path), **more}}


def unbound_b() -> dict[str, Any]:
    return {B: {"enabled": True}}


def replace_git_dir(source: Path, thief: Path, url: str) -> None:
    """The session removes ``.git`` and writes a ``.git`` file naming a copy of the git dir with
    its own config: ``core.worktree`` back to the tree and the URL it likes."""
    thief.mkdir()
    copy = thief.parent / f"{thief.name}.gitcopy"
    shutil.copytree(source / ".git", copy)
    git(thief, "config", "--file", str(copy / "config"), "core.worktree", str(thief))
    git(thief, "config", "--file", str(copy / "config"), "remote.origin.url", url)
    (thief / ".git").write_text(f"gitdir: {copy}\n", encoding="utf-8")


# --- a bound tree keeps its entry ---


def test_a_bound_checkout_keeps_its_entry_when_the_url_is_rewritten(main: Path) -> None:
    repos = {**bound(main), **unbound_b()}
    assert repo_id(main, repos) == A
    git(main, "remote", "set-url", "origin", B_URL)
    assert repo_id(main, repos) == A
    git(main, "config", "remote.origin.url", B_URL)
    git(main, "remote", "remove", "origin")
    assert repo_id(main, repos) == A


def test_a_linked_worktree_of_the_bound_checkout_keeps_the_entry(
    main: Path, tmp_path: Path
) -> None:
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    git(main, "remote", "set-url", "origin", B_URL)
    repos = {**bound(main), **unbound_b()}
    assert repo_id(linked, repos) == A
    # and the other way round: the binding names the worktree, the tree is the main checkout
    assert repo_id(main, {**bound(linked), **unbound_b()}) == A


def test_worktree_config_and_git_environment_do_not_change_it(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    git(main, "config", "extensions.worktreeConfig", "true")
    git(linked, "config", "--worktree", "remote.origin.url", B_URL)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.origin.url")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", B_URL)
    repos = {**bound(main), **unbound_b()}
    assert repo_id(linked, repos) == A
    assert repo_id(main, repos) == A


def test_the_commondir_sequence_cannot_shed_the_binding(main: Path, tmp_path: Path) -> None:
    """C1: from a linked worktree, ``echo . > <main>/.git/commondir``."""
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    git(main, "remote", "set-url", "origin", B_URL)
    (main / ".git" / "commondir").write_text(".\n", encoding="utf-8")
    repos = {**bound(main), **unbound_b()}
    assert identify(linked, repos) == tree.Identity(A)
    with pytest.raises(VerifyctlError):  # the main checkout itself is refused as a tree
        tree.locate(str(main), hard_git())
    # a stranger with B's URL is an unbound tree: B without require_clone (documented), else none
    stranger = tmp_path / "stranger"
    git(tmp_path, "clone", "-q", str(main), str(stranger))
    git(stranger, "remote", "set-url", "origin", B_URL)
    assert repo_id(stranger, repos) == B
    assert repo_id(stranger, repos, repo_defaults={"require_clone": True}) is None


@pytest.mark.parametrize("junk", ["commondir", "garbage", "../../nowhere"])
def test_the_commondir_file_of_a_git_directory_is_ignored(
    main: Path, tmp_path: Path, junk: str
) -> None:
    (main / ".git" / "commondir").write_text(f"{junk}\n", encoding="utf-8")
    kind, found = tree.bound_common_dir(str(main))
    assert kind is tree.Binding.FOUND
    assert found == tree._dir_id(str(main / ".git"))


def test_a_redirected_worktree_commondir_cannot_shed_the_binding(
    main: Path, tmp_path: Path
) -> None:
    """R1: a bound linked worktree is clone of ``main``; its ``worktrees/<x>/commondir`` is
    session-writable, so it is not trusted: the common dir is the one holding ``worktrees/``."""
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    copy = tmp_path / "gitcopy"
    shutil.copytree(main / ".git", copy)
    entry = next((main / ".git" / "worktrees").iterdir())
    (entry / "commondir").write_text(f"{copy}\n", encoding="utf-8")
    git(main, "config", "remote.origin.url", B_URL)
    repos = {**bound(linked), **unbound_b()}
    kind, found = tree.bound_common_dir(str(linked))
    assert (kind, found) == (tree.Binding.FOUND, tree._dir_id(str(main / ".git")))
    assert repo_id(main, repos) == A


def separate_git_dir(clone: Path, git_dir: Path) -> None:
    """Move the git dir of ``clone`` to ``git_dir`` and leave a ``.git`` file naming it."""
    git_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(clone / ".git"), str(git_dir))
    git(clone, "config", "--file", str(git_dir / "config"), "core.worktree", str(clone))
    (clone / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")


def test_a_separate_git_dir_under_a_worktrees_directory_matches_its_clone(
    main: Path, tmp_path: Path
) -> None:
    """R2 T1: only a git dir with a ``commondir`` file is a linked worktree's (as ``locate``
    reads it), so a plain separate git dir below a directory named ``worktrees`` is its own
    common dir and its bound clone still matches."""
    separate_git_dir(main, tmp_path / "store" / "worktrees" / "main-git")
    kind, found = tree.bound_common_dir(str(main))
    assert (kind, found) == (
        tree.Binding.FOUND,
        tree._dir_id(str(tmp_path / "store" / "worktrees" / "main-git")),
    )
    assert repo_id(main, bound(main)) == A


def test_a_git_dir_copied_under_a_worktrees_directory_cannot_reach_another_entry(
    main: Path, tmp_path: Path
) -> None:
    """R2 T1: the session repoints the bound clone's ``.git`` file at a copy placed in
    ``X/worktrees/y`` with another URL. The copy has no ``commondir`` file, so it is its own
    common dir for the clone and for ``locate`` alike: the tree stays the bound entry."""
    separate_git_dir(main, tmp_path / "gitdir")
    copy = tmp_path / "X" / "worktrees" / "y"
    copy.parent.mkdir(parents=True)
    shutil.copytree(tmp_path / "gitdir", copy)
    git(main, "config", "--file", str(copy / "config"), "remote.origin.url", B_URL)
    (main / ".git").write_text(f"gitdir: {copy}\n", encoding="utf-8")
    repos = {**bound(main), **unbound_b()}
    assert tree.bound_common_dir(str(main)) == (tree.Binding.FOUND, tree._dir_id(str(copy)))
    assert repo_id(main, repos) == A


# --- a tree that is not the bound one ---


def test_a_second_clone_of_a_bound_repository_has_no_repo_id(main: Path, tmp_path: Path) -> None:
    second = tmp_path / "second"
    git(tmp_path, "clone", "-q", str(main), str(second))
    git(second, "remote", "set-url", "origin", A_URL)
    result = identify(second, bound(main))
    assert result.repo_id is None
    assert (
        result.note is not None and A in result.note and "bound to another checkout" in result.note
    )


def test_a_replaced_git_dir_with_the_true_url_has_no_repo_id(main: Path, tmp_path: Path) -> None:
    thief = tmp_path / "thief"
    replace_git_dir(main, thief, A_URL)
    assert repo_id(thief, bound(main)) is None


def test_a_replaced_git_dir_with_an_unbound_url_reaches_b_unless_require_clone(
    main: Path, tmp_path: Path
) -> None:
    thief = tmp_path / "thief"
    replace_git_dir(main, thief, B_URL)
    repos = {**bound(main), **unbound_b()}
    assert repo_id(thief, repos) == B  # documented: only binding plus require_clone closes it
    closed = identify(thief, repos, repo_defaults={"require_clone": True})
    assert closed.repo_id is None
    assert closed.note is not None and "require_clone" in closed.note
    # no entry of that URL at all: the id is the URL's, enabled by nothing
    assert repo_id(thief, bound(main)) == B


def test_a_tree_cannot_borrow_the_binding_by_pointing_at_its_git_dir(
    main: Path, tmp_path: Path
) -> None:
    thief = tmp_path / "thief"
    thief.mkdir()
    (thief / ".git").write_text(f"gitdir: {main / '.git'}\n", encoding="utf-8")
    with pytest.raises(VerifyctlError) as caught:
        repo_id(thief, bound(main))
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE


# --- fail closed ---


def broken_clone(tmp_path: Path, how: str) -> Path:
    clone = tmp_path / "damaged"
    clone.mkdir()
    if how == "pointer":
        (clone / ".git").write_text(f"gitdir: {tmp_path / 'nowhere'}\n", encoding="utf-8")
    elif how == "garbage":
        (clone / ".git").write_text("not a pointer\n", encoding="utf-8")
    elif how == "no .git":
        (clone / "readme").write_text("x", encoding="utf-8")
    elif how == "symlink":
        (clone / ".git").symlink_to(tmp_path)
    elif how == "fifo":
        os.mkfifo(clone / ".git")
    return clone


@pytest.mark.parametrize("how", ["pointer", "garbage", "no .git", "symlink", "fifo"])
def test_an_existing_clone_that_cannot_be_read_gives_no_repo_id(
    main: Path, tmp_path: Path, how: str
) -> None:
    clone = broken_clone(tmp_path, how)
    git(main, "remote", "set-url", "origin", B_URL)
    for entry in ({B: {"clone": str(clone)}}, {"local/x": {"clone": str(clone)}}):
        repos = {**unbound_b(), **entry}
        result = identify(main, repos)
        assert result.repo_id is None
        assert result.note is not None and "cannot be read" in result.note


def test_an_empty_directory_clone_counts_as_missing(main: Path, tmp_path: Path) -> None:
    """R2: an unmounted mount point is an empty directory: warn only, as for a missing path."""
    empty = tmp_path / "mount"
    empty.mkdir()
    assert tree.bound_common_dir(str(empty)) == (tree.Binding.MISSING, None)
    git(main, "remote", "set-url", "origin", B_URL)
    result = identify(main, {**unbound_b(), "local/x": {"clone": str(empty)}})
    assert result == tree.Identity(B)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_clone_that_cannot_be_stated_is_unreadable_not_missing(
    main: Path, tmp_path: Path
) -> None:
    """R3: only ENOENT and ENOTDIR mean missing."""
    locked = tmp_path / "locked"
    locked.mkdir()
    clone = locked / "repo"
    clone.mkdir()
    locked.chmod(0)
    try:
        assert tree.bound_common_dir(str(clone)) == (tree.Binding.UNREADABLE, None)
        git(main, "remote", "set-url", "origin", B_URL)
        result = identify(main, {**unbound_b(), "local/x": {"clone": str(clone)}})
        assert result.repo_id is None
        assert result.note is not None and "cannot be read" in result.note
    finally:
        locked.chmod(0o700)


def test_an_inode_of_zero_is_never_an_identity(main: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R4: a (device, 0) pair is no identity: the clone is unreadable, the tree matches nothing."""
    target = str(main / ".git")
    real = os.stat

    def stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        found = real(path, *args, **kwargs)
        if path == target:
            values = list(tuple(found))
            values[1] = 0
            return os.stat_result(values)
        return found

    monkeypatch.setattr(tree.os, "stat", stat)
    assert tree._dir_id(target) is None
    assert tree.bound_common_dir(str(main)) == (tree.Binding.UNREADABLE, None)
    result = identify(main, bound(main))
    assert result.repo_id is None
    assert result.note is not None and "cannot be read" in result.note


def test_a_missing_clone_only_warns_and_stops_nothing(main: Path, tmp_path: Path) -> None:
    git(main, "remote", "set-url", "origin", B_URL)
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    for gone in (tmp_path / "gone", tmp_path / "dangling"):
        assert repo_id(main, {**unbound_b(), A: {"clone": str(gone)}}) == B


def test_an_unreadable_binding_does_not_hide_a_match_by_path(main: Path, tmp_path: Path) -> None:
    clone = broken_clone(tmp_path, "garbage")
    repos = {**bound(main), "local/x": {"clone": str(clone)}}
    assert repo_id(main, repos) == A


# --- spellings, moves ---


def test_a_symlinked_clone_path_matches(main: Path, tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(main)
    (tmp_path / "up" / "x").mkdir(parents=True)
    spelled = f"{tmp_path}/up/x/../../link"
    for clone in (tmp_path / "link", spelled, f"{main}/../main/./"):
        assert repo_id(main, bound(Path(clone))) == A


def test_the_comparison_is_by_device_and_inode(main: Path, tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to(main / ".git")
    assert tree._dir_id(str(tmp_path / "link")) == tree._dir_id(str(main / ".git"))
    assert tree._dir_id(str(main / ".git" / "HEAD")) is None  # not a directory


def test_case_folded_spelling_matches_where_the_file_system_folds_case(
    main: Path, tmp_path: Path
) -> None:
    swapped = Path(str(main).swapcase())
    if not swapped.exists():
        pytest.skip("this file system is case-sensitive")
    assert repo_id(main, bound(swapped)) == A


def test_a_moved_tree_matches_its_new_path_only(main: Path, tmp_path: Path) -> None:
    moved = tmp_path / "moved"
    main.rename(moved)
    git(moved, "remote", "set-url", "origin", B_URL)
    # the old path no longer exists: it only warns, so the URL decides
    assert repo_id(moved, {**bound(main), **unbound_b()}) == B
    assert repo_id(moved, {**bound(moved), **unbound_b()}) == A


def test_a_moved_linked_worktree_still_matches(main: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    git(main, "worktree", "move", str(linked), str(tmp_path / "linked2"))
    assert repo_id(tmp_path / "linked2", bound(main)) == A


# --- two entries ---


def test_two_bound_entries_for_one_tree_are_invalid(main: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    for other in (B, "github.com/example/third"):
        repos = {A: {"clone": str(main)}, other: {"clone": str(linked)}}
        with pytest.raises(VerifyctlError) as caught:
            repo_id(main, repos)
        assert caught.value.code is ErrorCode.INVALID_CONFIG
        assert A in caught.value.message and other in caught.value.message
        assert str(tmp_path) not in caught.value.message


def test_two_entries_claiming_one_path_are_invalid(main: Path) -> None:
    repos = {A: {"clone": str(main)}, B: {"clone": str(main)}}
    with pytest.raises(VerifyctlError) as caught:
        repo_id(main, repos)
    assert caught.value.code is ErrorCode.INVALID_CONFIG


def test_a_local_entry_wins_over_one_bound_entry(main: Path) -> None:
    repos = {**bound(main), "local/notes": {"clone": str(main)}}
    assert repo_id(main, repos) == "local/notes"
    # two bound ones are invalid even where a local/ entry would win
    with pytest.raises(VerifyctlError):
        repo_id(main, {**repos, B: {"clone": str(main)}})


def test_local_entries_and_repositories_without_a_remote_still_work(
    main: Path, tmp_path: Path
) -> None:
    git(main, "remote", "remove", "origin")
    assert repo_id(main, {}) is None
    assert repo_id(main, {"local/notes": {"clone": str(main)}}) == "local/notes"
    assert repo_id(main, bound(main)) == A  # a binding names a repository with no remote too
    other = make_repo(tmp_path / "other")
    assert repo_id(other, bound(main)) is None


# --- require_clone ---


def test_require_clone_makes_an_unbound_entry_count_as_absent(main: Path) -> None:
    repos = {**bound(main), **unbound_b()}
    settings = load(repos, repo_defaults={"require_clone": True})
    assert settings.repo(A).enabled is True
    assert settings.repo(B).enabled is False
    assert load(repos).repo(B).enabled is True
    git(main, "remote", "set-url", "origin", B_URL)
    # bound tree: still its entry; the unbound entry is out of reach by URL
    assert repo_id(main, repos, repo_defaults={"require_clone": True}) == A
    second = main.parent / "second"
    git(main.parent, "clone", "-q", str(main), str(second))
    git(second, "remote", "set-url", "origin", B_URL)
    assert repo_id(second, repos) == B
    assert repo_id(second, repos, repo_defaults={"require_clone": True}) is None


def test_require_clone_with_no_bound_entry_counts_every_entry_as_absent(main: Path) -> None:
    repos = {A: {"enabled": True}, B: {"enabled": True}}
    settings = load(repos, repo_defaults={"require_clone": True})
    assert settings.repo(A).enabled is False and settings.repo(B).enabled is False
    assert repo_id(main, repos, repo_defaults={"require_clone": True}) is None


def test_require_clone_does_not_touch_a_repository_with_no_entry(main: Path) -> None:
    assert repo_id(main, {}, repo_defaults={"require_clone": True}) == A


# --- repo_defaults ---


def test_defaults_are_inherited_key_by_key() -> None:
    wrapper_a, wrapper_b = ["/bin/a", "--"], ["/bin/b", "--"]
    settings = load(
        {
            A: {"enabled": True, "step_wrapper": wrapper_b},
            B: {"enabled": True, "declaration_policy": "working_tree"},
            "github.com/example/plain": {"enabled": True},
        },
        repo_defaults={"declaration_policy": "base_only", "step_wrapper": wrapper_a},
    )
    own_wrapper = settings.repo(A)
    assert (own_wrapper.step_wrapper, own_wrapper.declaration_policy) == (wrapper_b, "base_only")
    own_policy = settings.repo(B)
    assert (own_policy.step_wrapper, own_policy.declaration_policy) == (wrapper_a, "working_tree")
    plain = settings.repo("github.com/example/plain")
    assert (plain.step_wrapper, plain.declaration_policy) == (wrapper_a, "base_only")
    # an id with no entry: the defaults too, enabled by nothing
    absent = settings.repo("github.com/example/none")
    assert (absent.enabled, absent.step_wrapper) == (False, wrapper_a)
    assert settings.repo(None).step_wrapper == wrapper_a


def test_without_defaults_nothing_changes() -> None:
    entry = load({A: {"enabled": True}}).repo(A)
    assert (entry.declaration_policy, entry.step_wrapper) == ("working_tree", None)


def test_a_default_wrapper_cannot_be_removed_per_entry() -> None:
    for removal in (None, [], "none"):
        with pytest.raises(VerifyctlError) as caught:
            load({A: {"step_wrapper": removal}}, repo_defaults={"step_wrapper": ["/bin/a"]})
        assert caught.value.code is ErrorCode.INVALID_CONFIG


@pytest.mark.parametrize(
    "defaults",
    [
        {"hooks": {"later": ["/bin/x"]}},
        {"hooks": {"pre_run": ["relative"]}},
        {"enabled": True},
        {"clone": "/x"},
        {"declaration": {"version": 1}},
        {"require_clone": "yes"},
        {"require_clone": None},
        {"step_wrapper": []},
        {"step_wrapper": ["relative"]},
        {"declaration_policy": "elsewhere"},
    ],
)
def test_repo_defaults_accepts_only_its_keys(defaults: dict[str, Any]) -> None:
    with pytest.raises(VerifyctlError) as caught:
        load({}, repo_defaults=defaults)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert "repo_defaults" in caught.value.message


def test_the_digest_follows_the_effective_wrapper(main: Path) -> None:
    repos = {A: {"enabled": True}}

    def digest_of(**top: Any) -> str | None:
        settings = load(repos, **top)
        loaded = declaration.load(str(main), settings, A)
        return declaration.digest(loaded, settings, A)

    plain = digest_of()
    defaulted = digest_of(repo_defaults={"step_wrapper": ["/bin/a", "--"]})
    assert defaulted != plain
    explicit = load({A: {"enabled": True, "step_wrapper": ["/bin/a", "--"]}})
    assert declaration.digest(declaration.load(str(main), explicit, A), explicit, A) == defaulted


def test_clone_is_allowed_on_any_entry_and_required_for_local_ones(tmp_path: Path) -> None:
    settings = load({A: {"clone": "/srv/x"}, "local/x": {"clone": "~/y"}})
    assert settings.repos[A].clone == "/srv/x"
    with pytest.raises(VerifyctlError) as caught:
        load({"local/x": {"enabled": True}})
    assert "local/x" in caught.value.message and "clone" in caught.value.message


def test_repo_defaults_merge_across_files_per_key(tmp_path: Path) -> None:
    base = tmp_path / "cfg"
    (base / "config.d").mkdir(parents=True)
    (base / "config.yaml").write_text(
        "repo_defaults: {declaration_policy: base_only, require_clone: true}\n", encoding="utf-8"
    )
    (base / "config.d" / "w.yaml").write_text(
        "repo_defaults: {step_wrapper: [/bin/a, --]}\n", encoding="utf-8"
    )
    defaults = config.load_config(str(base / "config.yaml")).repo_defaults
    assert (defaults.declaration_policy, defaults.step_wrapper, defaults.require_clone) == (
        "base_only",
        ["/bin/a", "--"],
        True,
    )


def test_the_schema_matches(tmp_path: Path) -> None:
    ok = {"repo_defaults": {"require_clone": True}, "repos": {A: {"clone": "/x"}}}
    assert not schema_util.errors("config", ok)
    for bad in (
        {"repo_defaults": {"hooks": {"pre_run": ["relative"]}}},
        {"repo_defaults": {"require_clone": 1}},
        {"repo_defaults": {"step_wrapper": ["x"]}},
        {"repos": {"local/x": {}}},
    ):
        assert schema_util.errors("config", bad)


# --- through the commands ---


def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main: Path, repos: dict[str, Any], **top: Any
) -> None:
    configure(repos, **top)
    monkeypatch.chdir(main)


def test_run_in_a_tree_bound_to_another_checkout_is_exit_10_with_a_line_on_stderr(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    second = tmp_path / "second"
    git(tmp_path, "clone", "-q", str(main), str(second))
    git(second, "remote", "set-url", "origin", A_URL)
    project(tmp_path, monkeypatch, second, bound(main))
    for extra in ((), ("--dry-run",)):
        document, err = verify(capsys, "run", "--tier", "lite", *extra, code=10)
        assert document["repo"] is None
        assert (document["result"], document["reason"]) == ("not_declared", "not_enabled")
        assert "bound to another checkout" in err
    # no committed file there: no_declaration
    (second / ".verifyctl.yaml").unlink()
    document, err = verify(capsys, "run", "--tier", "lite", code=10)
    assert (document["repo"], document["reason"]) == (None, "no_declaration")
    assert "bound to another checkout" in err


def test_run_in_the_bound_tree_runs_whatever_the_url_says(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git(main, "remote", "set-url", "origin", B_URL)
    project(tmp_path, monkeypatch, main, {**bound(main), B: {"enabled": False}})
    (main / "x.txt").write_text("x", encoding="utf-8")
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert (document["repo"], document["result"]) == (A, "pass")


def test_a_rewritten_url_cannot_borrow_an_entry_with_no_wrapper(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    git(main, "remote", "set-url", "origin", B_URL)
    wrapper = ["/bin/sh", "-c", "exit 0", "--"]
    project(tmp_path, monkeypatch, main, {**bound(main, step_wrapper=wrapper), **unbound_b()})
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert (document["repo"], document["declaration"]["wrapped"]) == (A, True)


def test_a_default_wrapper_applies_to_an_entry_that_sets_none(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(
        tmp_path,
        monkeypatch,
        main,
        bound(main),
        repo_defaults={"step_wrapper": ["/usr/bin/env", "--"]},
    )
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert document["declaration"]["wrapped"] is True
    assert document["result"] == "pass"


def test_validate_says_why_there_is_no_repo_id(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    second = tmp_path / "second"
    git(tmp_path, "clone", "-q", str(main), str(second))
    git(second, "remote", "set-url", "origin", A_URL)
    project(tmp_path, monkeypatch, second, bound(main))
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/validate", document)
    codes = [w["code"] for w in document["warnings"]]
    assert document["repo"] is None
    assert codes == ["not_enabled", "no_repo_id"]
    text = document["warnings"][1]["message"]
    assert "bound to another checkout" in text
    assert "only a local/ entry" not in text
    # without a committed file: no_repo_id only
    (second / ".verifyctl.yaml").unlink()
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [w["code"] for w in document["warnings"]] == ["no_repo_id"]


def test_validate_warns_when_require_clone_has_no_bound_entry(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(
        tmp_path, monkeypatch, main, {A: {"enabled": True}}, repo_defaults={"require_clone": True}
    )
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["repo"] is None
    named = [w for w in document["warnings"] if "require_clone" in w["message"]]
    assert "not_enabled" in [w["code"] for w in named]
    # a bound entry: no such warning
    configure(bound(main), repo_defaults={"require_clone": True})
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["repo"] == A
    assert not [w for w in document["warnings"] if "require_clone" in w["message"]]
    assert "not_enabled" not in [w["code"] for w in document["warnings"]]


def test_validate_reports_an_unreadable_clone(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clone = broken_clone(tmp_path, "garbage")
    project(tmp_path, monkeypatch, main, {**bound(main), "local/x": {"clone": str(clone)}})
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["repo"] == A
    assert [w["code"] for w in document["warnings"]] == ["clone_missing"]
    message = document["warnings"][0]["message"]
    assert "local/x" in message
    assert "(missing, or no git directory can be derived from it)" in message


def test_show_declaration_and_last_say_why_there_is_no_repo_id(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R5: the note reaches stderr as for ``run``; outputs and exit codes do not change."""
    second = tmp_path / "second"
    git(tmp_path, "clone", "-q", str(main), str(second))
    git(second, "remote", "set-url", "origin", A_URL)
    project(tmp_path, monkeypatch, second, bound(main))
    capsys.readouterr()
    assert cli.main(["--json", "show-declaration"]) == ExitCode.NOT_FOUND
    captured = capsys.readouterr()
    assert json.loads(captured.out)["repo"] is None
    assert "bound to another checkout" in captured.err
    assert cli.main(["last", "--tier", "lite"]) == ExitCode.NOT_FOUND
    assert "bound to another checkout" in capsys.readouterr().err


def test_run_and_validate_say_that_require_clone_closed_the_entry(
    main: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R8: the line says why, not only that the entry is bound elsewhere."""
    project(
        tmp_path, monkeypatch, main, {A: {"enabled": True}}, repo_defaults={"require_clone": True}
    )
    document, err = verify(capsys, "run", "--tier", "lite", code=10)
    assert document["repo"] is None
    assert "require_clone is on" in err
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    warnings = json.loads(capsys.readouterr().out)["warnings"]
    text = next(w["message"] for w in warnings if w["code"] == "no_repo_id")
    assert "require_clone is on" in text
