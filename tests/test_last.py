"""interface.md, last: which run is the last clean pass, and what never is."""

from __future__ import annotations

import json
import os
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from tests.record_util import REPO, SHA, add_run, failed, incomplete, result, runs_dir
from verifyctl import cli, declaration, records, tree
from verifyctl.config import load_config
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import SubprocessGateway
from verifyctl.hardgit import HardGit

DAY = timedelta(days=1)
OTHER = "f" * 40


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "verifyctl"


def find(root: Path, tier: str = "lite", **kwargs: Any) -> str | None:
    record = records.find_last(root, REPO, tier, **kwargs)
    return None if record is None else str(record["run_id"])


def test_the_newest_clean_pass_of_the_tier(root: Path) -> None:
    add_run(root, 3 * DAY)
    newest = add_run(root, DAY)
    add_run(root, 2 * DAY, tier="full")
    assert find(root) == newest.name
    assert find(root, "full") is not None and find(root, "full") != newest.name


def test_equal_starts_are_broken_by_the_larger_run_id(root: Path) -> None:
    first = add_run(root, DAY)
    second = add_run(root, DAY)
    assert first.name != second.name
    assert find(root) == max(first.name, second.name)


def test_nothing_without_state_or_runs(root: Path, tmp_path: Path) -> None:
    assert find(root) is None
    runs_dir(root).mkdir(parents=True, mode=0o700)
    assert find(root) is None


@pytest.mark.parametrize(
    "over",
    [
        failed(),
        incomplete(),
        {"dirty": True},
        {"changed_during_run": True},
        {"commit": None, "base": None},
        {
            "scope": {
                "requested": ["a"],
                "coverage": "partial",
                "uncovered": ["b"],
                "uncovered_repo_wide": False,
            }
        },
        {"finished": None},
        {"schema_version": 2},
    ],
)
def test_no_other_run_is_a_clean_pass(root: Path, over: dict[str, Any]) -> None:
    good = add_run(root, 5 * DAY)
    path = add_run(root, DAY, **{k: v for k, v in over.items() if k != "schema_version"})
    if "schema_version" in over:
        document = json.loads((path / "record.json").read_text())
        document["schema_version"] = 2
        (path / "record.json").write_text(json.dumps(document))
    assert find(root) == good.name


def test_not_declared_is_not_a_pass(root: Path) -> None:
    good = add_run(root, 5 * DAY)
    path = add_run(
        root,
        DAY,
        result="not_declared",
        reason="no_declaration",
        base=None,
        dirty=None,
        changed_count=None,
        scope=None,
        steps=[],
        declaration={"source": "none", "differs_from_base": None},
    )
    assert path.exists()
    assert find(root) == good.name


def test_damaged_and_foreign_records_are_skipped(root: Path) -> None:
    good = add_run(root, 5 * DAY)
    torn = add_run(root, DAY)
    (torn / "record.json").write_text('{"schema_version": 1, "run_')
    empty = add_run(root, 2 * DAY)
    (empty / "record.json").write_bytes(b"")
    big = add_run(root, 3 * DAY)
    (big / "record.json").write_bytes(b" " * (records.MAX_RECORD_BYTES + 1))
    copied = add_run(root, 4 * DAY)
    (copied / "record.json").write_text((torn.parent / good.name / "record.json").read_text())
    other_repo = add_run(root, 6 * DAY, repo="github.com/example/other")
    moved = runs_dir(root) / other_repo.name
    os.rename(other_repo, moved)  # a run of another repo in this repo's directory
    fifo = add_run(root, 7 * DAY)
    os.unlink(fifo / "record.json")
    os.mkfifo(fifo / "record.json")
    assert find(root) == good.name


def test_a_record_of_another_repo_is_not_found(root: Path) -> None:
    add_run(root, DAY, repo="github.com/example/other")
    assert find(root) is None


def test_symlinked_run_directories_and_records_are_not_followed(root: Path, tmp_path: Path) -> None:
    good = add_run(root, 5 * DAY)
    outside = add_run(tmp_path / "elsewhere", DAY)
    link = runs_dir(root) / "20261220T140000Z-bbbbbb"
    link.symlink_to(outside)
    linked = add_run(root, 2 * DAY)
    target = tmp_path / "real.json"
    target.write_text((linked / "record.json").read_text())
    (linked / "record.json").unlink()
    (linked / "record.json").symlink_to(target)
    assert find(root) == good.name


def test_unsafe_run_directories_are_skipped(root: Path) -> None:
    good = add_run(root, 5 * DAY)
    loose = add_run(root, DAY)
    loose.chmod(0o777)
    assert find(root) == good.name


def test_an_unusable_repo_directory_is_internal(root: Path) -> None:
    add_run(root, DAY)
    runs_dir(root).chmod(0o777)
    with pytest.raises(VerifyctlError) as caught:
        find(root)
    assert caught.value.code is ErrorCode.INTERNAL


def test_a_repo_directory_that_is_a_link_is_internal(root: Path, tmp_path: Path) -> None:
    add_run(tmp_path / "other", DAY)
    (root / "runs").mkdir(parents=True, mode=0o700)
    runs_dir(root).symlink_to(runs_dir(tmp_path / "other"))
    with pytest.raises(VerifyctlError):
        find(root)


def test_the_filter_picks_the_newest_that_it_accepts(root: Path) -> None:
    old = add_run(root, 3 * DAY, commit=SHA)
    add_run(root, DAY, commit=OTHER)
    asked: list[str] = []

    def on_branch(commit: str) -> bool:
        asked.append(commit)
        return commit == SHA

    assert find(root, on_branch=on_branch) == old.name
    assert asked == [OTHER, SHA]
    assert find(root, on_branch=lambda commit: False) is None


def test_creates_nothing(root: Path) -> None:
    assert find(root) is None
    assert not root.exists()


# --- the command ---


@pytest.fixture
def state(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    monkeypatch.setattr(cli, "state_root", lambda: str(root))
    return root


def run_last(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any], str]:
    code = cli.main(["--json", "last", *args])
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def test_repo_needs_no_tree(
    state: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    add_run(state, DAY, commit=OTHER)
    code, document, _ = run_last(capsys, "--tier", "lite", "--repo", REPO)
    assert code == 0
    schema_util.assert_valid("cli/last", document)
    assert document["any_branch"] is True and document["commit"] == OTHER
    assert (document["repo"], document["tier"], document["coverage"]) == (REPO, "lite", "all")


def test_nothing_found_is_exit_10(
    state: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code, document, err = run_last(capsys, "--tier", "full", "--repo", REPO)
    assert code == 10
    assert document["error"]["code"] == "not_found"
    schema_util.assert_valid("cli/error", document)
    assert "not_found" in err


def test_outside_a_tree_without_repo_is_not_a_work_tree(
    state: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code, document, _ = run_last(capsys, "--tier", "lite")
    assert code == 2 and document["error"]["code"] == "not_a_work_tree"


DECLARED = "version: 1\nlite:\n  - run: ['true']\nfull:\n  - run: ['true']\n"


def configure(**repo: Any) -> None:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"repos": {REPO: repo}}), encoding="utf-8")


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A tree of REPO that declares a committed file, enabled in user config."""
    repo = make_repo(tmp_path / "work")
    git(repo, "remote", "add", "origin", f"https://{REPO}.git")
    (repo / ".verifyctl.yaml").write_text(DECLARED, encoding="utf-8")
    configure(enabled=True)
    monkeypatch.chdir(repo)
    return repo


def current() -> str:
    """The digest of the declaration in force in the current directory."""
    here = tree.locate(".", HardGit.find(SubprocessGateway(), os.environ, shutil.which("git")))
    config = load_config(None)
    loaded = declaration.load(here.root, config, REPO)
    digest = declaration.digest(loaded, config, REPO)
    assert digest is not None
    return digest


def under(digest: str | None, source: str = "committed") -> dict[str, Any]:
    info: dict[str, Any] = {"source": source, "differs_from_base": False}
    if digest is not None:
        info["digest"] = digest
    return {"declaration": info}


def test_in_a_tree_only_the_history_of_head_counts(
    state: Path, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = commit_all(work, "one")
    second = commit_all(work, "two")
    git(work, "checkout", "-q", "-b", "side", first)
    side = commit_all(work, "side")
    git(work, "checkout", "-q", "-")
    add_run(state, 3 * DAY, commit=first, **under(current()))
    on_history = add_run(state, 2 * DAY, commit=second, **under(current()))
    add_run(state, DAY, commit=side, **under(current()))  # newest, but on another branch
    code, document, _ = run_last(capsys, "--tier", "lite")
    assert code == 0
    schema_util.assert_valid("cli/last", document)
    assert (document["run_id"], document["commit"], document["any_branch"]) == (
        on_history.name,
        second,
        False,
    )
    code, document, _ = run_last(capsys, "--tier", "lite", "--any-branch")
    assert (code, document["commit"], document["any_branch"]) == (0, side, True)


def test_a_commit_that_is_not_in_the_clone_is_skipped(
    state: Path, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = commit_all(work, "one")
    add_run(state, 2 * DAY, commit=head, **under(current()))
    add_run(state, DAY, commit=OTHER, **under(current()))
    code, document, _ = run_last(capsys, "--tier", "lite")
    assert (code, document["commit"]) == (0, head)


def test_a_pass_of_a_worktree_of_the_same_repo_counts(
    state: Path, work: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    head = commit_all(work, "one")
    add_run(state, DAY, commit=head, tree=str(tmp_path / "linked"), **under(current()))
    code, document, _ = run_last(capsys, "--tier", "lite")
    assert (code, document["tree"]) == (0, str(tmp_path / "linked"))


def test_an_unborn_head_has_no_history(
    state: Path, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_run(state, DAY, commit=OTHER, **under(current()))
    code, document, _ = run_last(capsys, "--tier", "lite")
    assert (code, document["error"]["code"]) == (10, "not_found")
    code, document, _ = run_last(capsys, "--tier", "lite", "--any-branch")
    assert code == 0


def test_a_tree_without_a_repo_id_is_not_found(
    state: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "bare")
    commit_all(repo)
    monkeypatch.chdir(repo)
    code, document, _ = run_last(capsys, "--tier", "lite")
    assert (code, document["error"]["code"]) == (10, "not_found")


def test_human_output_is_one_line(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    add_run(state, DAY)
    assert cli.main(["last", "--tier", "lite", "--repo", REPO]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"{SHA} lite 2026-12-21T14:00:09Z 2026")
    assert out.count("\n") == 1


def test_result_helper_is_a_clean_pass() -> None:
    assert records.is_clean_pass(result())
