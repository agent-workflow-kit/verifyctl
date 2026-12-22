"""Regression tests of the security pass (design.md, Security pass): how input that a repository
controls reaches paths, git, logs and output. Real repositories and real processes."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import RecordingGateway, hard_git, open_tree
from tests.run_util import ID, project, verify
from tests.test_hardgit import Markers, arm
from verifyctl import cli, tree
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.hardgit import HardGit

DECLARATION = "version: 1\nlite:\n  - run: [/bin/true]\n"


def symlink_chain(base: Path, target: Path | None = None, length: int = 3000) -> Path:
    """``l0 -> l1 -> ... -> target`` (default ``base/real``): far more links than the kernel
    follows (40), which Python's ``realpath`` follows by recursion (3.12) or past which it
    still answers (3.13). The target exists, so that only the chain makes a path unresolvable."""
    base.mkdir()
    final = target if target is not None else base / "real"
    final.mkdir(exist_ok=True)
    for i in range(length):
        (base / f"l{i}").symlink_to(f"l{i + 1}" if i < length - 1 else final)
    return base / "l0"


def symlink_loop(base: Path) -> Path:
    base.mkdir()
    (base / "l0").symlink_to("l0")
    return base / "l0"


def separate_git_dir(tmp_path: Path) -> tuple[Path, Path]:
    """A tree whose ``.git`` file points at ``<tmp>/git-parent/gitdir``, a valid git dir whose
    ``core.worktree`` names the tree: ``(tree, git dir)``."""
    tree_root = make_repo(tmp_path / "tree-src")
    git_dir = tmp_path / "git-parent" / "gitdir"
    git_dir.parent.mkdir()
    git(tree_root, "init", "-q", "--separate-git-dir", str(git_dir), str(tree_root))
    git(tree_root, "config", "core.worktree", str(tree_root))
    return tree_root, git_dir


# --- symlink chains: an error of ours, not a RecursionError ---


@pytest.mark.parametrize("kind", ["chain", "loop"])
def test_a_git_pointer_through_a_symlink_chain_is_not_a_work_tree(
    tmp_path: Path, kind: str
) -> None:
    """The path would name a valid git dir once the links were followed (or collapsed as text
    past a loop): only the refusal to follow them makes it not a work tree."""
    tree_root, git_dir = separate_git_dir(tmp_path)
    # ``<links>/../gitdir`` is ``git-parent/gitdir`` when the links lead to ``git-parent/real``
    base = git_dir.parent
    links = symlink_chain(base / "chain", base / "real") if kind == "chain" else None
    links = links or symlink_loop(base / "loop")
    (tree_root / ".git").unlink()
    (tree_root / ".git").write_text(f"gitdir: {links}/../gitdir\n")
    with pytest.raises(VerifyctlError) as caught:
        tree.locate(str(tree_root), hard_git())
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE


def test_a_declared_path_through_a_symlink_chain_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The chain ends in a directory of the tree that holds the file, so that following it
    would find the path: it is reported missing because the chain cannot be followed."""
    repo = project(tmp_path, monkeypatch, DECLARATION)
    (repo / "target").mkdir()
    (repo / "target" / "x").write_text("x")
    (repo / "lnk").symlink_to(symlink_chain(tmp_path / "chain", repo / "target"))
    (repo / ".verifyctl.yaml").write_text(
        "version: 1\npackages:\n  a: {paths: [lnk/x, target/x], lite: [], full: []}\n"
    )
    document, _ = verify_validate(capsys)
    messages = [w["message"] for w in document["warnings"] if w["code"] == "path_missing"]
    assert len(messages) == 1 and "lnk/x" in messages[0] and "target/x" not in messages[0]


def _chain_case_core_worktree(tmp_path: Path, chain: Path) -> Callable[[], object]:
    tree_root, git_dir = separate_git_dir(tmp_path)
    git(tree_root, "config", "--file", str(git_dir / "config"), "core.worktree", f"{chain}/../x")
    return lambda: tree.locate(str(tree_root), hard_git())


def _linked(tmp_path: Path) -> tuple[Path, Path]:
    repo = project_repo(tmp_path)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked))
    return repo, linked


def _chain_case_commondir(tmp_path: Path, chain: Path) -> Callable[[], object]:
    repo, linked = _linked(tmp_path)
    (repo / ".git" / "worktrees" / "linked" / "commondir").write_text(f"{chain}/../x\n")
    return lambda: tree.locate(str(linked), hard_git())


def _chain_case_linked_gitdir(tmp_path: Path, chain: Path) -> Callable[[], object]:
    repo, linked = _linked(tmp_path)
    (repo / ".git" / "worktrees" / "linked" / "gitdir").write_text(f"{chain}/../x/.git\n")
    return lambda: tree.locate(str(linked), hard_git())


def _chain_case_clone(tmp_path: Path, chain: Path) -> Callable[[], object]:
    return lambda: tree.clone_common_dir(str(chain), hard_git())


def _origin_id(path: Path) -> Callable[[], object]:
    git_ = hard_git()
    found = tree.locate(str(path), git_)
    return lambda: tree.origin_id(found, git_)


def _chain_case_linked_roots(tmp_path: Path, chain: Path) -> Callable[[], object]:
    repo = project_repo(tmp_path)
    git(repo, "remote", "add", "origin", "https://example.com/o/r.git")
    entry = repo / ".git" / "worktrees" / "gone"
    entry.mkdir(parents=True)
    (entry / "gitdir").write_text(f"{chain}/../x/.git\n")
    return _origin_id(repo)


def _chain_case_main_checkout(tmp_path: Path, chain: Path) -> Callable[[], object]:
    tree_root, git_dir = separate_git_dir(tmp_path)
    commit_all(tree_root)
    git(tree_root, "remote", "add", "origin", "https://example.com/o/r.git")
    linked = tmp_path / "linked"
    git(tree_root, "worktree", "add", "-q", str(linked))
    git(tree_root, "config", "--file", str(git_dir / "config"), "core.worktree", f"{chain}/../x")
    return _origin_id(linked)


def _chain_case_include_file(tmp_path: Path, chain: Path) -> Callable[[], object]:
    # git itself stops at an include path like this, so only a direct call reaches the check
    return lambda: tree._branch_controlled(f"{chain}/../file", str(tmp_path), [str(tmp_path)])


CHAIN_CASES = {
    "core.worktree": _chain_case_core_worktree,
    "commondir": _chain_case_commondir,
    "linked gitdir": _chain_case_linked_gitdir,
    "clone": _chain_case_clone,
    "linked worktree roots": _chain_case_linked_roots,
    "main checkout": _chain_case_main_checkout,
    "include file": _chain_case_include_file,
}


@pytest.mark.parametrize("case", sorted(CHAIN_CASES))
@pytest.mark.parametrize("kind", ["chain", "loop"])
def test_every_path_from_a_repository_file_survives_a_symlink_chain_or_loop(
    tmp_path: Path, case: str, kind: str
) -> None:
    """A clean answer (or error of ours), never a RecursionError, for each place that resolves
    a path a repository file names."""
    base = tmp_path / "links"
    links = symlink_chain(base) if kind == "chain" else symlink_loop(base)
    act = CHAIN_CASES[case](tmp_path / "case", links)
    try:
        result = act()
    except VerifyctlError as error:
        assert error.code in (ErrorCode.NOT_A_WORK_TREE, ErrorCode.INTERNAL)
        return
    assert result in (None, True, "example.com/o/r")


def verify_validate(capsys: pytest.CaptureFixture[str]) -> tuple[dict, str]:

    capsys.readouterr()
    assert cli.main(["--json", "validate"]) == 0
    captured = capsys.readouterr()
    return json.loads(captured.out), captured.err


# --- an unreadable git config is an error everywhere (issue 16, from #8) ---


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize("argv", [["show-declaration"], ["validate"], ["run", "--tier", "lite"]])
def test_an_unreadable_git_config_is_internal_in_every_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, argv: list[str]
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION)
    config = repo / ".git" / "config"
    config.chmod(0)
    try:
        document, _ = verify(capsys, *argv, code=1)
    finally:
        config.chmod(0o600)
    assert document["error"]["code"] == "internal"
    git(repo, "status", "--short")  # restored
    assert ID not in str(document)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
@pytest.mark.parametrize(
    ("argv", "entry"),
    [
        (argv, entry)
        for argv in (["run", "--tier", "lite"], ["last", "--tier", "lite"])
        for entry in ("HEAD", "refs", "objects", "objects/pack", "index")
        # ``last`` reads neither the index nor the pack directory
        if not (argv[0] == "last" and entry in ("index", "objects/pack"))
    ],
)
def test_an_unreadable_git_entry_is_internal_for_run_and_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, argv: list[str], entry: str
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION)
    path = repo / ".git" / entry
    mode = path.stat().st_mode & 0o777
    path.chmod(0)
    try:
        document, _ = verify(capsys, *argv, code=1)
    finally:
        path.chmod(mode)
    assert document["error"]["code"] == "internal"
    git(repo, "status", "--short")  # restored


# --- opt-in, end to end ---


def _every_command(tier: str = "lite") -> list[list[str]]:
    return [
        ["run", "--tier", tier],
        ["run", "--tier", tier, "--dry-run"],
        ["validate"],
        ["show-declaration"],
        ["last", "--tier", tier],
        ["last", "--tier", tier, "--any-branch"],
        ["prune"],
        ["prune", "--dry-run"],
    ]


def test_a_repository_that_is_not_enabled_runs_nothing_in_any_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    markers = Markers(tmp_path / "markers")
    step_marker = markers.program("declared-step", "true")
    repo = project(
        tmp_path,
        monkeypatch,
        f"version: 1\nlite:\n  - run: [{step_marker}]\npackages:\n  p: {{paths: [pkg]}}\n",
        enabled=False,
    )
    arm(repo, markers)
    (repo / "new.a").write_text("changed\n")
    exits = {}
    for argv in _every_command():
        capsys.readouterr()
        exits[" ".join(argv)] = cli.main(["--json", *argv])
    assert markers.ran() == []
    assert exits["run --tier lite"] == 10 and exits["run --tier lite --dry-run"] == 10
    assert exits["show-declaration"] == 10 and exits["last --tier lite"] == 10
    assert exits["validate"] == 0 and exits["prune"] == 0


def test_a_file_that_cannot_be_read_is_not_touched_when_not_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """run, show-declaration, last and prune only look at the name of the committed file."""
    repo = project(tmp_path, monkeypatch, DECLARATION, enabled=False)
    (repo / ".verifyctl.yaml").unlink()
    os.mkfifo(repo / ".verifyctl.yaml")  # reading it would block
    for argv in (["run", "--tier", "lite"], ["run", "--tier", "lite", "--dry-run"]):
        document, _ = verify(capsys, *argv, code=10)
        assert document["reason"] == "not_enabled"
    capsys.readouterr()
    assert cli.main(["--json", "show-declaration"]) == 10
    assert '"reason":"not_enabled"' in capsys.readouterr().out
    assert cli.main(["--json", "last", "--tier", "lite"]) == 10  # nothing is known of the tree
    capsys.readouterr()
    assert cli.main(["--json", "prune"]) == 0


# --- files git reads that a repository can make block ---


def test_an_excludes_file_named_by_the_repository_config_is_not_read(tmp_path: Path) -> None:

    repo = project_repo(tmp_path)
    os.mkfifo(tmp_path / "fifo")
    git(repo, "config", "core.excludesFile", str(tmp_path / "fifo"))
    _, at = open_tree(repo, hard_git(timeout=5))
    at.status()  # blocked on the FIFO until the git timeout, as an error


def test_the_default_excludes_file_still_applies(tmp_path: Path) -> None:
    """The repository points ``core.excludesFile`` elsewhere; the user's own ignore file, which
    git reads when the setting is absent, still hides the file."""
    repo = project_repo(tmp_path)
    git(repo, "config", "core.excludesFile", "/dev/null")
    ignore = Path(os.environ["HOME"]) / ".config" / "git" / "ignore"
    ignore.parent.mkdir(parents=True, exist_ok=True)
    ignore.write_text("*.secret\n")
    (repo / "x.secret").write_text("x")
    (repo / "y.visible").write_text("y")
    _, at = open_tree(repo, hard_git(timeout=5))
    listing = at.status()
    assert b"x.secret" not in listing and b"y.visible" in listing


def _replace_with_fifo(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    os.mkfifo(path)


GIT_READ_FILES = [
    (".git/HEAD", "HEAD"),
    (".git/index", "index"),
    (".git/packed-refs", "packed-refs"),
    (".git/config", "config"),
    (".git/config.worktree", "config.worktree"),
    (".git/info/attributes", "info/attributes"),
    (".git/info/sparse-checkout", "info/sparse-checkout"),
    (".git/info/exclude", "info/exclude"),
    (".git/objects/info/alternates", "objects/info/alternates"),
    (".gitignore", ".gitignore in the working tree"),
    (".gitattributes", ".gitattributes in the working tree"),
]


@pytest.mark.parametrize(("relative", "name"), GIT_READ_FILES)
def test_a_file_git_reads_that_is_a_fifo_is_refused_by_name(
    tmp_path: Path, relative: str, name: str
) -> None:
    repo = project_repo(tmp_path)
    _, at = open_tree(repo, hard_git(timeout=5))
    _replace_with_fifo(repo / relative)
    with pytest.raises(VerifyctlError) as caught:
        at.status()
    assert caught.value.code is ErrorCode.INTERNAL
    assert caught.value.message == f"{name} is not a regular file"


@pytest.mark.parametrize("name", [".gitignore", ".gitattributes"])
def test_a_root_ignore_or_attributes_file_that_links_to_a_fifo_does_not_hang_git(
    tmp_path: Path, name: str
) -> None:
    """Git opens these two with O_NOFOLLOW, so a link is never followed."""
    repo = project_repo(tmp_path)
    os.mkfifo(tmp_path / "fifo")
    (repo / name).unlink(missing_ok=True)
    (repo / name).symlink_to(tmp_path / "fifo")
    (repo / "new").write_text("x")
    _, at = open_tree(repo, hard_git(timeout=5, quick_timeout=5))
    assert b"new" in at.status()


@pytest.mark.parametrize("name", [".gitignore", ".gitattributes"])
def test_a_root_ignore_or_attributes_directory_is_not_refused(tmp_path: Path, name: str) -> None:
    repo = project_repo(tmp_path)
    (repo / name).unlink(missing_ok=True)
    (repo / name).mkdir()
    (repo / "new").write_text("x")
    _, at = open_tree(repo, hard_git(timeout=5, quick_timeout=5))
    assert b"new" in at.status()


def test_a_linked_worktree_and_its_own_files_are_checked_in_its_git_dir(tmp_path: Path) -> None:
    repo = project_repo(tmp_path)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked))
    _, at = open_tree(linked, hard_git(timeout=5))
    (linked / "new").write_text("x")
    assert b"new" in at.status()  # ordinary files pass
    own = repo / ".git" / "worktrees" / "linked"
    _replace_with_fifo(own / "index")
    with pytest.raises(VerifyctlError) as caught:
        at.status()
    assert caught.value.message == "index is not a regular file"


@pytest.mark.parametrize("relative", [".git/info/exclude", ".gitignore", ".git/info/attributes"])
def test_a_file_that_is_a_link_to_dev_null_is_an_empty_file(tmp_path: Path, relative: str) -> None:
    repo = project_repo(tmp_path)
    path = repo / relative
    path.unlink(missing_ok=True)
    path.symlink_to("/dev/null")
    (repo / "new").write_text("x")
    _, at = open_tree(repo, hard_git(timeout=5))
    assert b"new" in at.status()


def test_a_link_to_dev_null_is_refused_where_git_has_no_empty_file(tmp_path: Path) -> None:
    repo = project_repo(tmp_path)
    (repo / ".git" / "packed-refs").symlink_to("/dev/null")
    _, at = open_tree(repo, hard_git(timeout=5))
    with pytest.raises(VerifyctlError) as caught:
        at.status()
    assert caught.value.message == "packed-refs is not a regular file"


def test_a_config_include_that_blocks_ends_a_quick_call_soon(tmp_path: Path) -> None:
    """Only ``status`` and ``ls-files`` have the long limit; the pre-check cannot see an
    include, so the rest must not wait as long."""
    repo = project_repo(tmp_path)
    os.mkfifo(tmp_path / "fifo")
    git(repo, "config", "include.path", str(tmp_path / "fifo"))
    _, at = open_tree(repo, hard_git(timeout=5, quick_timeout=1))
    with pytest.raises(VerifyctlError) as caught:
        at.status()
    assert caught.value.code is ErrorCode.INTERNAL
    assert caught.value.message == "git config did not finish in 1 s"


def test_git_never_gets_more_quick_time_than_the_whole_limit() -> None:
    assert hard_git(timeout=2, quick_timeout=60)._quick_timeout == 2


def test_every_git_call_runs_in_a_session_of_its_own(tmp_path: Path) -> None:
    """No controlling terminal, so that a path such as ``/dev/tty`` cannot be read."""
    repo = project_repo(tmp_path)
    gateway = RecordingGateway()
    found, at = open_tree(repo, hard_git(gateway))
    at.status()
    at.head()
    at.ls_files()
    assert len(gateway.new_sessions) >= 4 and all(gateway.new_sessions)


def project_repo(tmp_path: Path) -> Path:

    repo = make_repo(tmp_path / "plain")
    (repo / "a").write_text("a")
    commit_all(repo)
    return repo


def test_a_relative_home_does_not_lead_git_into_the_tree(tmp_path: Path) -> None:

    repo = project_repo(tmp_path)
    (repo / "elsewhere" / ".config" / "git").mkdir(parents=True)
    (repo / "elsewhere" / ".config" / "git" / "ignore").write_text("*\n")
    gateway = RecordingGateway()
    git_ = HardGit.find(gateway, {"PATH": os.environ["PATH"], "HOME": "elsewhere"})
    _, at = open_tree(repo, git_)
    (repo / "new").write_text("x")
    assert b"new" in at.status()  # the repository's own ignore file did not apply
    assert all(env["HOME"] == "/" for env in gateway.envs)


# --- hostile file names, end to end ---

HOSTILE_NAMES = [
    b"new\nline",
    b"-dash",
    b"--help",
    b"bad\xff\xfename",
    b"esc\x1b[31mred\x1b]0;title\x07",
    "\u202eright-to-left".encode(),
    b"sp ace; $(touch pwned) `x`",
    b"n" * 250,
]


def test_hostile_file_names_reach_a_step_only_as_exact_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "seen"
    step = f"[sh, -c, 'cp \"$VERIFYCTL_CHANGED_FILES\" {out}']"
    declaration = "version: 1\npackages:\n  p: {paths: [pkg], lite: [{run: " + step + "}]}\n"
    repo = project(tmp_path, monkeypatch, declaration)
    (repo / "pkg").mkdir()
    top = os.fsencode(repo)
    for name in HOSTILE_NAMES:
        with open(top + b"/pkg/" + name, "wb") as file:
            file.write(b"x")
        with open(top + b"/" + name, "wb") as file:  # outside the package: selects everything
            file.write(b"x")
    document, _ = verify(capsys, "run", "--tier", "lite", code=0)
    listed = set(out.read_bytes().split(b"\0")[:-1])
    for name in HOSTILE_NAMES:
        assert b"pkg/" + name in listed and name in listed
    assert not (repo / "pwned").exists() and not (repo / "pkg" / "pwned").exists()
    assert document["changed_count"] == len(listed)


def test_hostile_file_names_do_not_reach_the_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION)
    (repo / "esc\x1b[31m\u202e\n").write_text("x")
    capsys.readouterr()
    assert cli.main(["show-declaration"]) == 0
    assert cli.main(["validate"]) == 0
    assert cli.main(["run", "--tier", "lite", "--dry-run"]) == 0
    assert cli.main(["run", "--tier", "lite"]) == 0
    text = capsys.readouterr()
    for stream in (text.out, text.err):
        assert "\x1b" not in stream and "\u202e" not in stream


def test_a_declared_path_that_starts_with_a_dash_selects_its_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = "version: 1\npackages:\n  a: {paths: ['-x'], lite: [{run: [/bin/true]}]}\n"
    repo = project(tmp_path, monkeypatch, declaration, files={"-x/f": "1", "other/f": "1"})
    (repo / "-x" / "f").write_text("2")
    document, _ = verify(capsys, "run", "--tier", "lite", code=0)
    assert document["packages"] == ["a"] and document["scope"]["coverage"] == "all"


# --- path confinement of ``dir`` ---


@pytest.mark.parametrize(
    "directory",
    ["..", "../x", "/", "/etc", ".git", ".GIT", "link-out", "link-git", "file", "gone", "loop"],
)
def test_a_step_dir_that_leaves_the_tree_or_enters_git_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, directory: str
) -> None:
    declaration = f"version: 1\nlite:\n  - run: [/bin/true]\n    dir: {directory}\n"
    repo = project(tmp_path, monkeypatch, declaration, files={"file": "x"})
    (tmp_path / "x").mkdir()
    (repo / "link-out").symlink_to(tmp_path)
    (repo / "link-git").symlink_to(repo / ".git")
    (repo / "loop").symlink_to("loop")
    document, _ = verify(capsys, "run", "--tier", "lite", code=2)
    assert document["error"]["code"] == "invalid_declaration"


def test_a_step_cannot_redirect_a_later_dir_out_of_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The directory is looked at again when each step starts."""
    outside = tmp_path / "outside"
    outside.mkdir()
    declaration = (
        "version: 1\nlite:\n"
        "  - run: [sh, -c, 'rm -r sub && ln -s " + str(outside) + " sub']\n"
        "  - run: [sh, -c, 'touch escaped']\n    dir: sub\n"
    )
    repo = project(tmp_path, monkeypatch, declaration, files={"sub/keep": "x"})
    document, err = verify(capsys, "run", "--tier", "lite", "--scope", "all", code=None)
    assert document["result"] == "fail" and document["_exit"] != 0
    assert [s["status"] for s in document["steps"]] == ["pass", "error"], err
    assert not (outside / "escaped").exists() and not (repo / "escaped").exists()


# --- refs and remotes that a repository or a caller supplies ---


@pytest.mark.parametrize(
    "base", ["--upload-pack=touch pwned", "-h", "--output=pwned", "HEAD\nmain", "nope", "HEAD^{/x}"]
)
def test_a_hostile_base_is_a_bad_base_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], base: str
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION)
    (repo / "new").write_text("x")
    capsys.readouterr()
    code = cli.main(["--json", "run", "--tier", "lite", f"--base={base}"])
    document = json.loads(capsys.readouterr().out)
    assert code == 2 and document["error"]["code"] == "bad_base"
    assert not (repo / "pwned").exists() and not (tmp_path / "pwned").exists()


def test_a_remote_that_names_a_helper_gives_no_id_and_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION, remote=False)
    marker = tmp_path / "pwned"
    git(repo, "remote", "add", "origin", f"ext::sh -c 'touch {marker}'")
    document, _ = verify(capsys, "run", "--tier", "lite", code=10)
    assert document["repo"] is None and document["reason"] == "not_enabled"
    assert not marker.exists()
