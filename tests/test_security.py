"""Regression tests of the security pass (design.md, Security pass): how input that a repository
controls reaches paths, git, logs and output. Real repositories and real processes."""

from __future__ import annotations

import json
import os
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


def symlink_chain(base: Path, length: int = 3000) -> Path:
    """``l0 -> l1 -> ... -> real``: far more links than the kernel follows, which Python's
    ``realpath`` follows by recursion."""
    base.mkdir()
    (base / "real").mkdir()
    for i in range(length):
        (base / f"l{i}").symlink_to(f"l{i + 1}" if i < length - 1 else "real")
    return base / "l0"


# --- symlink chains: an error of ours, not a RecursionError ---


def test_a_git_pointer_through_a_symlink_chain_is_not_a_work_tree(tmp_path: Path) -> None:

    chain = symlink_chain(tmp_path / "chain")
    tree_root = tmp_path / "tree"
    tree_root.mkdir()
    (tree_root / ".git").write_text(f"gitdir: {chain}/../gitdir\n")
    with pytest.raises(VerifyctlError) as caught:
        tree.locate(str(tree_root), hard_git())
    assert caught.value.code is ErrorCode.NOT_A_WORK_TREE


def test_a_declared_path_through_a_symlink_chain_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, DECLARATION)
    (repo / "lnk").symlink_to(symlink_chain(tmp_path / "chain"))
    (repo / ".verifyctl.yaml").write_text(
        "version: 1\npackages:\n  a: {paths: [lnk/x], lite: [], full: []}\n"
    )
    document, _ = verify_validate(capsys)
    assert [w["code"] for w in document["warnings"]] == ["path_missing"]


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
    """run and show-declaration only look at the name of the committed file."""
    repo = project(tmp_path, monkeypatch, DECLARATION, enabled=False)
    (repo / ".verifyctl.yaml").unlink()
    os.mkfifo(repo / ".verifyctl.yaml")  # reading it would block
    for argv in (["run", "--tier", "lite"], ["run", "--tier", "lite", "--dry-run"]):
        document, _ = verify(capsys, *argv, code=10)
        assert document["reason"] == "not_enabled"
    capsys.readouterr()
    assert cli.main(["--json", "show-declaration"]) == 10
    assert '"reason":"not_enabled"' in capsys.readouterr().out


# --- files git reads that a repository can make block ---


def test_an_excludes_file_named_by_the_repository_config_is_not_read(tmp_path: Path) -> None:

    repo = project_repo(tmp_path)
    os.mkfifo(tmp_path / "fifo")
    git(repo, "config", "core.excludesFile", str(tmp_path / "fifo"))
    _, at = open_tree(repo, hard_git(timeout=5))
    at.status()  # blocked on the FIFO until the git timeout, as an error


def test_the_default_excludes_file_still_applies(tmp_path: Path) -> None:

    repo = project_repo(tmp_path)
    ignore = Path(os.environ["HOME"]) / ".config" / "git" / "ignore"
    ignore.parent.mkdir(parents=True, exist_ok=True)
    ignore.write_text("*.secret\n")
    (repo / "x.secret").write_text("x")
    _, at = open_tree(repo, hard_git(timeout=5))
    assert b"x.secret" not in at.status()


@pytest.mark.parametrize("kind", ["fifo", "symlink to a device"])
def test_a_local_exclude_file_that_is_not_a_plain_file_is_refused(
    tmp_path: Path, kind: str
) -> None:

    repo = project_repo(tmp_path)
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.unlink(missing_ok=True)
    if kind == "fifo":
        os.mkfifo(exclude)
    else:
        exclude.symlink_to("/dev/zero")
    _, at = open_tree(repo, hard_git(timeout=5))
    with pytest.raises(VerifyctlError) as caught:
        at.status()
    assert caught.value.code is ErrorCode.INTERNAL
    assert "info/exclude" in caught.value.message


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
