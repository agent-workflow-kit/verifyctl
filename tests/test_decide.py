"""``verifyctl decide``: the mapping table and the command, with real repositories and steps."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.run_util import ID, configure, project, state_root, touch
from verifyctl import cli, counter, decide, lock, run
from verifyctl.counter import Verdict
from verifyctl.decide import Count, Facts
from verifyctl.errors import ExitCode

FAIL = "version: 1\nlite:\n  - {name: t, run: [sh, -c, 'echo boom; test -f ok.txt']}\n"
TWO = (
    "version: 1\nlite:\n  - {name: t, run: [sh, -c, 'test -f ok.txt']}\nfull:\n  - run: ['true']\n"
)
PARTIAL = (
    "version: 1\npackages:\n  a: {paths: [a]}\n  b: {paths: [b]}\n"
    "lite:\n  - {name: root, run: ['true']}\n"
    "full:\n  - run: ['true']\n"
)

CODES = (
    "pass step_failed interrupted deadline no_declaration not_enabled no_steps no_changes "
    "tier_missing busy stale_step untrusted_tree usage invalid_config invalid_declaration "
    "bad_base not_a_work_tree git_unavailable internal counter_unavailable"
).split()


def decide_cmd(
    capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0
) -> tuple[dict[str, Any], str]:
    """``verifyctl decide <argv>``: exit code, one JSON document on stdout, checked against its
    schema; with another exit code the document is the error envelope."""
    capsys.readouterr()
    exit_code = cli.main(["decide", *argv])
    captured = capsys.readouterr()
    assert exit_code == code, captured.err
    assert captured.out.endswith("\n") and captured.out.count("\n") == 1
    document = json.loads(captured.out)
    if code == 0:
        schema_util.assert_valid("cli/decide", document)
        assert document["reason"].isascii() and len(document["reason"].encode()) <= 240
    else:
        schema_util.assert_valid("cli/error", document)
    return document, captured.err


def counter_files() -> list[Path]:
    directory = state_root() / "counters"
    return sorted(directory.iterdir()) if directory.is_dir() else []


# --- the table ---

# (result, reason, started, partial) -> (code, decision, verified, counted candidate)
TABLE: list[tuple[str | None, str | None, bool, str, str, str, bool, bool]] = [
    ("pass", None, True, "block", "pass", "allow", True, False),
    ("fail", "step_failed", True, "block", "step_failed", "block", False, True),
    ("fail", "interrupted", True, "block", "interrupted", "block", False, True),
    ("fail", "deadline", True, "block", "deadline", "block", False, True),
    ("fail", "interrupted", False, "block", "interrupted", "allow", False, False),
    ("fail", "deadline", False, "block", "deadline", "allow", False, False),
    ("fail", "something_new", True, "block", "something_new", "block", False, True),
    ("fail", "something_new", False, "block", "something_new", "allow", False, False),
    ("not_declared", "no_declaration", False, "block", "no_declaration", "allow", False, False),
    ("not_declared", "not_enabled", False, "block", "not_enabled", "allow", False, False),
    ("not_declared", "no_steps", False, "block", "no_steps", "allow", False, False),
    ("not_declared", "no_changes", False, "block", "no_changes", "allow", False, False),
    ("not_declared", "tier_missing", True, "block", "tier_missing", "block", False, True),
    ("not_declared", "tier_missing", True, "allow", "tier_missing", "allow", False, False),
    ("not_declared", "tier_missing", False, "block", "tier_missing", "allow", False, False),
    (None, "busy", False, "block", "busy", "allow", False, False),
    (None, "stale_step", False, "block", "stale_step", "allow", False, False),
    (None, "untrusted_tree", False, "block", "untrusted_tree", "allow", False, False),
    (None, "invalid_config", False, "block", "invalid_config", "allow", False, False),
    (None, "invalid_declaration", False, "block", "invalid_declaration", "allow", False, False),
    (None, "bad_base", False, "block", "bad_base", "allow", False, False),
    (None, "not_a_work_tree", False, "block", "not_a_work_tree", "allow", False, False),
    (None, "usage", False, "block", "usage", "allow", False, False),
    (None, "git_unavailable", False, "block", "git_unavailable", "allow", False, False),
    (None, "internal", False, "block", "internal", "allow", False, False),
    (None, "interrupted", False, "block", "interrupted", "allow", False, False),
    (None, "an unknown error", False, "block", "internal", "allow", False, False),
]


@pytest.mark.parametrize("row", TABLE, ids=lambda r: f"{r[0]}-{r[1]}-{r[2]}-{r[3]}")
def test_the_mapping_table(row: tuple[Any, ...]) -> None:
    result, reason, started, partial, code, decision, verified, candidate = row
    facts = Facts(result, reason, started)
    assert decide.counts(decide.row_of(facts), facts, partial) is candidate
    verdict = Verdict(1, False) if candidate else None
    made = decide.decision_for(facts, 3, partial, verdict, wrote=True)
    assert (made.code, made.decision, made.verified) == (code, decision, verified)
    assert made.counted is candidate
    assert made.attempt == (1 if candidate else None)
    assert made.reason.isascii() and len(made.reason.encode()) <= 240


def test_a_pass_is_allowed_even_when_a_verdict_is_at_hand() -> None:
    made = decide.decision_for(Facts("pass", None, True), 3, "block", None, wrote=False)
    assert (made.decision, made.verified, made.attempt, made.counted) == (
        "allow",
        True,
        None,
        False,
    )


def test_an_exhausted_run_is_an_allow_that_is_not_verified_and_says_to_report() -> None:
    facts = Facts("fail", "step_failed", True)
    made = decide.decision_for(facts, 3, "block", Verdict(4, True, "count"), wrote=True)
    assert (made.decision, made.verified, made.exhausted, made.counted) == (
        "allow",
        False,
        True,
        False,
    )
    assert made.attempt == 4 and "report this to a human" in made.reason


def test_the_exhausted_reason_names_the_limit_that_was_hit() -> None:
    facts = Facts("fail", "step_failed", True)
    by_count = decide.decision_for(facts, 3, "block", Verdict(4, True, "count"), wrote=True)
    assert "attempt 4 is past the limit of 3" in by_count.reason
    assert "in all" not in by_count.reason
    by_total = decide.decision_for(facts, 3, "block", Verdict(1, True, "total"), wrote=True)
    assert "failed 9 times in all, past the limit of 3 x 3" in by_total.reason
    assert "attempt 1 is past" not in by_total.reason
    for made in (by_count, by_total):
        assert "report this to a human" in made.reason and made.exhausted
        assert made.reason.isascii() and len(made.reason.encode()) <= 240


def test_a_no_count_block_is_not_counted() -> None:
    facts = Facts("fail", "step_failed", True)
    made = decide.decision_for(facts, 3, "block", Verdict(2, False), wrote=False)
    assert (made.decision, made.attempt, made.counted) == ("block", 2, False)


def test_every_row_of_the_table_is_data_and_every_row_has_fixed_ascii_text() -> None:
    for row in [*decide.ROWS.values(), *decide.ERRORS.values(), decide.OTHER_FAIL]:
        assert row.phrase.isascii() and len(row.phrase) < 120
        assert isinstance(row.counting, Count)
    assert decide.COUNTER_PHRASE.isascii()


def test_every_code_of_the_interface_is_produced_by_a_row() -> None:
    produced = {r.code for r in [*decide.ROWS.values(), *decide.ERRORS.values()]}
    produced |= {"deadline", "counter_unavailable"}  # the run's own reason; this command's own
    assert set(CODES) <= produced


def test_the_interface_lists_every_code_and_row(capsys: pytest.CaptureFixture[str]) -> None:
    text = (Path(__file__).resolve().parent.parent / "docs" / "interface.md").read_text("utf-8")
    section = text.split("### decide", 1)[1].split("### show-run", 1)[0]
    for code in CODES:
        assert f"`{code}`" in section, code
    for row in decide.ROWS.values():
        assert row.code is not None and f"`{row.code}`" in section
    for exit_code in (10, 12, 20, 22, 23):
        assert f"({exit_code})" in section


# --- the command ---


def failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **config: Any) -> Path:
    repo = project(tmp_path, monkeypatch, FAIL, **config)
    touch(repo)
    return repo


def test_three_failures_block_the_fourth_allows_exhausted_and_a_pass_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    seen = [decide_cmd(capsys, "--tier", "lite")[0] for _ in range(4)]
    assert [(d["decision"], d["attempt"], d["exhausted"], d["counted"]) for d in seen] == [
        ("block", 1, False, True),
        ("block", 2, False, True),
        ("block", 3, False, True),
        ("allow", 4, True, False),
    ]
    first = seen[0]
    assert (first["verified"], first["code"], first["result"], first["cap"]) == (
        False,
        "step_failed",
        "fail",
        3,
    )
    assert first["run_id"] and first["commit"] and first["declaration_digest"]
    assert first["coverage"] == "all" and first["dirty"] is True
    assert first["tier"] == "lite" and first["changed_during_run"] is False
    assert "boom" in first["summary"]["steps"][0]["tail"]
    assert "boom" not in first["reason"]
    assert seen[3]["verified"] is False and seen[3]["summary"] is not None
    assert seen[3]["declaration_digest"] == first["declaration_digest"]
    (found,) = counter_files()
    assert json.loads(found.read_text())["count"] == 3
    (repo / "ok.txt").write_text("fixed\n")
    passed = decide_cmd(capsys, "--tier", "lite")[0]
    assert (passed["decision"], passed["verified"], passed["code"], passed["attempt"]) == (
        "allow",
        True,
        "pass",
        None,
    )
    assert passed["summary"] is None and passed["result"] == "pass"
    assert counter_files() == []
    (repo / "ok.txt").unlink()
    assert decide_cmd(capsys, "--tier", "lite")[0]["attempt"] == 1


def test_an_exit_zero_with_one_document_for_a_failure_and_no_error_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert "error" not in document


def test_the_cap_is_the_flag_then_the_config_then_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch, max_attempts=2)
    assert decide_cmd(capsys, "--tier", "lite")[0]["cap"] == 2
    assert decide_cmd(capsys, "--tier", "lite")[0]["attempt"] == 2
    third = decide_cmd(capsys, "--tier", "lite")[0]
    assert (third["decision"], third["exhausted"]) == ("allow", True)
    flagged = decide_cmd(capsys, "--tier", "lite", "--max-attempts", "5", "--reset")[0]
    assert (flagged["cap"], flagged["attempt"]) == (5, 1)


@pytest.mark.parametrize("value", ["0", "21", "-1", "abc", "", "1.5", "٣", "999999999999"])
def test_a_bad_max_attempts_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    failing(tmp_path, monkeypatch)
    decide_cmd(capsys, "--tier", "lite", "--max-attempts", value, code=2)
    assert counter_files() == []


def test_a_bad_command_line_is_exit_2_with_the_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    for argv in (
        [],
        ["--tier", "middle"],
        ["--tier", "lite", "--reset", "--no-count"],
        ["--tier", "lite", "--dry-run"],
        ["--tier", "lite", "--partial", "maybe"],
        ["--tier", "lite", "--summary", "5"],
        ["--tier", "lite", "--scope", "all", "--scope", "x"],
        ["--tier", "lite", "--wait", "soon"],
    ):
        document, _ = decide_cmd(capsys, *argv, code=2)
        assert document["error"]["code"] == "usage"
    assert not (state_root() / "runs").exists()


def test_the_summary_default_and_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(
        tmp_path,
        monkeypatch,
        "version: 1\nlite:\n  - {name: t, run: [sh, -c, 'seq 1 3000; exit 1']}\n",
    )
    touch(repo)
    default = decide_cmd(capsys, "--tier", "lite", "--no-count")[0]
    assert 1000 < default["summary"]["bytes"] <= 1500
    small = decide_cmd(capsys, "--tier", "lite", "--no-count", "--summary", "64")[0]
    assert small["summary"]["bytes"] <= 64


def test_no_count_reads_the_counter_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    first = decide_cmd(capsys, "--tier", "lite", "--no-count")[0]
    assert (first["decision"], first["attempt"], first["counted"]) == ("block", 1, False)
    assert not (state_root() / "counters").exists()
    decide_cmd(capsys, "--tier", "lite")
    decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    before = found.read_bytes(), found.stat().st_mtime_ns
    peek = decide_cmd(capsys, "--tier", "lite", "--no-count")[0]
    assert (peek["attempt"], peek["counted"], peek["decision"]) == (3, False, "block")
    decide_cmd(capsys, "--tier", "lite")
    exhausted = decide_cmd(capsys, "--tier", "lite", "--no-count")[0]
    assert (exhausted["decision"], exhausted["exhausted"]) == ("allow", True)
    (repo / "ok.txt").write_text("x")
    assert decide_cmd(capsys, "--tier", "lite", "--no-count")[0]["verified"] is True
    assert counter_files() == [found]  # a pass under --no-count deletes nothing
    assert before[0] != b""


def test_reset_clears_the_counter_before_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    for _ in range(3):
        decide_cmd(capsys, "--tier", "lite")
    assert decide_cmd(capsys, "--tier", "lite")[0]["exhausted"] is True
    again = decide_cmd(capsys, "--tier", "lite", "--reset")[0]
    assert (again["decision"], again["attempt"], again["counted"]) == ("block", 1, True)


def test_reset_clears_even_when_the_outcome_is_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    decide_cmd(capsys, "--tier", "lite")
    assert len(counter_files()) == 1
    os.remove(repo / "change.txt")
    nothing = decide_cmd(capsys, "--tier", "lite", "--reset")[0]
    assert nothing["code"] == "no_changes"
    assert counter_files() == []


def test_a_failed_reset_makes_the_counter_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    found.unlink()
    found.mkdir()  # cannot be deleted as a file
    document, err = decide_cmd(capsys, "--tier", "lite", "--reset")
    assert (document["decision"], document["code"]) == ("allow", "counter_unavailable")
    assert document["verified"] is False and document["result"] == "fail"
    assert document["run_id"] and document["summary"] is not None
    assert "--reset" in err


@pytest.mark.parametrize(
    "damage",
    ["garbage", "outofrange", "symlink", "hardlink", "directory"],
)
def test_an_unusable_counter_file_allows_with_counter_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    failing(tmp_path, monkeypatch)
    decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    if damage == "garbage":
        found.write_text("not json")
    elif damage == "outofrange":
        document = json.loads(found.read_text())
        document["count"] = -4
        found.write_text(json.dumps(document))
    elif damage == "symlink":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_bytes(found.read_bytes())
        found.unlink()
        found.symlink_to(elsewhere)
    elif damage == "hardlink":
        os.link(found, tmp_path / "second-name")
    else:
        found.unlink()
        found.mkdir()
    document, err = decide_cmd(capsys, "--tier", "lite")
    assert (document["decision"], document["code"], document["verified"]) == (
        "allow",
        "counter_unavailable",
        False,
    )
    assert (document["result"], document["counted"], document["attempt"]) == ("fail", False, None)
    assert document["run_id"] and document["summary"] is not None
    assert "retry counter" in err


def test_a_pass_stays_verified_when_the_counter_cannot_be_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    found.unlink()
    found.mkdir()
    (repo / "ok.txt").write_text("x")
    document, err = decide_cmd(capsys, "--tier", "lite")
    assert (document["decision"], document["verified"], document["code"]) == (
        "allow",
        True,
        "pass",
    )
    assert "retry counter" in err


def test_the_counter_is_per_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(
        tmp_path,
        monkeypatch,
        "version: 1\nlite: [{name: t, run: [sh, -c, exit 1]}]\n"
        "full: [{name: u, run: [sh, -c, exit 1]}]\n",
    )
    touch(repo)
    for _ in range(3):
        decide_cmd(capsys, "--tier", "lite")
    assert decide_cmd(capsys, "--tier", "lite")[0]["exhausted"] is True
    assert decide_cmd(capsys, "--tier", "full")[0]["attempt"] == 1
    assert len(counter_files()) == 2


def test_a_changed_declaration_restarts_count_but_the_ceiling_stops_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, "version: 1\nlite:\n  - {name: t0, run: [false]}\n")
    touch(repo)
    seen = []
    for index in range(10):
        # The worker edits the declaration (here a user-config one) every attempt.
        configure(
            {
                ID: {
                    "declaration": {
                        "version": 1,
                        "lite": [{"name": f"t{index}", "run": ["false"]}],
                    }
                }
            }
        )
        seen.append(decide_cmd(capsys, "--tier", "lite")[0])
    assert [d["decision"] for d in seen] == ["block"] * 9 + ["allow"]
    assert [d["attempt"] for d in seen[:9]] == [1] * 9
    assert seen[9]["exhausted"] is True


@pytest.mark.parametrize(
    "declaration, change, argv, code, decision",
    [
        ("version: 1\nlite:\n  - {run: ['true']}\n", True, [], "not_enabled", "allow"),
        ("version: 1\nlite: []\nfull: [{run: ['true']}]\n", True, [], "no_steps", "allow"),
        ("version: 1\nlite:\n  - {run: ['true']}\n", False, [], "no_changes", "allow"),
        ("version: 1\nlite:\n  - {run: ['true']}\n", True, ["--base", "nope"], "bad_base", "allow"),
        ("version: 1\nlite: [{run: 3}]\n", True, [], "invalid_declaration", "allow"),
        (
            "version: 1\nlite:\n  - {run: ['true']}\n",
            True,
            ["--scope", "nopackage"],
            "usage",
            "allow",
        ),
    ],
)
def test_outcomes_that_run_would_exit_nonzero_for_are_allow_not_verified_not_counted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    declaration: str | None,
    change: bool,
    argv: list[str],
    code: str,
    decision: str,
) -> None:
    repo = project(tmp_path, monkeypatch, declaration, enabled=code != "not_enabled")
    if change:
        touch(repo)
    document, _ = decide_cmd(capsys, "--tier", "lite", *argv)
    assert (document["code"], document["decision"], document["verified"]) == (
        code,
        decision,
        False,
    )
    assert (document["counted"], document["attempt"], document["exhausted"]) == (False, None, False)
    assert document["tier"] == "lite" and document["cap"] == 3
    assert counter_files() == []
    assert "nope" not in document["reason"] and "nopackage" not in document["reason"]


def test_no_changes_says_the_call_lacked_a_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, "version: 1\nlite:\n  - {run: ['true']}\n")
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert document["result"] == "not_declared"
    assert "--base" in document["reason"] and "--scope all" in document["reason"]


def test_no_declaration_without_a_repo_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, None)
    touch(repo)
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert (document["code"], document["decision"], document["verified"]) == (
        "no_declaration",
        "allow",
        False,
    )


def test_not_a_work_tree_is_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert (document["code"], document["decision"], document["verified"]) == (
        "not_a_work_tree",
        "allow",
        False,
    )
    assert document["run_id"] is None and document["commit"] is None
    assert not (state_root() / "counters").exists()


def test_an_invalid_config_is_allow_and_the_cap_is_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.write_text("max_attempts: 99\n", encoding="utf-8")
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert (document["code"], document["decision"], document["cap"]) == (
        "invalid_config",
        "allow",
        3,
    )


def test_tier_missing_blocks_by_default_and_allows_with_partial_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(
        tmp_path,
        monkeypatch,
        PARTIAL,
        files={"a/x": "1", "b/x": "1"},
    )
    touch(repo)
    blocked = decide_cmd(capsys, "--tier", "lite", "--no-count")[0]
    assert (blocked["code"], blocked["decision"], blocked["attempt"]) == (
        "tier_missing",
        "block",
        1,
    )
    assert blocked["verified"] is False and blocked["coverage"] == "partial"
    allowed = decide_cmd(capsys, "--tier", "lite", "--partial", "allow")[0]
    assert (allowed["code"], allowed["decision"], allowed["verified"]) == (
        "tier_missing",
        "allow",
        False,
    )
    assert (allowed["counted"], allowed["attempt"]) == (False, None)
    assert counter_files() == []


def test_busy_after_the_wait_is_allow_with_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    with lock.acquire(str(state_root()), str(repo), 0, lambda: False):
        document, err = decide_cmd(capsys, "--tier", "lite", "--wait", "0")
    assert (document["code"], document["decision"], document["verified"]) == (
        "busy",
        "allow",
        False,
    )
    assert document["result"] is None and document["counted"] is False
    assert counter_files() == []
    assert "busy" in err or "lock" in err


def test_an_interrupt_before_the_run_is_allow_and_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)

    def interrupted(_: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(run, "execute", interrupted)
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert (document["code"], document["decision"], document["verified"]) == (
        "interrupted",
        "allow",
        False,
    )
    assert counter_files() == []


def test_an_unexpected_error_of_the_run_is_an_internal_allow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)

    def broken(_: Any) -> Any:
        raise RuntimeError("secret text of the failure")

    monkeypatch.setattr(run, "execute", broken)
    document, err = decide_cmd(capsys, "--tier", "lite")
    assert (document["code"], document["decision"]) == ("internal", "allow")
    assert "secret text" not in json.dumps(document)
    assert "unexpected RuntimeError" in err
    assert "secret text" not in err and "Traceback" not in err


def test_an_unexpected_error_of_the_run_shows_its_frames_with_verbose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)

    def broken(_: Any) -> Any:
        raise RuntimeError("secret" + "-text")

    monkeypatch.setattr(run, "execute", broken)
    document, err = decide_cmd(capsys, "--verbose", "--tier", "lite")
    assert document["code"] == "internal"
    assert "unexpected RuntimeError" in err and "Traceback" in err and "broken" in err
    assert "secret-text" not in err


def test_a_failure_of_the_counter_still_releases_the_tree_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)

    def broken(self: Any, digest: str, cap: int, *a: Any, **k: Any) -> Any:
        raise RuntimeError("counting failed")

    monkeypatch.setattr(counter.Counters, "count", broken)
    capsys.readouterr()
    exit_code = cli.main(["decide", "--tier", "lite"])
    captured = capsys.readouterr()
    assert exit_code == int(ExitCode.INTERNAL), captured.err
    assert "unexpected RuntimeError" in captured.err
    with lock.acquire(str(state_root()), str(repo), 0, lambda: False):
        pass  # not busy: the lock was released


def test_a_signal_style_fail_with_no_step_started_is_allow_and_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A record whose steps are all not_run (a signal after the record, before the first step)."""
    repo = failing(tmp_path, monkeypatch)
    real = run.execute

    def with_no_step(args: Any) -> Any:
        outcome = real(args)
        payload = {**outcome.payload, "result": "fail", "reason": "interrupted"}
        payload["steps"] = [{**s, "status": "not_run"} for s in payload["steps"]]
        import dataclasses

        return dataclasses.replace(outcome, payload=payload)

    monkeypatch.setattr(run, "execute", with_no_step)
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert (document["code"], document["decision"], document["counted"]) == (
        "interrupted",
        "allow",
        False,
    )
    assert counter_files() == []
    assert repo.exists()


def test_the_counter_is_updated_before_the_tree_lock_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    seen: list[bool] = []
    real = counter.Counters.count

    def watching(self: Any, digest: str, cap: int, *a: Any, **k: Any) -> Any:
        # While the counter is updated the tree lock is still held: a second run is busy.
        try:
            with lock.acquire(str(state_root()), str(repo), 0, lambda: False):
                seen.append(False)
        except Exception:  # noqa: BLE001
            seen.append(True)
        return real(self, digest, cap, *a, **k)

    monkeypatch.setattr(counter.Counters, "count", watching)
    decide_cmd(capsys, "--tier", "lite")
    assert seen == [True]


def test_nothing_is_written_inside_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)

    def listing() -> list[tuple[str, int]]:
        found = []
        for base, dirs, files in os.walk(repo):
            dirs[:] = [d for d in dirs if d != ".git"]
            found += [
                (os.path.join(base, f), os.stat(os.path.join(base, f)).st_mtime_ns) for f in files
            ]
        return sorted(found)

    before = listing()
    decide_cmd(capsys, "--tier", "lite")
    decide_cmd(capsys, "--tier", "lite", "--reset")
    assert listing() == before
    assert all(str(repo) not in str(p) for p in counter_files())


def test_output_writes_the_same_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    target = tmp_path / "out.json"
    target.write_text("old")
    document, _ = decide_cmd(capsys, "--tier", "lite", "--output", str(target))
    assert json.loads(target.read_text()) == document


def test_an_output_that_cannot_be_cleared_is_a_late_usage_error_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    target = tmp_path / "dir-here"
    target.mkdir()
    document, err = decide_cmd(capsys, "--tier", "lite", "--output", str(target))
    assert (document["code"], document["decision"], document["verified"]) == (
        "usage",
        "allow",
        False,
    )
    assert counter_files() == [] and not (state_root() / "runs").exists()
    assert "--output" in err


def test_two_trees_do_not_share_a_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first = failing(tmp_path, monkeypatch)
    for _ in range(3):
        decide_cmd(capsys, "--tier", "lite")
    other = tmp_path / "other"
    from tests.git_util import git

    git(first, "worktree", "add", str(other), "-b", "second")
    touch(other)
    monkeypatch.chdir(other)
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert (document["decision"], document["attempt"]) == ("block", 1)
    assert len(counter_files()) == 2


def test_a_recreated_tree_starts_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = failing(tmp_path, monkeypatch)
    for _ in range(3):
        decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    document = json.loads(found.read_text())
    document["tree_ino"] += 1  # as if the worktree at this path had been recreated
    found.write_text(json.dumps(document))
    fresh = decide_cmd(capsys, "--tier", "lite")[0]
    assert (fresh["decision"], fresh["attempt"]) == ("block", 1)
    assert repo.exists()


def test_the_end_of_run_prune_never_touches_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch, retention="1h")
    decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    old = 1_000_000_000
    document = json.loads(found.read_text())
    document["updated"] = "2001-09-09T01:46:40Z"
    found.write_text(json.dumps(document))
    os.utime(found, (old, old))
    decide_cmd(capsys, "--tier", "lite", "--no-count")
    assert counter_files() == [found]


def test_prune_removes_old_counters_and_reports_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    document = json.loads(found.read_text())
    document["updated"] = "2001-09-09T01:46:40Z"
    found.write_text(json.dumps(document))
    capsys.readouterr()
    assert cli.main(["--json", "prune", "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/prune", dry)
    assert dry["counters_removed"] == 1 and found.exists()
    assert cli.main(["--json", "prune"]) == 0
    real = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/prune", real)
    assert real["counters_removed"] == 1 and not found.exists()


def test_prune_without_counters_has_no_counters_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing(tmp_path, monkeypatch)
    capsys.readouterr()
    assert cli.main(["--json", "prune"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert "counters_removed" not in document
