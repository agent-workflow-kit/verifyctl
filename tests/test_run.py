"""``verifyctl run`` end to end: real repositories, real configuration, the real step runner and
short real commands. Every way out that is not a pass is checked, and so is every way a pass could
be reported without the change being covered."""

from __future__ import annotations

import dataclasses
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from tests.git_util import commit_all, git, make_repo
from tests.run_util import (
    ID,
    configure,
    project,
    record_dirs,
    state_root,
    statuses,
    stored,
    touch,
    verify,
    without_empty_labels,
)
from verifyctl import cli, logs, run
from verifyctl.output import SCHEMA_VERSION

ONE = "version: 1\nlite:\n  - run: [sh, -c, 'echo hello']\nfull:\n  - run: ['true']\n"

PACKAGES = """\
version: 1
lite:
  - {name: top, run: [sh, -c, 'echo top']}
packages:
  a:
    paths: [a]
    lite:
      - {name: ta, run: [sh, -c, 'echo a'], dir: a}
  b:
    paths: [b]
    depends_on: [a]
    lite:
      - {name: tb, run: [sh, -c, 'echo b'], dir: b}
  c:
    paths: [c]
    full:
      - {name: fc, run: ['true'], dir: c}
"""
TREE = {"a/f": "a\n", "b/f": "b\n", "c/f": "c\n"}


# --- the passing run ---


def test_a_pass_is_recorded_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert (document["result"], document["reason"], document["_exit"]) == ("pass", None, 0)
    assert document["repo"] == ID and document["tree"] == str(repo.resolve())
    assert document["commit"] == git(repo, "rev-parse", "HEAD").decode().strip()
    assert (document["dirty"], document["changed_count"]) == (True, 1)
    assert document["changed_during_run"] is False
    assert document["scope"]["coverage"] == "all"
    assert document["declaration"]["source"] == "committed"
    assert document["declaration"]["differs_from_base"] is False
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", document["declaration"]["digest"])
    (step,) = document["steps"]
    assert (step["name"], step["status"], step["exit_code"]) == ("step-1", "pass", 0)
    assert Path(step["log"]).read_text() == "hello\n"
    assert (Path(step["log"]).stat().st_mode & 0o777) == 0o600
    # The record is the result, and the run is on the public log.
    assert document["labels"] == {}  # printed, but not stored (an older reader must read it)
    printed = {k: v for k, v in document.items() if k != "_exit"}
    assert stored(document["run_id"]) == without_empty_labels(printed)
    (line,) = (state_root() / "log.jsonl").read_text().splitlines()
    entry = json.loads(line)
    assert (entry["event"], entry["run_id"], entry["result"]) == ("run", document["run_id"], "pass")


def test_a_step_gets_its_environment_and_the_changed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "env.txt"
    script = (
        f'printf \'%s|%s|%s|%s|%s|%s\' "$VERIFYCTL_TIER" "$VERIFYCTL_PACKAGE" '
        f'"$VERIFYCTL_PACKAGES" "$VERIFYCTL_RUN_ID" "$VERIFYCTL_TREE" "$VERIFYCTL_BASE" > {out}; '
        f'cp "$VERIFYCTL_CHANGED_FILES" {tmp_path}/changed.bin'
    )
    text = json.dumps(
        {"version": 1, "packages": {"a": {"paths": ["a"], "lite": [{"run": ["sh", "-c", script]}]}}}
    )
    repo = project(tmp_path, monkeypatch, text, files=TREE)
    touch(repo, "a/new.txt")
    touch(repo, "z/other.txt")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["result"] == "pass"
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    expected = f"lite|a|a|{document['run_id']}|{repo.resolve()}|{head}"
    assert out.read_text() == expected
    assert (tmp_path / "changed.bin").read_bytes() == b"a/new.txt\0z/other.txt\0"
    kept = state_root() / "runs"
    assert any(kept.rglob("changed-files"))


def test_a_run_from_a_linked_worktree_without_a_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No remote: a local id names the main checkout, and a linked worktree has the same id."""
    declaration = {"version": 1, "lite": [{"run": ["sh", "-c", "pwd > where.txt"], "name": "w"}]}
    main = project(tmp_path, monkeypatch, None, remote=False)
    configure({"local/shop": {"clone": str(main), "declaration": declaration}})
    linked = tmp_path / "linked"
    git(main, "worktree", "add", "-q", "-b", "side", str(linked))
    monkeypatch.chdir(linked)
    touch(linked)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert (document["result"], document["repo"]) == ("pass", "local/shop")
    assert document["tree"] == str(linked.resolve())
    assert document["declaration"]["source"] == "user_config"
    assert document["declaration"]["differs_from_base"] is None
    assert (linked / "where.txt").read_text().strip() == str(linked.resolve())
    assert not (main / "where.txt").exists()
    # --tree works the same from elsewhere.
    monkeypatch.chdir(tmp_path)
    again, _ = verify(capsys, "run", "--tier", "lite", "--tree", str(linked))
    assert (again["result"], again["tree"]) == ("pass", str(linked.resolve()))


def test_a_user_config_declaration_needs_no_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite:\n  - run: ['false']\n", enabled=False)
    configure({ID: {"declaration": {"version": 1, "lite": [{"run": ["true"]}]}}})
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert (document["result"], document["declaration"]["source"]) == ("pass", "user_config")


# --- not declared: decided before git change detection and the lock ---


@pytest.mark.parametrize(
    ("declaration", "enabled", "reason"),
    [
        (None, True, "no_declaration"),
        ("version: 1\nlite: [{run: ['true']}]\n", False, "not_enabled"),
    ],
)
def test_nothing_declared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    declaration: str | None,
    enabled: bool,
    reason: str,
) -> None:
    repo = project(tmp_path, monkeypatch, declaration, enabled=enabled)
    touch(repo)
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--base", "no-such-ref", "--scope", "nope", code=10
    )
    assert (document["result"], document["reason"]) == ("not_declared", reason)
    assert document["commit"] == git(repo, "rev-parse", "HEAD").decode().strip()
    for null in ("base", "dirty", "changed_count", "scope"):
        assert document[null] is None
    assert (document["packages"], document["missing"], document["steps"]) == ([], [], [])
    assert document["declaration"] == {
        "source": "none",
        "differs_from_base": None,
        "digest": None,
        "read_from": None,
        "wrapped": False,
    }
    assert not (state_root() / "runs").exists()


def test_a_file_that_is_not_enabled_is_not_parsed_or_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, "{{ not yaml: [", enabled=False)
    document, _ = verify(capsys, "run", "--tier", "full", code=10)
    assert document["reason"] == "not_enabled"


def test_nothing_declared_in_a_repository_without_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo(tmp_path / "fresh")
    monkeypatch.chdir(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=10)
    assert (document["reason"], document["commit"], document["repo"]) == (
        "no_declaration",
        None,
        None,
    )


def test_a_repo_without_an_id_cannot_enable_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE, remote=False)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=10)
    assert (document["reason"], document["repo"], document["steps"]) == ("not_enabled", None, [])
    assert not (repo / "change.txt.out").exists()


# --- invalid input runs nothing and writes no record ---


@pytest.mark.parametrize(
    "text",
    [
        "version: 2\nlite: [{run: ['true']}]\n",
        "version: 1\nlite:\n  - run: ['true']\n  - run: ['true']\n    dir: missing\n",
        "version: 1\nlite:\n  - run: ['true']\n    dir: .git\n",
        "version: 1\nlite:\n  - run: ['true']\n    bogus: 1\n",
        "&a version: 1\n",
    ],
)
def test_an_invalid_declaration_runs_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    text: str,
) -> None:
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=2)
    assert document["error"]["code"] == "invalid_declaration"
    assert not (state_root() / "runs").exists()


def test_an_invalid_config_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE, bogus_key=1)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=2)
    assert document["error"]["code"] == "invalid_config"
    assert not (state_root() / "runs").exists()


def test_a_bad_base_and_an_unknown_package_are_usage_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    touch(repo)
    bad, _ = verify(capsys, "run", "--tier", "lite", "--base", "no-such-ref", code=2)
    assert bad["error"]["code"] == "bad_base"
    unknown, _ = verify(capsys, "run", "--tier", "lite", "--scope", "nope", code=2)
    assert unknown["error"]["code"] == "usage"
    assert not (state_root() / "runs").exists()


def test_not_a_working_tree_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure()
    monkeypatch.chdir(tmp_path)
    document, _ = verify(capsys, "run", "--tier", "lite", code=2)
    assert document["error"]["code"] == "not_a_work_tree"


# --- not_declared outcomes of a declared tier ---


def test_no_changes_is_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, ONE)
    document, err = verify(capsys, "run", "--tier", "lite", code=22)
    assert (document["result"], document["reason"]) == ("not_declared", "no_changes")
    assert (document["steps"], document["changed_count"], document["dirty"]) == ([], 0, False)
    assert document["scope"]["coverage"] == "partial"
    assert not (state_root() / "runs").exists()  # no step started, so no record
    assert not (state_root() / "log.jsonl").exists()
    cli.main(["run", "--tier", "lite"])
    assert "no changed files since HEAD; pass --base or --scope all" in capsys.readouterr().out
    assert err == ""


def test_a_commit_made_after_the_work_has_no_changes_against_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A worker that committed and ran with the default base verified nothing."""
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    commit_all(repo, "work")
    document, _ = verify(capsys, "run", "--tier", "lite", code=22)
    assert document["reason"] == "no_changes"
    base, _ = verify(capsys, "run", "--tier", "lite", "--base", "HEAD~1")
    assert (base["result"], base["changed_count"]) == ("pass", 1)
    assert base["base"]["ref"] == "HEAD~1"
    assert base["base"]["merge_base"] == git(repo, "rev-parse", "HEAD~1").decode().strip()
    assert base["dirty"] is False


def test_scope_all_runs_without_changes_and_is_covered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, ONE)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert (document["result"], document["scope"]["coverage"]) == ("pass", "all")
    assert document["changed_count"] == 0


def test_an_empty_tier_is_no_steps_and_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite: []\nfull: [{run: ['true']}]\n")
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=10)
    assert (document["result"], document["reason"], document["steps"]) == (
        "not_declared",
        "no_steps",
        [],
    )
    assert not (state_root() / "runs").exists()


def test_a_tier_nothing_declares_is_tier_missing_and_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nfull:\n  - run: ['true']\n")
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=23)
    assert (document["result"], document["reason"], document["steps"]) == (
        "not_declared",
        "tier_missing",
        [],
    )
    assert document["scope"]["coverage"] == "partial"
    assert not (state_root() / "runs").exists()


def test_tier_missing_in_a_package_runs_the_rest_and_lists_the_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    touch(repo)  # outside every package: all packages are selected, c has no lite
    document, _ = verify(capsys, "run", "--tier", "lite", code=23)
    assert (document["result"], document["reason"]) == ("not_declared", "tier_missing")
    assert document["missing"] == ["c"]
    assert [(s["package"], s["status"]) for s in document["steps"]] == [
        (None, "pass"),
        ("a", "pass"),
        ("b", "pass"),
    ]
    assert document["scope"]["coverage"] == "partial"
    assert stored(document["run_id"])["reason"] == "tier_missing"
    # The steps that ran are on record, so the exit code is the only thing that is not 0.
    log = json.loads((state_root() / "log.jsonl").read_text().splitlines()[0])
    assert (log["result"], log["reason"], log["coverage"]) == (
        "not_declared",
        "tier_missing",
        "partial",
    )


def test_a_failed_step_wins_over_a_missing_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = PACKAGES.replace("echo top", "exit 3")
    repo = project(tmp_path, monkeypatch, text, files=TREE)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], document["reason"]) == ("fail", "step_failed")
    assert document["missing"] == ["c"]


# --- failing steps ---


FAILING = """\
version: 1
lite:
  - {name: first, run: [sh, -c, 'echo boom; exit 3']}
  - {name: second, run: [sh, -c, 'echo ran > second.txt']}
"""


def test_a_failed_step_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, FAILING)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], document["reason"]) == ("fail", "step_failed")
    assert statuses(document) == ["fail", "pass"]
    assert document["steps"][0]["exit_code"] == 3
    assert (repo / "second.txt").exists()
    assert Path(document["steps"][0]["log"]).read_text() == "boom\n"
    assert Path(document["steps"][1]["log"]).name == "002-second.log"
    assert stored(document["run_id"])["result"] == "fail"
    log = json.loads((state_root() / "log.jsonl").read_text().splitlines()[0])
    assert (log["failed"], log["steps"]) == (1, 2)


def test_a_step_killed_by_a_signal_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite:\n  - run: [sh, -c, 'kill -9 $$']\n")
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    (step,) = document["steps"]
    assert (step["status"], step["signal"], document["reason"]) == ("fail", 9, "step_failed")


def test_a_timeout_is_a_failure_and_later_steps_still_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\nlite:\n"
        "  - {name: slow, run: [sleep, '30'], timeout: 300ms}\n"
        "  - {name: after, run: [sh, -c, 'echo ok > after.txt']}\n"
    )
    repo = project(tmp_path, monkeypatch, text, kill_grace="1s")
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], document["reason"]) == ("fail", "step_failed")
    assert statuses(document) == ["timeout", "pass"]
    assert (repo / "after.txt").exists()


def test_a_command_that_cannot_start_is_an_error_and_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nlite:\n  - run: [no-such-command-verifyctl-test]\n"
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, err = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], statuses(document)) == ("fail", ["error"])
    assert "step step-1" in err  # why, on stderr: the result has no field for it


def test_a_step_dir_replaced_by_an_earlier_step_is_an_error_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\nlite:\n"
        "  - {name: swap, run: [sh, -c, 'rmdir sub && ln -s .git sub']}\n"
        "  - {name: use, run: [sh, -c, 'echo x > marker.txt'], dir: sub}\n"
    )
    repo = project(tmp_path, monkeypatch, text, files={"sub/f": "f\n"})
    (repo / "sub" / "f").unlink()
    (repo / "sub").rmdir()
    (repo / "sub").mkdir()  # the declaration loads: sub is a directory
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert statuses(document) == ["pass", "error"]
    assert not (repo / ".git" / "marker.txt").exists()
    assert document["steps"][1]["log"] is None
    assert document["steps"][1]["cause"] == "not_started"  # D34: an error always has a cause


def test_the_output_of_a_step_is_masked_also_when_its_variable_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "s3cr3t-value-0123456789"
    monkeypatch.setenv("MY_TEST_SECRET", secret)
    monkeypatch.setenv("MY_OTHER_SECRET", secret + "-b")
    text = (
        "version: 1\nlite:\n"
        f"  - {{name: literal, run: [sh, -c, 'echo {secret}']}}\n"
        "  - {name: env, run: [sh, -c, 'echo \"[$MY_OTHER_SECRET][${MY_TEST_SECRET-gone}]\"']}\n"
    )
    repo = project(
        tmp_path,
        monkeypatch,
        text,
        mask_env=["MY_TEST_SECRET", "MY_OTHER_SECRET"],
        drop_env=["MY_TEST_SECRET"],
    )
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    first, second = (Path(s["log"]).read_text() for s in document["steps"])
    assert first == "[masked]\n"  # dropped from the step, still masked
    assert second == "[[masked]][gone]\n"


def test_a_log_that_cannot_be_written_is_a_warning_and_the_step_keeps_its_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from verifyctl.errors import ErrorCode, VerifyctlError

    def refuse(self: logs.StepLog, *args: Any) -> logs.LogFile:
        raise VerifyctlError(ErrorCode.INTERNAL, "cannot write the step log: disk full")

    monkeypatch.setattr(logs.StepLog, "save", refuse)
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    document, err = verify(capsys, "run", "--tier", "lite")
    (step,) = document["steps"]
    assert (document["result"], step["status"], step["log"], step["truncated"]) == (
        "pass",
        "pass",
        None,
        False,
    )
    assert "disk full" in err


# --- selection and coverage ---


def names(document: dict[str, Any]) -> list[str]:
    return [s["name"] for s in document["steps"]]


def test_auto_selects_what_changed_and_its_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    touch(repo, "a/new.txt")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert names(document) == ["top", "ta", "tb"]
    assert document["packages"] == ["a", "b"]
    # c was not selected: the run says what it did not cover, not that it is partial in result.
    assert document["scope"] == {
        "requested": ["auto"],
        "coverage": "partial",
        "uncovered": [],
        "uncovered_repo_wide": False,
    }
    assert document["result"] == "pass"


def test_a_change_to_the_declaration_selects_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    (repo / ".verifyctl.yaml").write_text(PACKAGES + "\n# edit\n", encoding="utf-8")
    document, _ = verify(capsys, "run", "--tier", "lite", code=23)
    assert document["packages"] == ["a", "b", "c"]
    assert document["declaration"]["differs_from_base"] is False  # a comment: same parsed file


def test_naming_packages_reports_what_auto_would_have_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    touch(repo, "a/new.txt")
    touch(repo, "b/new.txt")
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "a")
    assert document["result"] == "pass"  # uncovered never changes the result: the caller checks
    assert names(document) == ["ta"]
    assert document["scope"] == {
        "requested": ["a"],
        "coverage": "partial",
        "uncovered": ["b"],
        "uncovered_repo_wide": True,
    }


def test_scope_all_covers_everything_only_when_every_package_declares_the_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    touch(repo, "a/new.txt")
    document, _ = verify(capsys, "run", "--tier", "full", "--scope", "all", code=23)
    assert (document["reason"], document["missing"], document["scope"]["coverage"]) == (
        "tier_missing",
        ["a", "b"],
        "partial",
    )


def test_a_fully_covered_pass_with_packages_is_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\npackages:\n"
        "  a: {paths: [a], lite: [{run: ['true']}], full: []}\n"
        "  b: {paths: [b], lite: []}\n"
    )
    repo = project(tmp_path, monkeypatch, text, files=TREE)
    touch(repo, "a/new.txt")
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all", code=0)
    assert (document["result"], document["scope"]["coverage"]) == ("pass", "all")


def test_a_pass_on_one_package_is_not_a_pass_of_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing package that was not selected is invisible to the result and visible in scope."""
    text = (
        "version: 1\npackages:\n"
        "  a: {paths: [a], lite: [{run: ['true']}]}\n"
        "  b: {paths: [b], lite: [{run: ['false']}]}\n"
    )
    repo = project(tmp_path, monkeypatch, text, files=TREE)
    touch(repo, "a/new.txt")
    touch(repo, "b/new.txt")
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "a")
    assert document["result"] == "pass"
    assert document["scope"]["coverage"] == "partial" and document["scope"]["uncovered"] == ["b"]
    # And a clean pass for ``last`` needs coverage all: this one is not.
    from verifyctl.records import is_clean_pass

    assert not is_clean_pass(stored(document["run_id"]))


# --- tree changes during the run ---


def test_changed_during_run_for_a_tracked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nlite:\n  - run: [sh, -c, 'echo more >> a/f']\n"
    project(tmp_path, monkeypatch, text, files=TREE)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert (document["result"], document["changed_during_run"]) == ("pass", True)
    from verifyctl.records import is_clean_pass

    assert not is_clean_pass(stored(document["run_id"]))


def test_a_new_untracked_file_is_not_a_change_during_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nlite:\n  - run: [sh, -c, 'echo x > created.txt']\n"
    project(tmp_path, monkeypatch, text)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert (document["result"], document["changed_during_run"]) == ("pass", False)


def test_a_commit_during_the_run_is_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nlite:\n  - run: [git, commit, -q, --allow-empty, -m, inside]\n"
    repo = project(tmp_path, monkeypatch, text)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert document["changed_during_run"] is True
    assert document["commit"] != git(repo, "rev-parse", "HEAD").decode().strip()


def test_a_tree_that_started_dirty_only_compares_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nlite:\n  - run: [sh, -c, 'echo more >> a/f']\n"
    repo = project(tmp_path, monkeypatch, text, files=TREE)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert (document["dirty"], document["changed_during_run"]) == (True, False)


# --- differs_from_base ---


def test_differs_from_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    same, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert same["declaration"]["differs_from_base"] is False
    (repo / ".verifyctl.yaml").write_text(ONE.replace("hello", "changed"), encoding="utf-8")
    edited, _ = verify(capsys, "run", "--tier", "lite")
    assert edited["declaration"]["differs_from_base"] is True
    commit_all(repo, "edit")
    committed, _ = verify(capsys, "run", "--tier", "lite", "--base", "HEAD~1")
    assert committed["declaration"]["differs_from_base"] is True  # against the base it differs
    default, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert default["declaration"]["differs_from_base"] is False  # the default base is HEAD


def test_differs_from_base_when_the_base_has_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, None, files={"x": "x\n"})
    (repo / ".verifyctl.yaml").write_text(ONE, encoding="utf-8")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["declaration"]["differs_from_base"] is True


# --- --dry-run ---


def test_a_dry_run_runs_nothing_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nlite:\n  - {name: w, run: [sh, -c, 'echo x > ran.txt'], timeout: 90s}\n"
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run")
    assert (document["dry_run"], document["result"], document["reason"]) == (True, None, None)
    assert document["steps"] == [
        {
            "package": None,
            "name": "w",
            "argv": ["sh", "-c", "echo x > ran.txt"],
            "dir": ".",
            "timeout_s": 90,
        }
    ]
    assert not (repo / "ran.txt").exists()
    assert not state_root().exists()


@pytest.mark.parametrize(
    ("tier", "dirty", "reason", "code"),
    [("lite", False, "no_changes", 22), ("full", True, "no_steps", 10)],
)
def test_a_dry_run_exits_with_the_code_of_the_result_the_real_run_would_give(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tier: str,
    dirty: bool,
    reason: str,
    code: int,
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite: [{run: ['true']}]\nfull: []\n")
    if dirty:
        touch(repo)
    document, _ = verify(capsys, "run", "--tier", tier, "--dry-run", code=code)
    assert (document["result"], document["reason"]) == ("not_declared", reason)
    assert not state_root().exists()


def test_a_step_that_cannot_start_has_its_cause_and_the_others_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\nlite:\n"
        "  - {name: ok, run: ['true']}\n"
        "  - {name: gone, run: [./no-such-tool]}\n"
        "  - {name: bad, run: [sh, -c, 'exit 3']}\n"
    )
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert [(s["status"], s["cause"]) for s in document["steps"]] == [
        ("pass", None),
        ("error", "not_started"),
        ("fail", None),
    ]


TWO_STEPS = """\
version: 1
lite:
  - {name: one, run: ['true'], timeout: 90s}
  - {name: two, run: ['true'], timeout: 30s}
"""


def test_a_dry_run_gives_the_bound_on_the_time_a_run_can_take(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, TWO_STEPS, kill_grace="4s", lock_wait="20s")
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run")
    # Per step: its timeout, then the grace of SIGTERM, 5 s for the output to close and the 2 s
    # that releasing an unkillable group can still wait.
    assert document["time_bound"] == {
        "steps_s": 120,
        "stop_s": 2 * (4 + 5 + 2),
        "hooks_s": 0,
        "lock_wait_s": 20,
        "total_s": 120 + 22 + 20,
    }
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", "--wait", "0")
    assert document["time_bound"]["lock_wait_s"] == 0
    assert document["time_bound"]["total_s"] == 142


def test_the_time_bound_of_a_run_that_has_no_step_is_the_lock_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, TWO_STEPS, lock_wait="20s")
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=22)
    assert document["time_bound"] == {
        "steps_s": 0,
        "stop_s": 0,
        "hooks_s": 0,
        "lock_wait_s": 20,  # the real run takes the lock before it looks for changes
        "total_s": 20,
    }


def test_the_time_bound_of_an_undeclared_tree_is_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)  # nothing declared: the real run takes no lock
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=10)
    assert document["time_bound"] == {
        "steps_s": 0,
        "stop_s": 0,
        "hooks_s": 0,
        "lock_wait_s": 0,
        "total_s": 0,
    }


def test_a_dry_run_with_a_missing_tier_lists_the_steps_that_would_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGES, files=TREE)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=23)
    assert document["reason"] == "tier_missing" and document["missing"] == ["c"]
    assert [s["name"] for s in document["steps"]] == ["top", "ta", "tb"]
    assert not state_root().exists()
    assert not (repo / "a" / "x").exists()


def test_a_dry_run_of_an_undeclared_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=10)
    assert (document["result"], document["reason"]) == ("not_declared", "no_declaration")


def test_a_dry_run_still_checks_the_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, "version: 9\n")
    verify(capsys, "run", "--tier", "lite", "--dry-run", code=2)


# --- --output ---


def test_output_gets_the_result_and_the_old_one_does_not_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    out = tmp_path / "result.json"
    out.write_text('{"old": true}')
    document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(out))
    assert json.loads(out.read_text()) == {k: v for k, v in document.items() if k != "_exit"}
    assert out.stat().st_mode & 0o777 == 0o600
    # A result that is not a pass is written too.
    clean = tmp_path / "again.json"
    clean.write_text("stale")
    (repo / "change.txt").unlink()
    commit_all(repo, "work")
    nochange, _ = verify(capsys, "run", "--tier", "lite", "--output", str(clean), code=22)
    assert json.loads(clean.read_text())["reason"] == nochange["reason"] == "no_changes"


def test_output_gets_the_error_envelope_and_not_a_stale_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 9\n")
    touch(repo)
    out = tmp_path / "result.json"
    out.write_text('{"result": "pass"}')
    document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(out), code=2)
    assert json.loads(out.read_text()) == {
        "schema_version": SCHEMA_VERSION,
        "error": document["error"],
    }


def test_output_replaces_a_symlink_and_never_writes_through_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    out = tmp_path / "result.json"
    out.symlink_to(victim)
    verify(capsys, "run", "--tier", "lite", "--output", str(out))
    assert victim.read_text() == "keep"
    assert not out.is_symlink() and json.loads(out.read_text())["result"] == "pass"


def test_output_that_is_not_a_file_is_a_usage_error_and_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(
        tmp_path, monkeypatch, "version: 1\nlite:\n  - run: [sh, -c, 'echo > ran.txt']\n"
    )
    touch(repo)
    out = tmp_path / "dir"
    out.mkdir()
    document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(out), code=2)
    assert document["error"]["code"] == "usage"
    assert not (repo / "ran.txt").exists()


def test_a_command_line_that_cannot_be_parsed_leaves_output_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, ONE)
    out = tmp_path / "result.json"
    out.write_text("old")
    verify(capsys, "run", "--tier", "bogus", "--output", str(out), code=2)
    verify(capsys, "run", "--tier", "lite", "--wait", "soon", "--output", str(out), code=2)
    assert out.read_text() == "old"


def test_output_that_cannot_be_written_is_not_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gone = tmp_path / "gone"
    gone.mkdir()
    text = f"version: 1\nlite:\n  - run: [rmdir, '{gone}']\n"
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    out = gone / "result.json"  # the directory is there at the start, and removed by the step
    document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(out), code=1)
    assert document["error"]["code"] == "internal"
    assert not out.exists()


# --- a signal before the first step, and one that arrives after a step ---


def _signal_self(signum: int) -> None:
    os.kill(os.getpid(), signum)


@pytest.mark.parametrize("signum", [2, 15, 1])  # SIGINT, SIGTERM, SIGHUP
def test_a_signal_before_the_first_step_is_an_error_and_runs_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    signum: int,
) -> None:
    from verifyctl import changes

    repo = project(
        tmp_path, monkeypatch, "version: 1\nlite:\n  - run: [sh, -c, 'echo > ran.txt']\n"
    )
    touch(repo)
    real = changes.detect

    def detect_then_signal(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        _signal_self(signum)
        return found

    monkeypatch.setattr(changes, "detect", detect_then_signal)
    out = tmp_path / "result.json"
    document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(out), code=12)
    assert document["error"]["code"] == "interrupted"
    assert json.loads(out.read_text()) == {
        "schema_version": SCHEMA_VERSION,
        "error": document["error"],
    }
    assert not (repo / "ran.txt").exists()
    assert not (state_root() / "runs").exists()  # no step started: no record


def test_a_signal_after_the_record_exists_marks_it_not_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(
        tmp_path, monkeypatch, "version: 1\nlite:\n  - run: [sh, -c, 'echo > ran.txt']\n"
    )
    touch(repo)
    real = changes.write_changed_files

    def write_then_signal(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        _signal_self(15)

    monkeypatch.setattr(changes, "write_changed_files", write_then_signal)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert document["error"]["code"] == "interrupted"
    assert not (repo / "ran.txt").exists()
    (directory,) = record_dirs()
    record = json.loads((directory / "record.json").read_text())
    assert (record["result"], record["reason"], statuses(record)) == (
        "fail",
        "interrupted",
        ["not_run"],
    )
    assert record["finished"] is not None and record["scope"]["coverage"] == "partial"


def test_a_signal_after_the_last_step_passed_still_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The signal arrives while leftovers are saved: the step stays ``pass``, the run is not."""
    real = logs.StepLog.save

    def save_then_signal(self: logs.StepLog, *args: Any) -> logs.LogFile:
        found = real(self, *args)
        _signal_self(15)
        return found

    monkeypatch.setattr(logs.StepLog, "save", save_then_signal)
    text = (
        "version: 1\nlite:\n  - {name: a, run: ['true']}\n"
        "  - {name: b, run: [sh, -c, 'echo > b.txt']}\n"
    )
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], document["reason"]) == ("fail", "interrupted")
    assert statuses(document) == ["pass", "not_run"]
    assert document["scope"]["coverage"] == "partial"
    assert not (repo / "b.txt").exists()
    assert stored(document["run_id"])["reason"] == "interrupted"


def test_a_signal_after_the_only_step_passed_still_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = logs.StepLog.save

    def save_then_signal(self: logs.StepLog, *args: Any) -> logs.LogFile:
        found = real(self, *args)
        _signal_self(1)
        return found

    monkeypatch.setattr(logs.StepLog, "save", save_then_signal)
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], document["reason"], statuses(document)) == (
        "fail",
        "interrupted",
        ["pass"],
    )


def test_the_second_signal_before_a_step_aborts_at_once() -> None:
    interrupts = run._Interrupts()
    interrupts._note(15)
    with pytest.raises(KeyboardInterrupt):
        interrupts._note(15)
    interrupts.abort_on_second = False
    interrupts._note(15)  # during steps the runner decides what a second signal does
    assert interrupts.count == 3


# --- hostile input ---


def test_huge_and_hostile_step_output_is_capped_and_the_run_still_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    script = "yes '\\033[31m\u00e9x' | head -c 200000; printf '\\377\\000end'"
    text = json.dumps({"version": 1, "lite": [{"run": ["sh", "-c", script]}]})
    repo = project(tmp_path, monkeypatch, text, log_max_bytes=2048)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    (step,) = document["steps"]
    assert (document["result"], step["truncated"]) == ("pass", True)
    data = Path(step["log"]).read_bytes()
    assert data.startswith(b"[verifyctl: earlier output dropped;") and b"\x1b" not in data
    assert len(data) < 2048 + 200


def test_a_run_of_unicode_paths_and_names_in_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE, files={"d\u00e9j\u00e0/f\u00fc": "x\n"})
    touch(repo, "\u65e5\u672c/\u8a9e.txt")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert (document["result"], document["changed_count"]) == ("pass", 1)


def test_argv_is_not_interpreted_by_a_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = json.dumps(
        {"version": 1, "lite": [{"run": ["echo", "$(touch pwned.txt);", "`x`", "*"]}]}
    )
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert Path(document["steps"][0]["log"]).read_text() == "$(touch pwned.txt); `x` *\n"
    assert not (repo / "pwned.txt").exists()


def test_a_repeated_run_gets_its_own_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, ONE)
    first, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    second, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert first["run_id"] != second["run_id"]
    assert len(record_dirs()) == 2


# --- review round 1: the result is final once the record is written ---


def test_a_signal_while_the_tree_is_checked_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)

    def check_then_signal(*_args: Any) -> bool:
        _signal_self(15)
        return False

    monkeypatch.setattr(run, "_changed_during_run", check_then_signal)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert (document["result"], document["reason"]) == ("fail", "interrupted")
    assert stored(document["run_id"])["reason"] == "interrupted"


def test_a_signal_after_the_record_is_written_does_not_change_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Stdout, --output, the record and the exit code agree: the record said pass."""
    from verifyctl import records

    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    real = records.write_output

    def signal_then_write(path: str, document: Any) -> None:
        _signal_self(15)
        real(path, document)

    monkeypatch.setattr(records, "write_output", signal_then_write)
    out = tmp_path / "result.json"
    document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(out), code=0)
    assert (document["result"], document["reason"]) == ("pass", None)
    assert json.loads(out.read_text()) == {k: v for k, v in document.items() if k != "_exit"}
    assert stored(document["run_id"])["result"] == "pass"


def test_a_signal_while_the_record_is_finished_does_not_change_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)

    def after_then_signal(*_args: Any) -> None:
        _signal_self(15)

    monkeypatch.setattr(run, "_after_record", after_then_signal)
    document, _ = verify(capsys, "run", "--tier", "lite", code=0)
    assert document["result"] == "pass" and stored(document["run_id"])["result"] == "pass"


def test_a_signal_after_the_result_is_delivered_keeps_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R7: stdout, --output and the record said pass, so the exit code says pass."""
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    real = cli.HANDLERS["run"]

    def release_then_signal(args: Any) -> cli.Result:
        result = real(args)
        release = result.release

        def late() -> None:
            release()  # the run's handlers are gone: the signal reaches the outer handler
            _signal_self(15)

        return dataclasses.replace(result, release=late)

    monkeypatch.setitem(cli.HANDLERS, "run", release_then_signal)
    document, _ = verify(capsys, "run", "--tier", "lite", code=0)
    assert (document["result"], document["reason"]) == ("pass", None)


def test_two_signals_after_the_run_exists_end_it_as_interrupted_not_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import changes

    repo = project(
        tmp_path, monkeypatch, "version: 1\nlite:\n  - run: [sh, -c, 'echo > ran.txt']\n"
    )
    touch(repo)
    real = changes.write_changed_files

    def write_then_signal_twice(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        _signal_self(15)
        _signal_self(15)

    monkeypatch.setattr(changes, "write_changed_files", write_then_signal_twice)
    document, _ = verify(capsys, "run", "--tier", "lite", code=12)
    assert document["error"]["code"] == "interrupted"
    assert not (repo / "ran.txt").exists()
    (directory,) = record_dirs()
    record = json.loads((directory / "record.json").read_text())
    assert (record["result"], record["reason"]) == ("fail", "interrupted")


def test_a_failed_progress_write_is_a_warning_and_every_step_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\nlite:\n"
        '  - {name: lock, run: [sh, -c, \'chmod 500 "$(dirname "$VERIFYCTL_CHANGED_FILES")"\']}\n'
        "  - {name: second, run: [sh, -c, 'echo > ran.txt; "
        'chmod 700 "$(dirname "$VERIFYCTL_CHANGED_FILES")"\']}\n'
    )
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, err = verify(capsys, "run", "--tier", "lite", code=None)
    assert (repo / "ran.txt").exists()
    assert statuses(document)[:2] == ["pass", "pass"]
    assert document["_exit"] == 0 and stored(document["run_id"])["result"] == "pass"
    assert "warning" in err


def test_a_final_record_write_that_fails_is_never_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (
        "version: 1\nlite:\n"
        '  - {name: lock, run: [sh, -c, \'chmod 500 "$(dirname "$VERIFYCTL_CHANGED_FILES")"\']}\n'
    )
    repo = project(tmp_path, monkeypatch, text)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", code=1)
    assert "error" in document
    (directory,) = record_dirs()
    os.chmod(directory, 0o700)
    assert json.loads((directory / "record.json").read_text())["result"] != "pass"


def test_an_output_in_a_missing_directory_is_a_usage_error_and_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(
        tmp_path, monkeypatch, "version: 1\nlite:\n  - run: [sh, -c, 'echo > ran.txt']\n"
    )
    touch(repo)
    for bad in (tmp_path / "missing" / "x.json", repo / "change.txt" / "x.json"):
        document, _ = verify(capsys, "run", "--tier", "lite", "--output", str(bad), code=2)
        assert document["error"]["code"] == "usage"
    assert not (repo / "ran.txt").exists() and not (state_root() / "runs").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_signal_while_deciding_what_is_declared_is_interrupted(
    dry_run: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from verifyctl import declaration

    project(tmp_path, monkeypatch, ONE, enabled=False)
    real = declaration.decide

    def decide_then_signal(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        _signal_self(15)
        return found

    monkeypatch.setattr(declaration, "decide", decide_then_signal)
    argv = ["run", "--tier", "lite"] + (["--dry-run"] if dry_run else [])
    document, _ = verify(capsys, *argv, code=12)
    assert document["error"]["code"] == "interrupted"


def test_a_signal_during_a_dry_run_selection_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import select

    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    real = select.select

    def select_then_signal(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        _signal_self(15)
        return found

    monkeypatch.setattr(select, "select", select_then_signal)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run", code=12)
    assert document["error"]["code"] == "interrupted"


def test_schema_version_is_the_first_key_of_every_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """interface.md, Versions: a caller can read the version before anything else."""
    repo = project(tmp_path, monkeypatch, ONE)
    touch(repo)
    first = lambda document: next(iter(document))  # noqa: E731
    result, _ = verify(capsys, "run", "--tier", "lite")
    assert first(result) == first(stored(result["run_id"])) == "schema_version"
    dry, _ = verify(capsys, "run", "--tier", "lite", "--dry-run")
    assert first(dry) == "schema_version"
    failure, _ = verify(capsys, "run", "--tier", "nope", code=2)
    assert first(failure) == "schema_version" and set(failure) == {
        "schema_version",
        "error",
        "_exit",
    }
    for argv, code in (
        (["validate"], 0),
        (["show-declaration"], 0),
        (["last", "--tier", "full"], 10),
        (["prune", "--dry-run"], 0),
        (["schema", "--list"], 0),
    ):
        capsys.readouterr()
        assert cli.main(["--json", *argv]) == code
        assert first(json.loads(capsys.readouterr().out)) == "schema_version", argv
