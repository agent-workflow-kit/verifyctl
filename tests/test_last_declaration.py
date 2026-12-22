"""interface.md, Declaration digest and last: a pass recorded under another declaration is never
reported in a tree. Real repositories, real runs, real configuration."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git
from tests.record_util import add_run
from tests.run_util import ID, configure, project, record_dirs, state_root, stored, verify
from verifyctl import cli, records

FILE = ".verifyctl.yaml"
BASE = "version: 1\nfull:\n  - {name: check, run: ['true']}\n"
PACKAGED = """\
version: 1
packages:
  a:
    paths: [a]
    full: [{run: ['true'], dir: a}]
"""
FILES = {"a/x.txt": "x\n"}
OLD = {"source": "committed", "differs_from_base": False}


def last(
    capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0
) -> tuple[dict[str, Any], str]:
    capsys.readouterr()
    exit_code = cli.main(["--json", "last", "--tier", "full", *argv])
    captured = capsys.readouterr()
    assert exit_code == code, captured.err
    document = json.loads(captured.out)
    schema_util.assert_valid("cli/error" if "error" in document else "cli/last", document)
    return document, captured.err


def passed(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    document, _ = verify(capsys, "run", "--tier", "full", "--scope", "all")
    assert document["result"] == "pass"
    return document


def rewrite(repo: Path, text: str) -> None:
    (repo / FILE).write_text(text, encoding="utf-8")
    commit_all(repo, "declaration")


def not_found(capsys: pytest.CaptureFixture[str], why: str | None = None) -> None:
    document, err = last(capsys, code=10)
    assert document["error"]["code"] == "not_found"
    if why is not None:
        assert why in document["error"]["message"]


# --- the digest of a run ---


def test_a_run_records_one_digest_for_the_whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    document = passed(capsys)
    digest = document["declaration"]["digest"]
    assert digest.startswith("sha256:") and len(digest) == 7 + 64
    assert stored(document["run_id"])["declaration"]["digest"] == digest
    again = passed(capsys)
    assert again["declaration"]["digest"] == digest


def test_nothing_declared_has_a_null_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    document, _ = verify(capsys, "run", "--tier", "full", code=10)
    assert document["declaration"] == {
        "source": "none",
        "differs_from_base": None,
        "digest": None,
        "read_from": None,
        "wrapped": False,
    }


def test_a_dry_run_shows_the_digest_a_run_would_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    dry, _ = verify(capsys, "run", "--tier", "full", "--scope", "all", "--dry-run")
    assert dry["declaration"]["digest"] == passed(capsys)["declaration"]["digest"]


# --- last in a tree ---


def test_a_pass_under_the_declaration_in_force_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    recorded = passed(capsys)
    document, _ = last(capsys)
    assert document["run_id"] == recorded["run_id"]
    assert document["declaration"]["digest"] == recorded["declaration"]["digest"]
    assert document["declaration_checked"] is True


def test_a_changed_committed_declaration_invalidates_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    passed(capsys)
    (repo / FILE).write_text(BASE.replace("'true'", "'false'"), encoding="utf-8")
    not_found(capsys)  # uncommitted edit
    commit_all(repo, "break the check")
    not_found(capsys)
    # Back to what was verified: the old pass counts again, it is the same declaration.
    rewrite(repo, BASE)
    document, _ = last(capsys)
    assert document["declaration_checked"] is True


def test_a_removed_or_disabled_committed_declaration_has_no_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    passed(capsys)
    configure({ID: {"enabled": False}})
    not_found(capsys, "not_enabled")
    configure({ID: {"enabled": True}})
    last(capsys)
    git(repo, "rm", "-q", FILE)
    commit_all(repo, "remove it")
    not_found(capsys, "no_declaration")


def test_the_reproduction_of_the_issue_user_config_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    ok = {"version": 1, "full": [{"run": ["true"]}]}
    configure({ID: {"declaration": ok}})
    recorded = passed(capsys)
    assert recorded["declaration"]["source"] == "user_config"
    assert last(capsys)[0]["run_id"] == recorded["run_id"]
    configure({ID: {"declaration": {"version": 1, "full": [{"run": ["sh", "-c", "exit 1"]}]}}})
    not_found(capsys)
    configure({ID: {"declaration": ok}})
    assert last(capsys)[0]["run_id"] == recorded["run_id"]
    configure({ID: {"enabled": True}})  # declaration removed, nothing committed
    not_found(capsys, "no_declaration")


def test_a_user_config_declaration_and_the_same_committed_one_are_not_alike(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    passed(capsys)
    same = {"version": 1, "full": [{"name": "check", "run": ["true"]}]}
    configure({ID: {"enabled": True, "declaration": same}})  # now the user config wins
    not_found(capsys)


def test_packages_added_or_removed_invalidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGED, files=FILES)
    passed(capsys)
    both = PACKAGED + "  b:\n    paths: [b]\n    full: [{run: ['true']}]\n"
    (repo / "b").mkdir()
    (repo / "b" / "y.txt").write_text("y\n")
    rewrite(repo, both)
    not_found(capsys)
    passed(capsys)
    last(capsys)
    rewrite(repo, PACKAGED)  # b removed again: the first declaration's pass counts again
    last(capsys)
    rewrite(repo, PACKAGED.replace("paths: [a]", "paths: [a, c]"))
    not_found(capsys)
    rewrite(repo, PACKAGED + "    depends_on: []\n")  # same meaning, same digest
    last(capsys)


def test_a_timeout_changes_the_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE.replace("{name", "{timeout: 5m, name"))
    passed(capsys)
    rewrite(repo, BASE.replace("{name", "{timeout: 6m, name"))
    not_found(capsys)
    rewrite(repo, BASE.replace("{name", "{timeout: 300s, name"))  # the same five minutes
    last(capsys)


def test_the_default_timeout_in_force_is_part_of_the_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    passed(capsys)
    configure({ID: {"enabled": True, "step_timeout": {"full": "7m"}}})
    not_found(capsys)


@pytest.mark.parametrize(
    "text",
    [
        # comments, spacing, key order, flow against block style, an explicit default
        "# note\nversion: 1\n\nfull:\n\n  - run:   ['true']\n    name: check   # why\n",
        'full:\n  - dir: .\n    run: ["true"]\n    name: check\nversion: 1\n',
        "version: 1\nfull: [{name: check, run: ['true']}]\n",
    ],
)
def test_comments_spacing_and_key_order_do_not_invalidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    recorded = passed(capsys)
    rewrite(repo, text)
    assert last(capsys)[0]["run_id"] == recorded["run_id"]


def test_package_order_does_not_invalidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    two = (
        "version: 1\npackages:\n"
        "  a: {paths: [a], full: [{run: ['true'], dir: a}]}\n"
        "  b: {paths: [b], full: [{run: ['true'], dir: b}]}\n"
    )
    repo = project(tmp_path, monkeypatch, two, files={"a/x": "1", "b/y": "1"})
    recorded = passed(capsys)
    swapped = (
        "version: 1\npackages:\n"
        "  b: {paths: [b], full: [{run: ['true'], dir: b}]}\n"
        "  a: {paths: [a], full: [{run: ['true'], dir: a}]}\n"
    )
    rewrite(repo, swapped)
    assert last(capsys)[0]["run_id"] == recorded["run_id"]


def test_step_order_and_arguments_invalidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    two = "version: 1\nfull:\n  - {name: one, run: [echo, a]}\n  - {name: two, run: [echo, b]}\n"
    repo = project(tmp_path, monkeypatch, two)
    passed(capsys)
    rewrite(
        repo,
        "version: 1\nfull:\n  - {name: two, run: [echo, b]}\n  - {name: one, run: [echo, a]}\n",
    )
    not_found(capsys)
    rewrite(repo, two.replace("echo, b", "echo, c"))
    not_found(capsys)


def test_an_invalid_declaration_is_an_error_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    passed(capsys)
    rewrite(repo, "version: 1\nfull: nonsense\n")
    document, _ = last(capsys, code=2)
    assert document["error"]["code"] == "invalid_declaration"


def test_any_branch_still_compares_the_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    passed(capsys)
    rewrite(repo, BASE.replace("'true'", "'false'"))
    document, _ = last(capsys, "--any-branch", code=10)
    assert document["error"]["code"] == "not_found"


# --- old and hostile records ---


def test_a_record_without_a_digest_never_counts_in_a_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    add_run(
        state_root(), timedelta(hours=0), repo=ID, commit=head, tier="full", declaration=OLD
    )  # as v0.12 wrote it
    not_found(capsys)
    document, _ = last(capsys, "--repo", ID)
    assert document["declaration"]["digest"] is None
    assert document["declaration_checked"] is False


def test_a_newer_record_without_a_digest_does_not_shadow_an_older_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    recorded = passed(capsys)
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    add_run(
        state_root(), timedelta(hours=-1), repo=ID, commit=head, tier="full", declaration=OLD
    )  # newer than the matching pass
    assert last(capsys)[0]["run_id"] == recorded["run_id"]


@pytest.mark.parametrize(
    "forged", [7, True, ["sha256:" + "0" * 64], {"a": 1}, "sha256:xyz", "", "0" * 64]
)
def test_a_forged_digest_of_the_wrong_type_is_a_damaged_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], forged: Any
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    path = add_run(state_root(), timedelta(hours=0), repo=ID, commit=head, tier="full")
    document = json.loads((path / "record.json").read_text())
    document["declaration"]["digest"] = forged
    (path / "record.json").write_text(json.dumps(document))
    assert path.exists()
    not_found(capsys)
    last(capsys, "--repo", ID, code=10)


def test_with_repo_the_not_checked_warning_is_on_stderr_and_stdout_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    recorded = passed(capsys)
    warning = (
        "declaration not checked: --repo without a tree;"
        " this is not a pass of the declaration in force"
    )
    document, err = last(capsys, "--repo", ID)
    assert document["run_id"] == recorded["run_id"]
    assert warning in err
    assert cli.main(["last", "--tier", "full", "--repo", ID]) == 0
    captured = capsys.readouterr()
    assert captured.out.split() == [
        recorded["commit"],
        "full",
        recorded["finished"],
        recorded["run_id"],
    ]
    assert warning in captured.err
    _, tree_err = last(capsys)
    assert warning not in tree_err


def test_with_repo_the_digest_is_reported_and_not_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    recorded = passed(capsys)
    rewrite(repo, BASE.replace("'true'", "'false'"))
    document, _ = last(capsys, "--repo", ID)
    assert document["run_id"] == recorded["run_id"]
    assert document["declaration"]["digest"] == recorded["declaration"]["digest"]
    assert document["declaration_checked"] is False
    assert document["any_branch"] is True


# --- prune keeps what last would report ---


def test_prune_keeps_the_newest_pass_of_each_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, BASE)
    first = passed(capsys)
    second = passed(capsys)  # same declaration: the older of the two may go
    rewrite(repo, BASE.replace("check", "other"))
    other = passed(capsys)
    assert first["declaration"]["digest"] != other["declaration"]["digest"]
    result = records.prune(str(state_root()), 0.0, datetime.now(UTC) + timedelta(days=400))
    gone = [run_id for run_id, _ in result.removed]
    assert len(gone) == 1 and gone[0] in (first["run_id"], second["run_id"])
    survivor = ({first["run_id"], second["run_id"]} - set(gone)).pop()
    assert {p.name for p in record_dirs()} == {survivor, other["run_id"]}
    assert last(capsys)[0]["run_id"] == other["run_id"]
    rewrite(repo, BASE)  # the pass under the first declaration is still found
    assert last(capsys)[0]["run_id"] == survivor


# --- what the digest covers ---


def digest_of(capsys: pytest.CaptureFixture[str]) -> str:
    document, _ = verify(capsys, "run", "--tier", "full", "--scope", "all", "--dry-run")
    return str(document["declaration"]["digest"])


def test_drop_env_is_part_of_the_digest_and_last_agrees_with_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, BASE)
    plain = digest_of(capsys)
    configure({ID: {"enabled": True}}, drop_env=["SECRET_A"])
    dropped = digest_of(capsys)
    assert dropped != plain
    configure({ID: {"enabled": True}}, drop_env=["SECRET_B", "SECRET_A"])
    assert digest_of(capsys) != dropped
    configure({ID: {"enabled": True}}, drop_env=["SECRET_A", "SECRET_B"])
    first = passed(capsys)["declaration"]["digest"]
    configure({ID: {"enabled": True}}, drop_env=["SECRET_B", "SECRET_A"])  # order only
    assert last(capsys)[0]["declaration"]["digest"] == first
    configure({ID: {"enabled": True}}, drop_env=["SECRET_A"])
    not_found(capsys)


@pytest.mark.parametrize(
    "old, new",
    [
        ("dir: a}", "dir: a/b}"),
        ("paths: [a]", "paths: [a, x]"),
        ("run: ['true']", "run: ['false']"),
        ("  a:\n", "  c:\n"),
        ("{run: ", "{name: n, run: "),
    ],
)
def test_mutations_of_a_package_level_step_change_the_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    old: str,
    new: str,
) -> None:
    repo = project(tmp_path, monkeypatch, PACKAGED, files={"a/x.txt": "x\n", "a/b/y": "y\n"})
    before = digest_of(capsys)
    assert old in PACKAGED
    rewrite(repo, PACKAGED.replace(old, new))
    assert digest_of(capsys) != before


def test_depends_on_changes_the_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    two = (
        "version: 1\npackages:\n"
        "  a: {paths: [a], full: [{run: ['true'], dir: a}]}\n"
        "  b: {paths: [b], full: [{run: ['true'], dir: b}]}\n"
    )
    repo = project(tmp_path, monkeypatch, two, files={"a/x": "1", "b/y": "1"})
    before = digest_of(capsys)
    rewrite(repo, two.replace("a: {paths: [a],", "a: {paths: [a], depends_on: [b],"))
    assert digest_of(capsys) != before


@pytest.mark.parametrize(
    "old, new",
    [
        ("dir: .", "dir: sub"),
        ("name: check", "name: other"),
    ],
)
def test_dir_and_step_name_change_the_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    old: str,
    new: str,
) -> None:
    text = "version: 1\nfull:\n  - {name: check, run: ['true'], dir: .}\n"
    repo = project(tmp_path, monkeypatch, text, files={"sub/x": "1"})
    before = digest_of(capsys)
    rewrite(repo, text.replace(old, new))
    assert digest_of(capsys) != before


GOLDEN = "sha256:b909169ac603c0b964c6408990b1d8aeb46228ee8756772d29b86d1fe95bfcb1"


def test_the_digest_of_a_fixed_declaration_is_pinned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The canonical form cannot change without a ``_DIGEST_VERSION`` bump (and a release note:
    a bump invalidates every earlier pass). ``timeout_s`` is hashed as a float: ``300.0``."""
    text = (
        "version: 1\nfull:\n  - {name: check, run: [echo, hi], dir: ., timeout: 5m}\n"
        "packages:\n  a:\n    paths: [a]\n    depends_on: []\n"
        "    full: [{name: pkg, run: ['true'], dir: a}]\n"
    )
    project(tmp_path, monkeypatch, text, files={"a/x.txt": "x\n"})
    configure({ID: {"enabled": True}}, drop_env=["B", "A"])
    assert digest_of(capsys) == GOLDEN
