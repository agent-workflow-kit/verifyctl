"""The "Linked worktrees" lines of interface.md (Calling from a hook), checked against real
``git worktree add`` worktrees under a root outside the repository. Nothing here is mocked except
the owner of a path, for the one case a test cannot create (a tree of another user)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from tests.run_util import ID, configure, record_dirs, state_root
from verifyctl import cli, tree
from verifyctl.gateway import ChildSpec, SubprocessGateway

DECLARATION = "version: 1\nlite:\n  - {name: check, run: [sh, -c, 'echo ran > ran.txt']}\n"
CLEAN = "version: 1\nlite:\n  - {name: check, run: ['true']}\n"
FAILING = "version: 1\nlite:\n  - {name: check, run: [sh, -c, 'exit 1']}\n"


def call(capsys: pytest.CaptureFixture[str], *argv: str, code: int | None = 0) -> dict[str, Any]:
    capsys.readouterr()
    exit_code = cli.main(["--json", *argv])
    captured = capsys.readouterr()
    if code is not None:
        assert exit_code == code, captured.err
    document: dict[str, Any] = json.loads(captured.out)
    return document


def make_main(tmp_path: Path, declaration: str = DECLARATION, remote: bool = True) -> Path:
    main = make_repo(tmp_path / "main" / "shop")
    if remote:
        git(main, "remote", "add", "origin", f"https://{ID}.git")
    (main / ".verifyctl.yaml").write_text(declaration, encoding="utf-8")
    commit_all(main, "initial")
    return main


def add_worktree(main: Path, tmp_path: Path, name: str = "second") -> Path:
    """A linked worktree under a root of its own, outside the main checkout."""
    path = tmp_path / "worktrees" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    git(main, "worktree", "add", "-q", "-b", name, str(path))
    return path


def run_in(
    capsys: pytest.CaptureFixture[str], root: Path, *argv: str, code: int | None = 0
) -> dict[str, Any]:
    return call(capsys, "--tree", str(root), *argv, code=code)


def test_a_linked_worktree_has_the_repo_id_of_the_main_checkout_and_its_own_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = make_main(tmp_path)
    second = add_worktree(main, tmp_path)
    configure({ID: {"enabled": True}})
    (main / "one.txt").write_text("1")
    (second / "two.txt").write_text("2")
    (second / "three.txt").write_text("3")
    first = run_in(capsys, main, "run", "--tier", "lite")
    other = run_in(capsys, second, "run", "--tier", "lite")
    schema_util.assert_valid("cli/run", first)
    schema_util.assert_valid("cli/run", other)
    assert (first["result"], other["result"]) == ("pass", "pass")
    assert first["repo"] == other["repo"] == ID  # one `enabled` entry covers both
    assert (first["tree"], other["tree"]) == (str(main.resolve()), str(second.resolve()))
    assert (first["changed_count"], other["changed_count"]) == (1, 2)  # its own changed files
    assert (main / "ran.txt").exists() and (second / "ran.txt").exists()
    assert len(record_dirs()) == 2


def test_a_local_entry_with_the_clone_of_either_checkout_covers_both_without_a_remote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = make_main(tmp_path, remote=False)
    second = add_worktree(main, tmp_path)
    (second / "x.txt").write_text("x")
    # without an entry the repository has no repo id and nothing is declared
    nothing = run_in(capsys, main, "run", "--tier", "lite", code=10)
    assert nothing["result"] == "not_declared"
    assert nothing["reason"] in ("no_declaration", "not_enabled")
    for clone in (main, second):
        configure({"local/shop": {"clone": str(clone), "enabled": True}})
        for root in (main, second):
            (root / "ran.txt").unlink(missing_ok=True)
            found = run_in(capsys, root, "run", "--tier", "lite", "--scope", "all")
            assert (found["repo"], found["result"]) == ("local/shop", "pass")


def test_a_repository_with_no_remote_and_no_entry_is_allowed_unverified_by_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = make_main(tmp_path, remote=False)
    second = add_worktree(main, tmp_path)
    (second / "x.txt").write_text("x")
    configure({})
    document = run_in(capsys, second, "decide", "--tier", "lite")
    assert (document["decision"], document["verified"]) == ("allow", False)
    assert document["code"] in ("no_declaration", "not_enabled")
    assert not (second / "ran.txt").exists()


@pytest.mark.parametrize("which", ["root", "git_dir"])
def test_a_linked_worktree_of_another_owner_is_refused_untrusted_tree(
    which: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main = make_main(tmp_path)
    second = add_worktree(main, tmp_path)
    configure({ID: {"enabled": True}})
    (second / "x.txt").write_text("x")
    foreign = Path(os.path.realpath(main / ".git" / "worktrees" / "second"))
    real = tree._owner  # noqa: SLF001
    target = second.resolve() if which == "root" else foreign

    def owner(path: str) -> int:
        return os.geteuid() + 1 if Path(path).resolve() == target else real(path)

    defaults = tree.locate.__kwdefaults__
    assert defaults is not None
    monkeypatch.setitem(defaults, "owner_of", owner)  # a default, bound when locate was defined
    document = run_in(capsys, second, "run", "--tier", "lite", code=20)
    assert document["error"]["reason"] == "untrusted_tree"
    assert not (second / "ran.txt").exists()
    ok = run_in(capsys, main, "run", "--tier", "lite", code=None)
    assert "error" not in ok or ok["error"]["reason"] != "untrusted_tree"


def test_two_worktrees_run_at_the_same_time_without_blocking_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each step waits for the file the other one writes: they only end if both run at once."""
    meet = tmp_path / "meet"
    meet.mkdir()
    monkeypatch.setenv("MEET", str(meet))
    text = (
        "version: 1\nlite:\n  - name: meet\n    timeout: 60s\n"
        '    run: [sh, -c, \'touch "$MEET/$(basename "$VERIFYCTL_TREE")"; i=0; '
        'while [ $(ls "$MEET" | wc -l) -lt 2 ] && [ $i -lt 300 ]; '
        "do i=$((i+1)); sleep 0.1; done; "
        'ls "$MEET" | wc -l > seen.txt\']\n'
    )
    main = make_main(tmp_path, text)
    second = tmp_path / "worktrees" / "other"
    second.parent.mkdir(parents=True)
    git(main, "worktree", "add", "-q", "-b", "other", str(second))
    configure({ID: {"enabled": True}})
    for root in (main, second):
        (root / "x.txt").write_text("x")
    children = []
    for root in (main, second):
        children.append(
            SubprocessGateway().start(
                ChildSpec(
                    (sys.executable, "-m", "verifyctl", "--json", "--tree", str(root))
                    + ("run", "--tier", "lite"),
                    env=os.environ,
                    cwd=str(tmp_path),
                    new_session=True,
                )
            )
        )
    documents = []
    for child in children:
        assert child.stdout is not None
        assert child.wait(timeout=90) == 0
        documents.append(json.loads(child.stdout.read()))
    assert [d["result"] for d in documents] == ["pass", "pass"]
    assert {d["tree"] for d in documents} == {str(main.resolve()), str(second.resolve())}
    # both steps saw both marker files: they were running at once
    assert (main / "seen.txt").read_text().strip() == "2"
    assert (second / "seen.txt").read_text().strip() == "2"


def test_a_removed_worktree_is_still_answered_by_last_show_run_and_prune(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = make_main(
        tmp_path, CLEAN
    )  # a step that leaves the tree clean: only then a pass is "clean"
    second = add_worktree(main, tmp_path)
    configure({ID: {"enabled": True}})
    older = run_in(capsys, second, "run", "--tier", "lite", "--scope", "all")
    ran = run_in(capsys, second, "run", "--tier", "lite", "--scope", "all")
    # runs of one second are ordered by the larger run id: the newest is not always the second
    older, ran = sorted((older, ran), key=lambda d: (d["started"], d["run_id"]))
    git(main, "worktree", "remove", "--force", str(second))
    assert not second.exists()

    stored = call(capsys, "show-run", ran["run_id"], "--json")
    assert stored["tree"] == str(second.resolve(strict=False)) and stored["result"] == "pass"
    by_repo = call(capsys, "last", "--tier", "lite", "--repo", ID)
    assert (by_repo["run_id"], by_repo["tree"]) == (ran["run_id"], ran["tree"])
    # `last` from the main checkout asks about repo id, commit and declaration, not about a tree:
    # the worktree was created at the same commit
    from_main = run_in(capsys, main, "last", "--tier", "lite")
    assert from_main["run_id"] == ran["run_id"]
    schema_util.assert_valid("cli/last", from_main)

    nothing = call(capsys, "prune", "--dry-run")
    assert nothing["removed"] == []  # younger than the age limit
    gone = call(capsys, "prune", "--older-than", "1ms")
    # the newest clean pass of the repo and tier is kept whatever its age, tree or no tree
    assert [item["run_id"] for item in gone["removed"]] == [older["run_id"]]
    assert [d.name for d in record_dirs()] == [ran["run_id"]]


def test_the_counter_of_a_removed_worktree_stays_until_prune_removes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main = make_main(tmp_path, FAILING)
    second = add_worktree(main, tmp_path)
    configure({ID: {"enabled": True}})
    (second / "x.txt").write_text("x")
    decided = run_in(capsys, second, "decide", "--tier", "lite")
    assert (decided["decision"], decided["attempt"], decided["counted"]) == ("block", 1, True)
    again = run_in(capsys, main, "decide", "--tier", "lite", "--scope", "all", "--no-count")
    assert again["attempt"] == 1  # the main checkout's counter is its own: nothing counted there
    counters = state_root() / "counters"
    assert len(list(counters.iterdir())) == 1
    git(main, "worktree", "remove", "--force", str(second))
    assert len(list(counters.iterdir())) == 1
    pruned = call(capsys, "prune", "--older-than", "1ms")
    assert pruned["counters_removed"] == 1
    assert list(counters.iterdir()) == []


def test_the_locks_of_the_worktrees_are_separate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import lock

    main = make_main(tmp_path)
    second = add_worktree(main, tmp_path)
    configure({ID: {"enabled": True}})
    (second / "x.txt").write_text("x")
    (main / "x.txt").write_text("x")
    with lock.acquire(str(state_root()), str(main.resolve()), 0, lambda: False):
        busy = run_in(capsys, main, "run", "--tier", "lite", "--wait", "0", code=20)
        assert busy["error"]["reason"] == "busy"
        free = run_in(capsys, second, "run", "--tier", "lite", "--wait", "0")
        assert free["result"] == "pass"
