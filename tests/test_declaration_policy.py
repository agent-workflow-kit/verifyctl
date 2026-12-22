"""``declaration_policy: base_only`` (issue #57) end to end on real repositories: the committed
file runs from the commit ``--base`` resolves to, never from the working tree."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git
from tests.run_util import ID, configure, project, verify
from verifyctl import cli
from verifyctl import config as config_module
from verifyctl.declaration import BASE_FILE_LIMIT

NAMED = "version: 1\nlite:\n  - {{name: {name}, run: [sh, -c, 'echo {name}']}}\n"
BASE = NAMED.format(name="strict")
WEAK = NAMED.format(name="weak")
FILE = ".verifyctl.yaml"
POLICY = {ID: {"enabled": True, "declaration_policy": "base_only"}}


def names(document: dict[str, Any]) -> list[str]:
    return [step["name"] for step in document["steps"]]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = project(tmp_path, monkeypatch, BASE)
    configure(POLICY)
    return path


def other(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0) -> dict[str, Any]:
    """A command that is not ``run``: its JSON, whose shape the other test modules check."""
    capsys.readouterr()
    assert cli.main(["--json", *argv]) == code
    return json.loads(capsys.readouterr().out)


def run(capsys: pytest.CaptureFixture[str], *extra: str, code: int | None = 0) -> dict[str, Any]:
    return verify(capsys, "run", "--tier", "lite", "--scope", "all", *extra, code=code)[0]


# --- config ---


@pytest.mark.parametrize("value", ["base_only", "working_tree"])
def test_the_policy_is_accepted_by_loader_and_schema(value: str) -> None:
    data = {"repos": {ID: {"declaration_policy": value}}}
    schema_util.assert_valid("config", data)
    configure({ID: {"declaration_policy": value}})
    assert config_module.load_config(None).repo(ID).declaration_policy == value


@pytest.mark.parametrize("value", ["merge_base", "", None, True, ["base_only"]])
def test_a_bad_policy_is_refused_by_loader_and_schema(value: Any) -> None:
    assert schema_util.errors("config", {"repos": {ID: {"declaration_policy": value}}})
    configure({ID: {"declaration_policy": value}})
    with pytest.raises(Exception, match="declaration_policy"):
        config_module.load_config(None)


def test_the_default_is_the_working_tree() -> None:
    assert config_module.Config().repo(ID).declaration_policy == "working_tree"


def test_the_declaration_file_has_no_policy_key(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / FILE).write_text(BASE + "declaration_policy: working_tree\n", encoding="utf-8")
    commit_all(repo)
    error = run(capsys, code=2)["error"]
    assert error["code"] == "invalid_declaration"


# --- the base file runs ---


def test_the_base_file_runs_and_says_so(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    document = run(capsys)
    assert names(document) == ["strict"]
    declared = document["declaration"]
    assert (declared["source"], declared["read_from"]) == ("committed", "base")
    assert declared["differs_from_base"] is False


def test_the_default_policy_reports_the_working_tree(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure({ID: {"enabled": True}})
    assert run(capsys)["declaration"]["read_from"] == "working_tree"


def test_a_weakened_working_tree_file_is_not_run(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trusted = run(capsys)["declaration"]["digest"]
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    document = run(capsys)
    assert names(document) == ["strict"]
    assert document["declaration"]["differs_from_base"] is True
    assert document["declaration"]["digest"] == trusted


def test_the_default_policy_would_have_run_the_weakened_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure({ID: {"enabled": True}})
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    assert names(run(capsys)) == ["weak"]


def test_a_deleted_or_unparsable_working_tree_file_differs_and_is_not_invalid(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / FILE).write_bytes(b"\xff{ not: [yaml")
    broken = run(capsys)
    assert (names(broken), broken["declaration"]["differs_from_base"]) == (["strict"], True)
    (repo / FILE).unlink()
    gone = run(capsys)
    assert (names(gone), gone["declaration"]["differs_from_base"]) == (["strict"], True)
    (repo / FILE).symlink_to("/dev/null")
    linked = run(capsys)
    assert (names(linked), linked["declaration"]["differs_from_base"]) == (["strict"], True)


def test_a_comment_only_edit_does_not_differ(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / FILE).write_text("# note\n" + BASE, encoding="utf-8")
    assert run(capsys)["declaration"]["differs_from_base"] is False


def test_dry_run_reads_the_base_too(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    document = verify(capsys, "run", "--tier", "lite", "--scope", "all", "--dry-run")[0]
    assert document["declaration"]["read_from"] == "base"
    assert [s["name"] for s in document["steps"]] == ["strict"]


# --- the anchor is the --base commit ---


def test_reset_soft_to_an_ancestor_does_not_move_the_anchor(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / FILE).write_text(NAMED.format(name="second"), encoding="utf-8")
    second = commit_all(repo, "second")
    git(repo, "reset", "--soft", first)  # the session moves HEAD and so the merge base
    document = run(capsys, "--base", second)
    assert names(document) == ["second"]  # the commit the caller named, not the merge base
    assert document["base"]["merge_base"] == first
    assert document["base"]["commit"] == second
    # differs_from_base: the working tree file equals the --base commit's, so false
    assert document["declaration"]["differs_from_base"] is False


def test_a_committed_edit_after_the_base_is_not_run(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    commit_all(repo, "weaken")
    document = run(capsys, "--base", base)
    assert names(document) == ["strict"]
    assert document["declaration"]["differs_from_base"] is True


def test_decide_runs_the_declaration_at_the_base_and_reports_the_base(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    strict = run(capsys)["declaration"]["digest"]
    (repo / FILE).write_text(WEAK, encoding="utf-8")  # an edit the session made
    decision = other(capsys, "decide", "--tier", "lite", "--scope", "all")
    assert decision["base"] == base
    assert decision["merge_base"] == base
    assert decision["decision"] == "allow"
    assert decision["declaration_digest"] == strict  # the committed file ran, not the edit


# --- absent or unreadable at the base ---


def _no_declaration(document: dict[str, Any]) -> None:
    assert (document["result"], document["reason"]) == ("not_declared", "no_declaration")
    assert document["declaration"]["source"] == "none"
    assert document["declaration"]["read_from"] is None


def test_no_file_at_the_base_is_no_declaration_even_with_one_in_the_working_tree(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "rm", "-q", FILE)
    commit_all(repo, "remove")
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    _no_declaration(run(capsys, code=10))


def test_an_untracked_file_is_no_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, None)
    configure(POLICY)
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    _no_declaration(run(capsys, code=10))


@pytest.mark.parametrize("kind", ["symlink", "oversize", "directory"])
def test_an_unreadable_base_file_is_no_declaration(
    repo: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    git(repo, "rm", "-q", FILE)
    if kind == "symlink":
        (repo / "real.yaml").write_text(BASE, encoding="utf-8")
        (repo / FILE).symlink_to("real.yaml")
    elif kind == "oversize":
        (repo / FILE).write_text(BASE + "#" * (BASE_FILE_LIMIT + 1) + "\n", encoding="utf-8")
    else:
        (repo / FILE).mkdir()
        (repo / FILE / "x").write_text("x", encoding="utf-8")
    commit_all(repo, "unreadable")
    (repo / ".keep").write_text("", encoding="utf-8")
    _no_declaration(run(capsys, code=10))


@pytest.mark.parametrize("text", [b"\xff{", b"version: 2\n", b"- a\n- b\n", b"a: &x [*x]\n"])
def test_an_invalid_base_file_is_invalid_declaration(
    repo: Path, capsys: pytest.CaptureFixture[str], text: bytes
) -> None:
    (repo / FILE).write_bytes(text)
    commit_all(repo, "invalid")
    error = run(capsys, code=2)["error"]
    assert error["code"] == "invalid_declaration"
    (repo / FILE).write_text(BASE, encoding="utf-8")  # a valid working tree file does not help
    assert run(capsys, code=2)["error"]["code"] == "invalid_declaration"


def test_a_base_step_dir_outside_the_tree_is_invalid(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / FILE).write_text(
        "version: 1\nlite:\n  - {run: ['true'], dir: nowhere}\n", encoding="utf-8"
    )
    commit_all(repo, "dir")
    assert run(capsys, code=2)["error"]["code"] == "invalid_declaration"


def test_a_repository_without_a_commit_is_no_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.git_util import make_repo

    repo = make_repo(tmp_path / "empty")
    git(repo, "remote", "add", "origin", f"https://{ID}.git")
    (repo / FILE).write_text(BASE, encoding="utf-8")
    configure(POLICY)
    monkeypatch.chdir(repo)
    _no_declaration(run(capsys, code=10))


# --- load order ---


def test_a_bad_base_comes_before_no_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    configure(POLICY)
    assert run(capsys, "--base", "nope", code=2)["error"]["code"] == "bad_base"


def test_a_repo_that_is_not_enabled_is_decided_before_any_git_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    configure({ID: {"enabled": False, "declaration_policy": "base_only"}})
    document = run(capsys, "--base", "nope", code=10)
    assert (document["result"], document["reason"]) == ("not_declared", "not_enabled")


def test_a_bad_base_under_the_default_policy_is_still_after_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    document = run(capsys, "--base", "nope", code=10)
    assert document["reason"] == "no_declaration"


# --- user config ---


def test_a_user_config_declaration_is_used_unchanged(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = {"version": 1, "lite": [{"name": "mine", "run": ["true"]}]}
    configure({ID: {"enabled": True, "declaration_policy": "base_only", "declaration": mine}})
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    document = run(capsys, "--base", "nope" if False else "HEAD")
    assert names(document) == ["mine"]
    declared = document["declaration"]
    assert (declared["source"], declared["read_from"], declared["differs_from_base"]) == (
        "user_config",
        None,
        None,
    )


# --- validate, show-declaration, last read HEAD ---


def test_show_declaration_and_validate_read_the_file_at_head(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / FILE).write_text(WEAK, encoding="utf-8")
    shown = other(capsys, "show-declaration")
    assert shown["source"] == "committed"
    assert shown["declaration"]["lite"][0]["name"] == "strict"
    other(capsys, "validate")
    git(repo, "rm", "-q", "--cached", FILE)
    git(repo, "commit", "-q", "-m", "untrack")
    gone = other(capsys, "show-declaration", code=10)
    assert gone["declaration"] is None
    assert gone["reason"] == "no_declaration"


def test_last_uses_the_declaration_at_head(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    document = run(capsys)
    assert document["result"] == "pass"
    found = other(capsys, "last", "--tier", "lite")
    assert found["run_id"] == document["run_id"]
    assert found["declaration"]["digest"] == document["declaration"]["digest"]


def test_last_prints_where_the_declaration_was_read_from(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys)
    found = other(capsys, "last", "--tier", "lite")
    assert found["declaration"]["read_from"] == "base"
    schema_util.assert_valid("cli/last", found)
    configure({ID: {"enabled": True}})
    run(capsys)
    assert other(capsys, "last", "--tier", "lite")["declaration"]["read_from"] == "working_tree"


def test_last_follows_head_not_the_working_tree(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = run(capsys)
    (repo / FILE).write_text(WEAK, encoding="utf-8")  # HEAD still holds the strict file
    assert other(capsys, "last", "--tier", "lite")["run_id"] == document["run_id"]
    commit_all(repo, "weaken")  # now the file in HEAD is another declaration
    capsys.readouterr()
    assert cli.main(["--json", "last", "--tier", "lite"]) == 10
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_found"


def test_the_changed_files_use_the_base_the_declaration_was_read_from(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--base`` is resolved once; HEAD moving while the lock is awaited changes only the
    commit and the merge base, never the declaration or the base commit."""
    from verifyctl import changes, lock

    first = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "other.txt").write_text("x", encoding="utf-8")
    commit_all(repo, "second")
    git(repo, "tag", "moving", first)
    pinned_digest = run(capsys, "--base", "moving")["declaration"]["digest"]
    resolved: list[str] = []
    real = changes.resolve_base

    def counting(repo_: Any, tree_: Any, ref: str, head: Any, pinned: str | None = None) -> Any:
        if pinned is None:
            resolved.append(ref)  # a resolution of the value the user typed
        return real(repo_, tree_, ref, head, pinned)

    real_acquire = lock.acquire

    def moving(*args: Any, **kwargs: Any) -> Any:
        git(repo, "tag", "-f", "moving", "HEAD")  # the ref moves ...
        (repo / FILE).write_text(WEAK, encoding="utf-8")  # the new HEAD weakens the file
        commit_all(repo, "third")  # ... and so does HEAD, while waiting
        return real_acquire(*args, **kwargs)

    monkeypatch.setattr(changes, "resolve_base", counting)
    monkeypatch.setattr(lock, "acquire", moving)
    document = run(capsys, "--base", "moving")
    after = git(repo, "rev-parse", "HEAD").decode().strip()
    assert resolved == ["moving"]
    assert document["base"]["commit"] != after
    assert document["commit"] == after
    assert document["base"]["merge_base"] == document["base"]["commit"]
    assert document["dirty"] is False
    assert names(document) == ["strict"]
    assert document["declaration"]["read_from"] == "base"
    assert document["declaration"]["digest"] == pinned_digest


def test_a_base_without_the_file_is_no_declaration_though_head_has_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git(repo, "rm", "-q", "--cached", FILE)
    git(repo, "commit", "-q", "-m", "untrack")
    older = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / FILE).write_text(BASE, encoding="utf-8")
    commit_all(repo, "add the file")
    (repo / "x.txt").write_text("x", encoding="utf-8")
    commit_all(repo, "more")
    _no_declaration(run(capsys, "--base", older, code=10))


def test_a_base_with_the_file_runs_though_head_lacks_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    older = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "rm", "-q", "--cached", FILE)
    git(repo, "commit", "-q", "-m", "untrack")
    (repo / FILE).unlink()
    document = run(capsys, "--base", older)
    assert names(document) == ["strict"]
    assert document["declaration"]["read_from"] == "base"


def test_an_unreadable_file_at_head_is_unused_with_an_accurate_reason(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / FILE).write_text(BASE + "#" * (BASE_FILE_LIMIT + 1) + "\n", encoding="utf-8")
    commit_all(repo, "oversize")
    (repo / FILE).write_text(BASE, encoding="utf-8")  # readable in the tree, unreadable at HEAD
    document = other(capsys, "validate")
    messages = [w["message"] for w in document["warnings"] if w["code"] == "file_unused"]
    assert messages
    assert "absent or unreadable at HEAD and declaration_policy is base_only" in messages[0]
    assert "not in HEAD" not in messages[0]


def test_load_without_a_repository_under_base_only_is_an_error_not_an_assert() -> None:
    from verifyctl import declaration
    from verifyctl.errors import ErrorCode, VerifyctlError

    entry = config_module.RepoEntry(enabled=True, declaration_policy="base_only")
    config = config_module.Config(repos={ID: entry})
    with pytest.raises(VerifyctlError) as raised:
        declaration.load("/nonexistent", config, ID, None, None)
    assert raised.value.code is ErrorCode.INTERNAL
