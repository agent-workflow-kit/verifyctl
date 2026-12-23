"""``--label KEY=VALUE`` on ``run`` and ``decide`` (#73): the form, masking, storage, no effect."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.record_util import add_run, result
from tests.run_util import project, state_root, stored, touch, verify
from tests.test_decide import FAIL, counter_files, decide_cmd
from verifyctl import cli, labels, records
from verifyctl.logs import MASK
from verifyctl.recordschema import RunResult

PASS = "version: 1\nlite:\n  - {name: t, run: ['true']}\n"
SECRET = "s3cr3t-value-0123456789"


# --- the form ---


@pytest.mark.parametrize(
    "given, expected",
    [
        ([], {}),
        (None, {}),
        (["a=b"], {"a": "b"}),
        (["task=build it"], {"task": "build it"}),
        (["k=a=b=c"], {"k": "a=b=c"}),  # the first "=" splits
        (["k=="], {"k": "="}),
        (["a.b_c-d9=x"], {"a.b_c-d9": "x"}),
        (["a" * 32 + "=x"], {"a" * 32: "x"}),
        (["k=" + "v" * 128], {"k": "v" * 128}),
        (["k=~"], {"k": "~"}),
        (["k=a b"], {"k": "a b"}),
        ([f"k{n}=v" for n in range(8)], {f"k{n}": "v" for n in range(8)}),
    ],
)
def test_valid_labels(given: list[str] | None, expected: dict[str, str]) -> None:
    assert labels.parse(given) == expected


@pytest.mark.parametrize(
    "given",
    [
        ["novalue"],
        ["k="],  # empty value
        ["=v"],  # empty key
        ["K=v"],
        ["1k=v"],
        ["_k=v"],
        ["k k=v"],
        ["a" * 33 + "=v"],
        ["k=" + "v" * 129],
        ["k= v"],
        ["k=v "],
        ["k= "],
        ["k=v\n"],
        ["k=a\nb"],
        ["k=a\tb"],
        ["k=a\x00b"],
        ["k=a\x1bb"],
        ["k=a\x7fb"],
        ["k=\u202ex"],  # bidirectional override
        ["k=caf\u00e9"],
        ["k=\u200bx"],
        ["k=\udcff"],  # undecodable byte, as argv carries it
        ["k\n=v"],
        ["k=v", "k=w"],  # a repeated key, also with the same value
        ["k=v", "k=v"],
        [f"k{n}=v" for n in range(9)],
        ["\u00e9=v"],
    ],
)
def test_invalid_labels_are_refused(given: list[str]) -> None:
    with pytest.raises(ValueError):
        labels.parse(given)


def test_an_error_never_repeats_the_value_or_the_key() -> None:
    for given in (["k=" + SECRET + "\n"], ["k=" + SECRET, "k=other"], [SECRET]):
        with pytest.raises(ValueError) as caught:
            labels.parse(given)
        assert SECRET not in str(caught.value)
    for given in (["abcdefghij1234=v", "abcdefghij1234=w"], ["abcdefghij1234= v"]):
        with pytest.raises(ValueError) as caught:
            labels.parse(given)
        assert "abcdefghij1234" not in str(caught.value)


def test_masking_replaces_a_secret_value_and_keeps_the_rest() -> None:
    assert labels.masked({"a": SECRET, "b": "plain"}, (SECRET,)) == {"a": MASK, "b": "plain"}
    assert labels.masked({"a": f"x {SECRET} y"}, (SECRET,)) == {"a": f"x {MASK} y"}
    assert labels.masked({"a": SECRET}, ()) == {"a": SECRET}  # nothing configured


def test_every_printable_ascii_value_survives_masking_unchanged() -> None:
    value = "".join(chr(c) for c in range(0x20, 0x7F))[1:] + " "
    value = value.strip(" ")
    assert labels.masked({"k": value}, ()) == {"k": value}


# --- the command line ---


@pytest.mark.parametrize(
    "argv",
    [
        ("run", "--tier", "lite", "--label", "k"),
        ("run", "--tier", "lite", "--label", "k="),
        ("run", "--tier", "lite", "--label", ""),
        ("run", "--tier", "lite", "--label", "K=v"),
        ("run", "--tier", "lite", "--label", "k=v", "--label", "k=w"),
        ("run", "--tier", "lite", "--label", "k=caf\u00e9"),
        ("run", "--tier", "lite", "--label", "k=a\nb"),
        ("run", "--tier", "lite", "--label", "k=a\x00b"),
        ("run", "--tier", "lite", "--label", "k=v", "--dry-run"),
        ("decide", "--tier", "lite", "--label", "k=v", "--label", "k=v"),
        ("decide", "--tier", "lite", "--label", "k=\u202ex"),
    ],
)
def test_a_bad_command_line_is_a_usage_error_and_nothing_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: Any
) -> None:
    repo = project(tmp_path, monkeypatch, PASS)
    touch(repo)
    capsys.readouterr()
    assert cli.main(["--json", *argv]) == 2
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/error", document)
    assert document["error"]["code"] == "usage"
    assert not (state_root() / "runs").exists()


def test_nine_labels_on_the_command_line_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    touch(project(tmp_path, monkeypatch, PASS))
    argv = ["--json", "run", "--tier", "lite"]
    for n in range(9):
        argv += ["--label", f"k{n}=v"]
    capsys.readouterr()
    assert cli.main(argv) == 2
    assert not (state_root() / "runs").exists()


def test_help_wins_over_a_bad_label(capsys: pytest.CaptureFixture[str]) -> None:
    for command in ("run", "decide"):
        capsys.readouterr()
        assert cli.main([command, "--label", "BAD", "--help"]) == 0
        assert "--label KEY=VALUE" in capsys.readouterr().out


# --- the run result and the record ---


def test_labels_are_in_the_result_and_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    touch(project(tmp_path, monkeypatch, PASS))
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--label", "task=fix it", "--label", "n=a=b"
    )
    assert document["labels"] == {"task": "fix it", "n": "a=b"}
    assert stored(document["run_id"])["labels"] == {"task": "fix it", "n": "a=b"}
    shown = _show(capsys, document["run_id"])
    assert shown["labels"] == {"task": "fix it", "n": "a=b"}


def test_no_label_gives_an_empty_object_printed_and_no_key_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    touch(project(tmp_path, monkeypatch, PASS))
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["labels"] == {}
    assert "labels" not in stored(document["run_id"])  # an older reader must still read it
    assert _show(capsys, document["run_id"])["labels"] == {}


def test_not_declared_result_carries_the_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    document, _ = verify(capsys, "run", "--tier", "lite", "--label", "a=b", code=10)
    assert document["result"] == "not_declared"
    assert document["labels"] == {"a": "b"}


def test_a_secret_value_is_masked_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_TEST_SECRET", SECRET)
    touch(project(tmp_path, monkeypatch, PASS, mask_env=["MY_TEST_SECRET"]))
    out = tmp_path / "out.json"
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--label", f"tok={SECRET}", "--output", str(out)
    )
    assert document["labels"] == {"tok": MASK}
    assert stored(document["run_id"])["labels"] == {"tok": MASK}
    assert json.loads(out.read_text())["labels"] == {"tok": MASK}
    assert SECRET not in json.dumps(_show(capsys, document["run_id"]))
    for path in state_root().rglob("*"):
        if path.is_file():
            assert SECRET not in path.read_text(errors="replace"), path


def test_a_label_value_embedding_a_secret_is_masked_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_TEST_SECRET", SECRET)
    touch(project(tmp_path, monkeypatch, PASS, mask_env=["MY_TEST_SECRET"]))
    document, _ = verify(capsys, "run", "--tier", "lite", "--label", f"u=https://x/{SECRET}/y")
    assert document["labels"] == {"u": f"https://x/{MASK}/y"}


def test_a_secret_is_masked_for_decide_also_when_no_run_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_TEST_SECRET", SECRET)
    project(tmp_path, monkeypatch, None, mask_env=["MY_TEST_SECRET"])
    document, _ = decide_cmd(capsys, "--tier", "lite", "--label", f"tok={SECRET}", "--label", "a=b")
    assert document["result"] == "not_declared" and document["code"] == "no_declaration"
    assert document["labels"] == {"tok": MASK, "a": "b"}


# --- decide ---


def test_decide_echoes_labels_with_a_run_and_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, FAIL)
    touch(repo)
    document, _ = decide_cmd(capsys, "--tier", "lite", "--label", "task=t1")
    assert document["code"] == "step_failed"
    assert document["labels"] == {"task": "t1"}
    assert stored(document["run_id"])["labels"] == {"task": "t1"}
    plain, _ = decide_cmd(capsys, "--tier", "lite")
    assert plain["labels"] == {}
    assert "labels" not in stored(plain["run_id"])


def test_decide_echoes_no_label_when_the_config_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # No mask_env is known, so a secret could not be masked: nothing is echoed.
    monkeypatch.setenv("MY_TEST_SECRET", SECRET)
    project(tmp_path, monkeypatch, PASS, mask_env=["MY_TEST_SECRET"])
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.write_text("not: [valid\n")
    document, err = decide_cmd(
        capsys, "--tier", "lite", "--label", f"tok={SECRET}", "--label", "a=b"
    )
    assert document["result"] is None
    assert document["labels"] == {}
    assert SECRET not in json.dumps(document) and SECRET not in err


def test_decide_labels_equal_the_stored_labels_of_a_run_that_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MY_TEST_SECRET", SECRET)
    touch(project(tmp_path, monkeypatch, PASS, mask_env=["MY_TEST_SECRET"]))
    document, err = decide_cmd(
        capsys, "--tier", "lite", "--label", f"tok={SECRET}", "--label", "a=b"
    )
    assert document["result"] == "pass"
    assert document["labels"] == {"tok": MASK, "a": "b"}
    assert stored(document["run_id"])["labels"] == document["labels"]
    assert SECRET not in json.dumps(document) and SECRET not in err


@pytest.mark.parametrize("command", ["run", "decide"])
def test_a_key_holding_a_secret_is_a_usage_error_that_repeats_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    key = "abcdefghij1234"  # fits the key pattern
    monkeypatch.setenv("MY_TEST_SECRET", key)
    touch(project(tmp_path, monkeypatch, PASS, mask_env=["MY_TEST_SECRET"]))
    capsys.readouterr()
    assert cli.main(["--json", command, "--tier", "lite", "--label", f"{key}=v"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["error"]["code"] == "usage"
    assert key not in captured.out and key not in captured.err
    assert not (state_root() / "runs").exists()


# --- no effect ---


def test_labels_change_neither_the_digest_nor_the_counter_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, FAIL)
    touch(repo)
    one, _ = decide_cmd(capsys, "--tier", "lite")
    (found,) = counter_files()
    name = found.name
    two, _ = decide_cmd(capsys, "--tier", "lite", "--label", "a=1")
    three, _ = decide_cmd(capsys, "--tier", "lite", "--label", "a=2", "--label", "b=3")
    assert one["declaration_digest"] == two["declaration_digest"] == three["declaration_digest"]
    assert [one["attempt"], two["attempt"], three["attempt"]] == [1, 2, 3]
    (found,) = counter_files()  # still the one file
    assert found.name == name
    assert "a=" not in found.read_text() and "label" not in found.read_text()


def test_labels_are_not_in_the_log_line_nor_the_step_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    value = "uniquelabelvalue77"
    declaration = (
        "version: 1\nlite:\n  - name: t\n"
        f"    run: [sh, -c, 'env | grep -i {value} && exit 1; exit 0']\n"
    )
    touch(project(tmp_path, monkeypatch, declaration))
    document, _ = verify(capsys, "run", "--tier", "lite", "--label", f"mine={value}")
    assert document["result"] == "pass"
    assert document["labels"] == {"mine": value}
    log = state_root() / records.LOG
    assert value not in log.read_text()
    assert "label" not in log.read_text()
    for line in log.read_text().splitlines():
        assert "labels" not in json.loads(line)


def test_a_label_combines_with_deadline_and_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    touch(project(tmp_path, monkeypatch, PASS))
    out = tmp_path / "out.json"
    document, _ = verify(
        capsys, "run", "--tier", "lite", "--label", "a=b", "--deadline", "5m", "--output", str(out)
    )
    assert document["result"] == "pass"
    assert document["labels"] == {"a": "b"}
    assert json.loads(out.read_text())["labels"] == {"a": "b"}
    plain, _ = decide_cmd(capsys, "--tier", "lite", "--label", "c=d", "--deadline", "5m")
    assert plain["labels"] == {"c": "d"}


def test_the_digest_of_a_run_does_not_depend_on_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    touch(project(tmp_path, monkeypatch, PASS))
    plain, _ = verify(capsys, "run", "--tier", "lite")
    labelled, _ = verify(capsys, "run", "--tier", "lite", "--label", "a=b")
    assert plain["declaration"]["digest"] == labelled["declaration"]["digest"]
    assert plain["result"] == labelled["result"] == "pass"


# --- the record model ---


def test_a_record_without_labels_is_readable_and_has_none() -> None:
    document = result()
    assert "labels" not in document
    assert records.parse_record(json.dumps(document).encode()) is not None
    assert RunResult.model_validate(document).labels == {}


def test_record_labels_are_checked() -> None:
    ok = result(labels={"a": "b", "k": "v" * 1024})
    assert records.parse_record(json.dumps(ok).encode()) is not None
    assert not schema_util.errors("cli/run", ok)
    for bad in (
        {"A": "b"},
        {"a": ""},
        {"a": "v" * 1025},
        {"a": "caf\u00e9"},
        {"a": "x\ny"},
        {"a": 1},
        {f"k{n}": "v" for n in range(9)},
    ):
        document = result(labels=bad)
        assert records.parse_record(json.dumps(document).encode()) is None, bad
        assert schema_util.errors("cli/run", document), bad


def test_a_stored_label_with_a_trailing_newline_is_refused_by_the_model() -> None:
    for bad in ({"a\n": "b"}, {"a": "b\n"}):
        with pytest.raises(ValueError):
            RunResult.model_validate(result(labels=bad))
        assert records.parse_record(json.dumps(result(labels=bad)).encode()) is None


def test_the_decide_schema_requires_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    touch(project(tmp_path, monkeypatch, PASS))
    document, _ = decide_cmd(capsys, "--tier", "lite")
    assert not schema_util.errors("cli/decide", document)
    del document["labels"]
    assert schema_util.errors("cli/decide", document)


def test_an_empty_labels_object_is_not_written(tmp_path: Path) -> None:
    root = tmp_path / "state"
    path = add_run(root, __import__("datetime").timedelta(hours=1), labels={})
    assert "labels" not in json.loads((path / "record.json").read_text())
    path = add_run(root, __import__("datetime").timedelta(hours=2), labels={"a": "b"})
    assert json.loads((path / "record.json").read_text())["labels"] == {"a": "b"}


def _show(capsys: pytest.CaptureFixture[str], run_id: str) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["--json", "show-run", run_id]) == 0
    document: dict[str, Any] = json.loads(capsys.readouterr().out)
    return document
