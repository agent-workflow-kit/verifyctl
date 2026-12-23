import argparse
import io
import json
import os
import shlex
import signal
import sys
from pathlib import Path

import pytest

from tests import golden, schema_util
from verifyctl import __version__, cli
from verifyctl.errors import ErrorCode, ExitCode, RefusalReason, VerifyctlError
from verifyctl.gateway import ChildSpec, SubprocessGateway

COMMANDS = {
    "run": ["run", "--tier", "lite"],
    "decide": ["decide", "--tier", "lite"],
    "validate": ["validate"],
    "show-declaration": ["show-declaration"],
    "last": ["last", "--tier", "full"],
    "prune": ["prune"],
    "show-run": ["show-run", "20261221T140000Z-aaaaaa"],
    "runs": ["runs", "--repo", "github.com/example/shop"],
    "schema": ["schema", "--list"],
}


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[argparse.Namespace]:
    """Every command succeeds and records what it was given."""
    calls: list[argparse.Namespace] = []

    def handler(args: argparse.Namespace) -> cli.Result:
        calls.append(args)
        return cli.Result({"ok": True}, "ok", ExitCode.OK)

    for name in COMMANDS:
        monkeypatch.setitem(cli.HANDLERS, name, handler)
    return calls


def fail_with(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    def handler(args: argparse.Namespace) -> cli.Result:
        raise error

    monkeypatch.setitem(cli.HANDLERS, "run", handler)


def error_of(out: str) -> dict[str, str]:
    document = json.loads(out)
    schema_util.assert_valid("cli/error", document)
    assert out.endswith("\n") and out.count("\n") == 1
    return document["error"]


# --- no unimplemented path looks like a pass ---

IMPLEMENTED = {
    "run",
    "decide",
    "validate",
    "show-declaration",
    "prune",
    "last",
    "show-run",
    "runs",
    "schema",
}


@pytest.mark.parametrize("name", [n for n in COMMANDS if n not in IMPLEMENTED])
def test_an_unimplemented_command_is_an_internal_error(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*COMMANDS[name], "--json"]) == 1
    captured = capsys.readouterr()
    error = error_of(captured.out)
    assert error == {"code": "internal", "message": f"`{name}` is not implemented yet"}
    assert "not implemented" in captured.err


def test_unimplemented_output_is_golden(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every command is implemented now, so stand one in with the placeholder handler.
    monkeypatch.setitem(cli.HANDLERS, "last", cli._not_implemented("last"))
    assert cli.main(["--json", "last", "--tier", "lite"]) == 1
    golden.assert_output("error-not-implemented", capsys.readouterr().out)


def test_the_handlers_are_the_commands_of_the_interface() -> None:
    assert set(cli.HANDLERS) == set(COMMANDS)


@pytest.mark.parametrize("argv", [[], ["--quiet"], ["nonsense"]])
def test_without_a_command_it_is_a_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("usage: verifyctl")
    assert "verifyctl: error: usage: " in captured.err


# --- global flags ---


@pytest.mark.parametrize("name", COMMANDS)
@pytest.mark.parametrize("before", [True, False])
def test_global_flags_work_on_both_sides_of_the_command(
    name: str, before: bool, seen: list[argparse.Namespace], tmp_path: Path
) -> None:
    config = tmp_path / "c.yaml"
    config.write_text("")
    flags = ["--json", "--verbose", "--config", str(config), "--tree", "some/where"]
    argv = [*flags, *COMMANDS[name]] if before else [*COMMANDS[name], *flags]
    assert cli.main(argv) == 0
    (args,) = seen
    assert (args.json, args.verbose, args.quiet) == (True, True, False)
    assert (args.config, args.tree) == (str(config), "some/where")


def test_defaults(seen: list[argparse.Namespace]) -> None:
    assert cli.main(["run", "--tier", "full"]) == 0
    (args,) = seen
    assert (args.json, args.verbose, args.quiet, args.config, args.tree) == (
        False,
        False,
        False,
        None,
        None,
    )
    assert (args.base, args.scope, args.wait, args.output, args.dry_run) == (
        "HEAD",
        ["auto"],
        None,
        None,
        False,
    )


def test_command_flags_reach_the_handler(seen: list[argparse.Namespace]) -> None:
    run = "run --tier lite --base main --scope a --scope b --wait 0 --dry-run"
    assert cli.main(run.split()) == 0
    assert cli.main("last --tier full --any-branch --repo local/x".split()) == 0
    assert cli.main("prune --older-than 7d --dry-run".split()) == 0
    ran, last, prune = seen
    assert (ran.tier, ran.base, ran.scope, ran.wait, ran.dry_run) == (
        "lite",
        "main",
        ["a", "b"],
        0.0,
        True,
    )
    assert (last.tier, last.any_branch, last.repo) == ("full", True, "local/x")
    assert (prune.older_than, prune.dry_run) == (7 * 86400, True)


@pytest.mark.parametrize(
    ("argv", "seconds"),
    [
        ("run --tier lite --wait 0", 0.0),
        ("run --tier lite --wait 0ms", 0.0),
        ("run --tier lite --wait 1.5m", 90.0),
        ("prune --older-than 36h", 129600.0),
        ("prune --older-than 500ms", 0.5),
    ],
)
def test_durations_reach_the_handler_in_seconds(
    argv: str, seconds: float, seen: list[argparse.Namespace]
) -> None:
    assert cli.main(argv.split()) == 0
    (args,) = seen
    assert (args.wait if args.command == "run" else args.older_than) == seconds


@pytest.mark.parametrize(
    ("argv", "flag"),
    [
        (["run", "--tier", "lite", "--wait", "1h"], "--wait"),
        (["run", "--tier", "lite", "--wait", "1d"], "--wait"),
        (["run", "--tier", "lite", "--wait=-1"], "--wait"),
        (["run", "--tier", "lite", "--wait", "soon"], "--wait"),
        (["run", "--tier", "lite", "--wait", "nan"], "--wait"),
        (["run", "--tier", "lite", "--wait", "9" * 5000], "--wait"),
        (["run", "--tier", "lite", "--dry-run", "--wait", "x"], "--wait"),
        (["prune", "--older-than", "0"], "--older-than"),
        (["prune", "--older-than", "0d"], "--older-than"),
        (["prune", "--older-than", "1w"], "--older-than"),
        (["prune", "--older-than", "\u0661d"], "--older-than"),
        (["prune", "--older-than", " 1d"], "--older-than"),
    ],
)
def test_a_value_that_is_not_a_duration_is_a_usage_error(
    argv: list[str],
    flag: str,
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main([*argv, "--json"]) == 2
    error = error_of(capsys.readouterr().out)
    assert error["code"] == "usage" and flag in error["message"]
    assert len(error["message"]) < 200
    assert seen == []


@pytest.mark.parametrize("scope", [["auto"], ["all"], ["all", "all"], ["a", "b"]])
def test_accepted_scopes(scope: list[str], seen: list[argparse.Namespace]) -> None:
    argv = ["run", "--tier", "lite"]
    for value in scope:
        argv += ["--scope", value]
    assert cli.main(argv) == 0
    assert seen[0].scope == scope


def test_output_with_dry_run_is_the_golden_usage_error(
    seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main("run --tier lite --output f --dry-run --json".split()) == 2
    golden.assert_output("error-usage", capsys.readouterr().out)
    assert seen == []


@pytest.mark.parametrize(
    "argv",
    [
        "run",
        "last",
        "run --tier quick",
        "run --tier LITE",
        "run --tier lite --tier full",
        "run --tier lite --base a --base b",
        "run --tier lite --wait 1 --wait 2",
        "run --tier lite --output a --output b",
        "last --tier lite --repo a --repo b",
        "prune --older-than 1d --older-than 2d",
        "--tree a --tree b validate",
        "--tree a validate --tree b",
        "--config /dev/null validate --config /dev/null",
        "--verbose --quiet validate",
        "--verbose validate --quiet",
        "validate --dry-run",
        "show-declaration --dry-run",
        "last --tier lite --dry-run",
        "--dry-run prune",
        "prune --yes",
        "validate --repo x",
        "run --tier lite --repo x",
        "run --tier lite --any-branch",
        "prune --wait 1",
        "validate extra",
        "run --tier lite --scope",
        "run --tier lite --scope auto --scope all",
        "run --tier lite --scope auto --scope core",
        "run --tier lite --scope core --scope all",
        # no abbreviations
        "run --ti lite",
        "validate --js",
        "validate --vers",
        # --version is not a flag of a command: it must not replace a run with exit 0
        "run --tier lite --version",
    ],
)
def test_usage_errors(
    argv: str, seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*argv.split(), "--json"]) == 2
    assert error_of(capsys.readouterr().out)["code"] == "usage"
    assert seen == []


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--tier", ""],
        ["run", "--tier", "lite", "--base", ""],
        ["run", "--tier", "lite", "--scope", ""],
        ["run", "--tier", "lite", "--output="],
        ["last", "--tier", "lite", "--repo", ""],
        ["--tree", "", "validate"],
        ["--config", "", "validate"],
    ],
)
def test_empty_values_are_refused(
    argv: list[str], seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == 2
    assert seen == []


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_config_must_name_a_file(
    kind: str,
    seen: list[argparse.Namespace],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "nope.yaml" if kind == "missing" else tmp_path
    assert cli.main(["--json", "--config", str(path), "validate"]) == 2
    error = error_of(capsys.readouterr().out)
    assert error["code"] == "usage" and "--config" in error["message"]
    assert seen == []


@pytest.mark.parametrize("hostile", ["\x1b[2J", "a\nverifyctl: ok", "\u202ex", "\udcff", "é"])
def test_hostile_arguments_are_cleaned(hostile: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--json", hostile]) == 2
    captured = capsys.readouterr()
    assert captured.out.isascii()
    message = error_of(captured.out)["message"]
    assert not any("\ud800" <= c <= "\udfff" for c in message)
    assert not any(c in captured.err for c in "\x1b\u202e\udcff")
    assert sum(line.startswith("verifyctl:") for line in captured.err.splitlines()) == 1


def test_a_huge_argument_is_not_echoed_whole(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--json", "x" * 1_000_000]) == 2
    captured = capsys.readouterr()
    assert len(captured.out) < 3000 and len(captured.err) < 3000


def test_json_after_a_double_dash_is_not_the_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate", "--", "--json"]) == 2
    assert capsys.readouterr().out == ""


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"verifyctl {__version__}\n"


@pytest.mark.parametrize("argv", [["--help"], ["run", "--help"]])
def test_help(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(argv) == 0
    assert capsys.readouterr().out.startswith("usage: verifyctl")


@pytest.mark.parametrize(
    "argv",
    [
        "--version run --tier lite",
        "--version validate",
        "--version --bogus",
        "--version nonsense",
        "--version --verbose --quiet",
        "--bogus --version",
    ],
)
def test_version_does_not_hide_the_rest_of_the_command_line(
    argv: str, seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*argv.split(), "--json"]) == 2
    assert error_of(capsys.readouterr().out)["code"] == "usage"
    assert seen == []


@pytest.mark.parametrize("argv", [["--json", "--version"], ["--version", "--quiet", "--tree", "x"]])
def test_version_with_global_flags(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(argv) == 0
    assert capsys.readouterr() == (f"verifyctl {__version__}\n", "")


# --help wins over everything else on the line, and shows the help of the command named.
HELP_NEXT_TO_ERRORS = [
    ("run", "run --tier x --help"),
    ("run", "run --help --tier x"),
    ("run", "run --tier lite --tier full --help"),
    ("run", "run --tier lite --base --help"),
    ("run", "run --tier lite --wait nope --help"),
    ("run", "run --tier lite --scope --help"),
    ("run", "run --tier lite --scope auto --scope all --help"),
    ("run", "run --tier lite --output x --dry-run --help"),
    ("run", "run --tier lite --verbose --quiet --help"),
    ("run", "run --ti lite --help"),
    ("run", "run --bogus extra --help"),
    ("run", "--config /nonexistent run --tier lite --help"),
    ("run", "--version run --tier lite --help"),
    ("run", "run --tier lite --version --help"),
    ("validate", "validate extra --help"),
    ("validate", "validate --tier x --help"),
    ("validate", "validate --config '' --help"),
    ("validate", "validate --json --json --help"),
    ("validate", "validate --config a --config b --help"),
    ("validate", "validate --vers --help"),
    ("show-declaration", "show-declaration --tree --help"),
    ("show-declaration", "show-declaration --repo x --help"),
    ("last", "last --tier x --help"),
    ("last", "last --help --tier"),
    ("last", "last --tier lite --repo '' --help"),
    ("prune", "prune --older-than nope --help"),
    ("prune", "prune --older-than 1d --older-than 2d --help"),
    ("prune", "prune --wait 1 --help"),
    ("prune", "prune --config --help"),
]


@pytest.mark.parametrize(("command", "argv"), HELP_NEXT_TO_ERRORS)
@pytest.mark.parametrize("flag", ["--help", "-h"])
@pytest.mark.parametrize("as_json", [False, True])
def test_help_wins_next_to_invalid_values(
    command: str,
    argv: str,
    flag: str,
    as_json: bool,
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
) -> None:
    line = shlex.split(argv.replace("--help", flag)) + (["--json"] if as_json else [])
    assert cli.main(line) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith(f"usage: verifyctl {command}")
    assert captured.err == ""
    assert seen == []


@pytest.mark.parametrize("command", COMMANDS)
def test_plain_help_of_every_command(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([command, "--help"]) == 0
    assert capsys.readouterr().out.startswith(f"usage: verifyctl {command}")


# The value of --config/--tree is skipped: a command name there is not the command asked about.
HELP_AFTER_GLOBAL_VALUES = [
    ("validate", "--config run validate --config --help"),
    ("prune", "--tree last prune --older-than --help"),
    ("last", "--config run --config validate last --tier x --help"),
    ("run", "--tree validate --config last run --tier x --help"),
]


@pytest.mark.parametrize(("command", "argv"), HELP_AFTER_GLOBAL_VALUES)
def test_help_skips_the_values_of_config_and_tree(
    command: str,
    argv: str,
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(shlex.split(argv)) == 0
    assert capsys.readouterr().out.startswith(f"usage: verifyctl {command}")
    assert seen == []


def _files_under(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def test_help_next_to_invalid_values_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    output = tmp_path / "out" / "result.json"
    output.parent.mkdir()
    output.write_text("previous result")
    monkeypatch.chdir(cwd)
    home = Path(os.environ["HOME"])
    before = (_files_under(tmp_path), _files_under(home))

    line = ["run", "--tier", "x", "--output", str(output), "--wait", "zz", "--help"]
    assert cli.main(line) == 0

    assert capsys.readouterr().out.startswith("usage: verifyctl run")
    assert output.read_text() == "previous result"
    assert (_files_under(tmp_path), _files_under(home)) == before
    assert seen == []


@pytest.mark.parametrize(
    "argv", ["--bogus --help", "--version --help", "--verbose --quiet --help", "nonsense --help"]
)
def test_top_level_help_wins_next_to_errors(
    argv: str, seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv.split()) == 0
    assert capsys.readouterr().out.startswith("usage: verifyctl [")
    assert seen == []


@pytest.mark.parametrize(
    "argv",
    ["--hel", "run --tier x --hel", "run --tier x -- --help", "run --tier x --help=1", "--he"],
)
def test_only_the_exact_help_flag_wins(
    argv: str, seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--json", *shlex.split(argv)]) == 2
    assert error_of(capsys.readouterr().out)["code"] == "usage"
    assert seen == []


def test_help_exits_at_once(
    seen: list[argparse.Namespace], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--help", "--bogus"]) == 0
    assert cli.main(["run", "-h", "--bogus"]) == 0
    assert seen == []


def test_a_huge_config_path_is_not_echoed_whole(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--json", "--config", "x" * 100_000, "validate"]) == 2
    captured = capsys.readouterr()
    assert "--config" in error_of(captured.out)["message"]
    assert len(captured.out) < 3000 and len(captured.err) < 3000


# --- a stream that was closed, or that cannot encode the text ---


def succeed_with(monkeypatch: pytest.MonkeyPatch, human: str, payload: dict[str, str]) -> None:
    def handler(args: argparse.Namespace) -> cli.Result:
        return cli.Result(payload, human, ExitCode.FAIL)

    monkeypatch.setitem(cli.HANDLERS, "validate", handler)


@pytest.mark.parametrize(
    "argv", [["validate"], ["validate", "--json"], ["--version"], ["--help"], ["run", "--help"]]
)
def test_output_owed_to_a_closed_stdout_is_not_success(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    succeed_with(monkeypatch, "ok", {"a": "b"})
    monkeypatch.setattr(sys, "stdout", None)
    assert cli.main(argv) == 1
    assert capsys.readouterr().err == ""  # lost output is not a bug to report


def test_an_os_error_of_a_command_is_still_internal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fail_with(monkeypatch, BrokenPipeError())
    assert cli.main(["run", "--tier", "lite", "--json"]) == 1
    captured = capsys.readouterr()
    assert error_of(captured.out)["code"] == "internal"
    assert "unexpected BrokenPipeError" in captured.err


def test_an_error_envelope_owed_to_a_closed_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fail_with(monkeypatch, VerifyctlError(ErrorCode.NOT_FOUND, "nothing"))
    monkeypatch.setattr(sys, "stdout", None)
    assert cli.main(["run", "--tier", "lite", "--json"]) == 1
    assert "not_found: nothing" in capsys.readouterr().err
    # Nothing was owed to stdout: the error keeps its own code.
    assert cli.main(["run", "--tier", "lite"]) == 10


def test_a_closed_stderr_is_tolerated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fail_with(monkeypatch, VerifyctlError(ErrorCode.NOT_FOUND, "nothing"))
    monkeypatch.setattr(sys, "stderr", None)
    assert cli.main(["run", "--tier", "lite", "--json"]) == 10
    assert error_of(capsys.readouterr().out)["code"] == "not_found"


def ascii_stream() -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict", newline="\n")


def written(stream: io.TextIOWrapper) -> bytes:
    stream.flush()
    buffer = stream.buffer
    assert isinstance(buffer, io.BytesIO)
    return buffer.getvalue()


def test_unencodable_text_is_replaced_and_the_exit_code_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    succeed_with(monkeypatch, "caf\u00e9 \x1b", {"a": "caf\u00e9"})
    fail_with(monkeypatch, VerifyctlError(ErrorCode.NOT_FOUND, "caf\u00e9"))
    out, err = ascii_stream(), ascii_stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    assert cli.main(["validate"]) == 12
    assert written(out) == b"caf? ?\n"
    assert cli.main(["run", "--tier", "lite"]) == 10
    assert written(err) == b"verifyctl: error: not_found: caf?\n"


@pytest.mark.parametrize(
    ("encoding", "char"), [("cp437", "\u00a9"), ("iso8859-15", "\u00a4"), ("koi8-r", "\u00e9")]
)
def test_text_a_charmap_codec_cannot_encode_is_replaced(
    encoding: str, char: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # These codecs name themselves "charmap" in the error, which is not the stream's encoding.
    succeed_with(monkeypatch, f"a {char} b", {})
    out = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict", newline="\n")
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["validate"]) == 12
    assert written(out) == b"a ? b\n"


class NamelessAscii(io.StringIO):
    """Refuses non-ASCII text and has no encoding to name."""

    def write(self, text: str) -> int:
        text.encode("ascii")
        return super().write(text)


def test_a_stream_without_an_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    succeed_with(monkeypatch, "a \u00a9 b", {})
    out = NamelessAscii()
    monkeypatch.setattr(sys, "stdout", out)
    assert cli.main(["validate"]) == 12
    assert out.getvalue() == "a ? b\n"


# --- results and errors ---


def test_a_result_in_json_and_for_people(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(args: argparse.Namespace) -> cli.Result:
        return cli.Result({"b": 1, "a": "é"}, "one \x1b[1m\ntwo", ExitCode.TIER_MISSING)

    monkeypatch.setitem(cli.HANDLERS, "validate", handler)
    assert cli.main(["validate", "--json"]) == 23
    assert capsys.readouterr().out == '{"b":1,"a":"\\u00e9"}\n'
    assert cli.main(["validate"]) == 23
    assert capsys.readouterr().out == "one \ufffd[1m\ntwo\n"


@pytest.mark.parametrize(
    ("code", "exit_code"),
    [
        (ErrorCode.USAGE, 2),
        (ErrorCode.INVALID_CONFIG, 2),
        (ErrorCode.INVALID_DECLARATION, 2),
        (ErrorCode.BAD_BASE, 2),
        (ErrorCode.NOT_A_WORK_TREE, 2),
        (ErrorCode.NOT_FOUND, 10),
        (ErrorCode.INTERRUPTED, 12),
        (ErrorCode.REFUSED, 20),
        (ErrorCode.GIT_UNAVAILABLE, 1),
        (ErrorCode.INTERNAL, 1),
    ],
)
def test_every_error_code_has_its_exit_code(
    code: ErrorCode,
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reason = RefusalReason.UNTRUSTED_TREE if code is ErrorCode.REFUSED else None
    fail_with(monkeypatch, VerifyctlError(code, "m", reason))
    assert cli.main(["run", "--tier", "lite", "--json"]) == exit_code
    captured = capsys.readouterr()
    assert error_of(captured.out)["code"] == code.value
    assert captured.err.endswith(": m\n")


def test_a_refusal_is_golden(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = VerifyctlError(ErrorCode.REFUSED, "another run holds this tree", RefusalReason.BUSY)
    fail_with(monkeypatch, error)
    assert cli.main(["run", "--tier", "lite", "--json"]) == 20
    captured = capsys.readouterr()
    golden.assert_output("error-refused", captured.out)
    assert captured.err == "verifyctl: error: refused (busy): another run holds this tree\n"


def test_without_json_an_error_is_on_stderr_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fail_with(monkeypatch, VerifyctlError(ErrorCode.NOT_FOUND, "nothing"))
    assert cli.main(["run", "--tier", "lite", "--quiet"]) == 10
    assert capsys.readouterr() == ("", "verifyctl: error: not_found: nothing\n")


def test_an_interrupt(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fail_with(monkeypatch, KeyboardInterrupt())
    assert cli.main(["run", "--tier", "lite", "--json"]) == 12
    golden.assert_output("error-interrupted", capsys.readouterr().out)


def test_an_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fail_with(monkeypatch, KeyError("secret-value"))
    assert cli.main(["run", "--tier", "lite", "--json"]) == 1
    captured = capsys.readouterr()
    assert error_of(captured.out)["code"] == "internal"
    assert "KeyError" in captured.out
    assert "secret-value" not in captured.out + captured.err


@pytest.mark.parametrize("link", ["cause", "context"])
def test_a_verbose_traceback_has_types_and_frames_but_no_messages(
    link: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "-".join(("swordfish", ""))  # frames quote source lines, so not a literal

    def handler(args: argparse.Namespace) -> cli.Result:
        try:
            raise KeyError(secret + "inner")
        except KeyError as inner:
            error = ValueError(secret + "outer")
            error.add_note(secret + "note")
            if link == "cause":
                raise error from inner
            raise error  # noqa: B904

    monkeypatch.setitem(cli.HANDLERS, "validate", handler)
    assert cli.main(["validate", "--verbose", "--json"]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    for expected in ("Traceback", "KeyError", "ValueError", f'File "{__file__}"'):
        assert expected in captured.err
    assert captured.err.index("KeyError") < captured.err.index("ValueError")


def test_a_verbose_traceback_is_sanitized(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = type("Bad\x1b[2J\u202e", (Exception,), {})
    fail_with(monkeypatch, hostile())
    assert cli.main(["run", "--tier", "lite", "--verbose"]) == 1
    err = capsys.readouterr().err
    assert "Traceback" in err and "Bad\ufffd[2J\ufffd" in err
    assert "\x1b" not in err and "\u202e" not in err


# --- the real process ---


def run_module(*argv: str) -> tuple[int, bytes, bytes]:
    done = SubprocessGateway().run(
        (sys.executable, "-m", "verifyctl", *argv), env=os.environ, timeout=60
    )
    return done.returncode, done.stdout, done.stderr


def test_module_is_runnable() -> None:
    code, out, err = run_module()
    assert code == 2 and out == b""
    assert err.startswith(b"usage: verifyctl ")


def test_non_utf8_argument_in_a_real_process() -> None:
    code, out, _ = run_module("--json", os.fsdecode(b"\xff"))
    assert code == 2
    error_of(out.decode("ascii"))


OUTPUT_ARGVS = [["--help"], ["--version"], ["run", "--help"], ["run", "--tier", "lite", "--json"]]


def child_env(unbuffered: bool, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    if unbuffered:
        env["PYTHONUNBUFFERED"] = "1"
    return env | extra


def redirected(redirect: str, argv: list[str]) -> tuple[str, ...]:
    module = (sys.executable, "-m", "verifyctl", *argv)
    return ("sh", "-c", f'exec "$@" {redirect}', "sh", *module)


def assert_quiet_failure(argv: list[str], code: int, err: bytes) -> None:
    assert code == 1
    if "--json" in argv:  # the command's own error is still reported
        assert b"Traceback" not in err and b"Exception ignored" not in err
    else:  # --help and --version: nothing but the lost output went wrong
        assert err == b""


@pytest.mark.parametrize("unbuffered", [True, False])
@pytest.mark.parametrize("argv", OUTPUT_ARGVS)
def test_a_closed_pipe_is_not_success_and_not_noisy(argv: list[str], unbuffered: bool) -> None:
    child = SubprocessGateway().start(
        ChildSpec((sys.executable, "-m", "verifyctl", *argv), env=child_env(unbuffered))
    )
    assert child.stdout is not None and child.stderr is not None
    child.stdout.close()  # before the child has started to write
    err = child.stderr.read()
    assert_quiet_failure(argv, child.wait(timeout=60), err)


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="no /dev/full")
@pytest.mark.parametrize("unbuffered", [True, False])
@pytest.mark.parametrize("argv", OUTPUT_ARGVS)
def test_a_full_disk_is_not_success_and_not_noisy(argv: list[str], unbuffered: bool) -> None:
    done = SubprocessGateway().run(
        redirected(">/dev/full", argv), env=child_env(unbuffered), timeout=60
    )
    assert_quiet_failure(argv, done.returncode, done.stderr)


@pytest.mark.parametrize("unbuffered", [True, False])
@pytest.mark.parametrize("argv", OUTPUT_ARGVS)
def test_a_closed_file_descriptor_is_not_success(argv: list[str], unbuffered: bool) -> None:
    done = SubprocessGateway().run(redirected(">&-", argv), env=child_env(unbuffered), timeout=60)
    assert_quiet_failure(argv, done.returncode, done.stderr)


# A real process whose `validate` has a result: argv is the size of the text, then the command line.
STUB = """
import signal, sys
from verifyctl import cli
from verifyctl.errors import ExitCode

signal.signal(signal.SIGINT, signal.default_int_handler)
text = "\\u00e9" * int(sys.argv[1])
cli.HANDLERS["validate"] = lambda args: cli.Result({"a": text}, text, ExitCode.FAIL)
raise SystemExit(cli.main(sys.argv[2:]))
"""


@pytest.mark.parametrize(
    "extra",
    [
        {"PYTHONIOENCODING": "ascii"},
        {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PYTHONIOENCODING": ""},
    ],
)
@pytest.mark.parametrize("as_json", [True, False])
def test_a_non_utf8_stdout(extra: dict[str, str], as_json: bool) -> None:
    argv = ["validate", "--json"] if as_json else ["validate"]
    done = SubprocessGateway().run(
        (sys.executable, "-c", STUB, "2", *argv), env=child_env(False, **extra), timeout=60
    )
    assert (done.returncode, done.stderr) == (12, b"")
    if as_json:
        assert json.loads(done.stdout.decode("ascii")) == {"a": "\u00e9\u00e9"}
    else:
        assert done.stdout == b"??\n"


@pytest.mark.parametrize("unbuffered", [True, False])
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_an_interrupt_while_the_result_is_written(flags: list[str], unbuffered: bool) -> None:
    child = SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-c", STUB, "2000000", "validate", *flags),
            env=child_env(unbuffered, PYTHONIOENCODING="utf-8"),
            new_session=True,
        )
    )
    assert child.stdout is not None and child.stderr is not None
    # The result is far larger than a pipe: once it has started, the child cannot finish.
    assert os.read(child.stdout.fileno(), 1)
    child.signal_group(signal.SIGINT)
    assert child.wait(timeout=60) == 1
    assert child.stderr.read() == b""


# --- VERIFYCTL_CONFIG (#78) ---


def test_the_variable_names_the_config(
    seen: list[argparse.Namespace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("{}\n")
    monkeypatch.setenv("VERIFYCTL_CONFIG", str(path))
    assert cli.main(["validate"]) == 0
    assert seen[0].config == str(path)


def test_the_flag_beats_the_variable(
    seen: list[argparse.Namespace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag, variable = tmp_path / "flag.yaml", tmp_path / "var.yaml"
    flag.write_text("{}\n")
    variable.write_text("{}\n")
    monkeypatch.setenv("VERIFYCTL_CONFIG", str(variable))
    assert cli.main(["--config", str(flag), "validate"]) == 0
    assert seen[0].config == str(flag)


def test_the_flag_beats_a_bad_variable(
    seen: list[argparse.Namespace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = tmp_path / "flag.yaml"
    flag.write_text("{}\n")
    monkeypatch.setenv("VERIFYCTL_CONFIG", "relative.yaml")  # not looked at: the flag decides
    assert cli.main(["validate", "--config", str(flag)]) == 0
    assert seen[0].config == str(flag)


def test_an_unset_variable_changes_nothing(
    seen: list[argparse.Namespace], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VERIFYCTL_CONFIG", raising=False)
    assert cli.main(["validate"]) == 0
    assert seen[0].config is None


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_every_command_validates_the_variable(
    command: str,
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # COMMANDS holds a complete, valid argv for each command, so the usage error can only come
    # from the variable.
    monkeypatch.setenv("VERIFYCTL_CONFIG", "secret-name.yaml")
    assert cli.main(["--json", *COMMANDS[command]]) == 2
    out = capsys.readouterr().out
    error = error_of(out)
    assert error["code"] == "usage" and "VERIFYCTL_CONFIG" in error["message"]
    assert "secret-name" not in out
    assert seen == []


@pytest.mark.parametrize("command", ["validate", "show-declaration", "last", "show-run", "schema"])
def test_commands_use_a_good_variable(
    command: str,
    seen: list[argparse.Namespace],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("{}\n")
    monkeypatch.setenv("VERIFYCTL_CONFIG", str(path))
    assert cli.main(COMMANDS[command]) == 0
    assert seen[0].config == str(path)


def test_version_with_a_bad_variable_is_a_usage_error(
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERIFYCTL_CONFIG", "relative.yaml")
    assert cli.main(["--json", "--version"]) == 2
    error = error_of(capsys.readouterr().out)
    assert error["code"] == "usage" and "VERIFYCTL_CONFIG" in error["message"]
    assert seen == []


def test_version_with_a_good_variable_prints_the_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("{}\n")
    monkeypatch.setenv("VERIFYCTL_CONFIG", str(path))
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"verifyctl {__version__}\n"


@pytest.mark.parametrize("kind", ["empty", "relative", "dot", "missing", "directory", "dangling"])
def test_a_bad_variable_is_a_usage_error_naming_the_variable_not_its_value(
    kind: str,
    seen: list[argparse.Namespace],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dangling = tmp_path / "dangling.yaml"
    dangling.symlink_to(tmp_path / "gone.yaml")
    value = {
        "empty": "",
        "relative": "secret-name.yaml",
        "dot": "./secret-name.yaml",
        "missing": str(tmp_path / "secret-name.yaml"),
        "directory": str(tmp_path),
        "dangling": str(dangling),
    }[kind]
    monkeypatch.setenv("VERIFYCTL_CONFIG", value)
    assert cli.main(["--json", "validate"]) == 2
    out = capsys.readouterr().out
    error = error_of(out)
    assert error["code"] == "usage" and "VERIFYCTL_CONFIG" in error["message"]
    assert "secret-name" not in out and str(tmp_path) not in out
    assert seen == []


def test_a_relative_variable_is_refused_even_if_the_file_exists_in_the_cwd(
    seen: list[argparse.Namespace],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "c.yaml").write_text("{}\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VERIFYCTL_CONFIG", "c.yaml")
    assert cli.main(["--json", "validate"]) == 2
    assert error_of(capsys.readouterr().out)["code"] == "usage"
    assert seen == []


def test_a_symlink_to_a_file_is_accepted_like_the_flag(
    seen: list[argparse.Namespace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, link = tmp_path / "real.yaml", tmp_path / "link.yaml"
    target.write_text("{}\n")
    link.symlink_to(target)
    monkeypatch.setenv("VERIFYCTL_CONFIG", str(link))
    assert cli.main(["validate"]) == 0
    assert seen[0].config == str(link)


@pytest.mark.parametrize("value", ["", "relative.yaml", "/nonexistent/x.yaml"])
@pytest.mark.parametrize("argv", [["--help"], ["validate", "--help"], ["run", "-h"]])
def test_help_still_exits_zero_with_a_bad_variable(
    argv: list[str],
    value: str,
    seen: list[argparse.Namespace],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERIFYCTL_CONFIG", value)
    assert cli.main(argv) == 0
    assert "usage" in capsys.readouterr().out.lower()
    assert seen == []


def test_no_other_variable_is_a_setting(
    seen: list[argparse.Namespace], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "VERIFYCTL_CONFIG_FILE",
        "VERIFYCTL_ENABLED",
        "VERIFYCTL_TREE",
        "VERIFYCTL_STATE",
        "VERIFYCTL_STEP_WRAPPER",
        "VERIFYCTL_DROP_ENV",
        "VERIFYCTL_RETENTION",
    ):
        monkeypatch.setenv(name, str(tmp_path / "nope"))
    assert cli.main(["validate"]) == 0
    assert seen[0].config is None and seen[0].tree is None
