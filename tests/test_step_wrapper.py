"""The step wrapper (issue #58): ``repos.<id>.step_wrapper`` is put in front of every step.

The runner tests use real wrapper scripts and real processes; the rest go through the command
line on real repositories.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.proc_util import Tracker, needs_proc, needs_subreaper, needs_waitid
from tests.run_util import ID, configure, project, record_dirs, state_root, verify
from tests.test_runner import ANNOUNCE, GRACE, SLEEPER, Output, context, py
from verifyctl import cli, declaration
from verifyctl import config as config_module
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import ChildSpec, SubprocessGateway, SystemClock, boot_id
from verifyctl.runner import (
    Interrupts,
    Step,
    StepCause,
    StepProcess,
    StepResult,
    StepRunner,
    StepStatus,
)

PASSES = "version: 1\nlite: [{run: [sh, -c, 'echo ran']}]\n"


def script(directory: Path, name: str, body: str) -> str:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


# the wrapper takes `--` first, then the command: what a real one does
EXEC = 'shift\nexec "$@"\n'
CHILD = 'shift\n"$@"\nexit $?\n'
DEAF = "trap '' TERM\n" + CHILD
MARK = 'echo wrapped >&2\nshift\nexec "$@"\n'


# --- config ---


def load(text: str, base: Path) -> Any:
    path = base / "c.yaml"
    path.write_text(text, encoding="utf-8")
    return config_module.load_config(str(path))


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    return tmp_path


def test_a_wrapper_is_read_from_user_config(cfg: Path) -> None:
    text = f"repos:\n  {ID}:\n    step_wrapper: [/usr/local/bin/confine, --no-network, --]\n"
    loaded = load(text, cfg)
    assert loaded.repo(ID).step_wrapper == ["/usr/local/bin/confine", "--no-network", "--"]
    schema_util.assert_valid(
        "config", {"repos": {ID: {"step_wrapper": ["/usr/local/bin/confine", "--"]}}}
    )


def test_no_wrapper_is_the_default(cfg: Path) -> None:
    assert load(f"repos:\n  {ID}: {{enabled: true}}\n", cfg).repo(ID).step_wrapper is None
    assert config_module.Config().repo(None).step_wrapper is None


BAD = [
    pytest.param([], id="empty"),
    pytest.param(["confine", "--"], id="relative"),
    pytest.param(["./confine"], id="dot-relative"),
    pytest.param([""], id="empty-first"),
    pytest.param(["/bin/confine\u0000x"], id="nul"),
    pytest.param(["/bin/confine", "a\u0000b"], id="nul-later"),
    pytest.param(["/bin/confine", 1], id="not-a-string"),
    pytest.param(["/bin/confine", None], id="null-entry"),
    pytest.param("/bin/confine", id="a-string"),
    pytest.param(["/bin/c"] + ["x"] * 64, id="65-entries"),
    pytest.param(None, id="null"),
]


@pytest.mark.parametrize("value", BAD)
def test_a_bad_wrapper_is_refused_by_loader_and_schema(value: Any, cfg: Path) -> None:
    document = {"repos": {ID: {"step_wrapper": value}}}
    assert schema_util.errors("config", document)
    with pytest.raises(VerifyctlError) as caught:
        load(json.dumps(document), cfg)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert "step_wrapper" in str(caught.value)


def test_64_entries_are_allowed(cfg: Path) -> None:
    value = ["/bin/c"] + ["x"] * 63
    schema_util.assert_valid("config", {"repos": {ID: {"step_wrapper": value}}})
    load(json.dumps({"repos": {ID: {"step_wrapper": value}}}), cfg)


def test_a_wrapper_is_replaced_not_merged_by_a_drop_in(cfg: Path) -> None:
    (cfg / "config.d").mkdir()
    (cfg / "config.d" / "a.yaml").write_text(
        f"repos:\n  {ID}:\n    step_wrapper: [/bin/b]\n", encoding="utf-8"
    )
    loaded = load(f"repos:\n  {ID}:\n    step_wrapper: [/bin/a, --]\n", cfg)
    assert loaded.repo(ID).step_wrapper == ["/bin/b"]


# --- a committed declaration has no such key ---


def test_a_committed_declaration_cannot_set_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "version: 1\nstep_wrapper: [/bin/true]\nlite: [{run: [sh, -c, 'echo hi']}]\n"
    project(tmp_path, monkeypatch, text)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all", code=None)
    assert document["error"]["code"] == "invalid_declaration"


def test_a_user_config_declaration_cannot_set_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path, monkeypatch, None)
    configure(
        {
            ID: {
                "enabled": True,
                "declaration": {
                    "version": 1,
                    "step_wrapper": ["/bin/true"],
                    "lite": [{"run": ["true"]}],
                },
            }
        }
    )
    with pytest.raises(VerifyctlError) as caught:
        config_module.load_config(None)
    assert caught.value.code is ErrorCode.INVALID_CONFIG


# --- the run[0] rule ---


@pytest.mark.parametrize("first", ["-c", "--", "-", "--help"])
def test_a_step_that_starts_with_a_dash_is_invalid_when_a_wrapper_is_set(
    first: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wrapper = script(tmp_path, "w", EXEC)
    project(tmp_path, monkeypatch, f"version: 1\nlite: [{{run: ['{first}', x]}}]\n")
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all", code=None)
    assert document["error"]["code"] == "invalid_declaration"
    assert "run" in document["error"]["message"]
    assert record_dirs() == []


def test_a_dash_in_a_package_step_is_found_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", EXEC)
    text = (
        "version: 1\npackages:\n  core:\n    paths: [core]\n"
        "    lite: [{run: ['-x']}]\nlite: [{run: [sh, -c, true]}]\n"
    )
    project(tmp_path, monkeypatch, text, files={"core/a": "1"})
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    document, _ = verify(capsys, "validate", code=None)
    assert document["error"]["code"] == "invalid_declaration"


def test_a_dash_is_fine_without_a_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Only a setup that sets the new key is affected; the command here does not exist.
    project(tmp_path, monkeypatch, "version: 1\nlite: [{run: ['-x']}]\n")
    capsys.readouterr()
    assert cli.main(["--json", "validate"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True


# --- the digest ---


def loaded_digest(root: Path, wrapper: list[str] | None) -> str | None:
    repos: dict[str, Any] = {ID: {"enabled": True}}
    if wrapper is not None:
        repos[ID]["step_wrapper"] = wrapper
    configure(repos)
    config = config_module.load_config(None)
    return declaration.digest(declaration.load(str(root), config, ID), config, ID)


def test_the_digest_without_a_wrapper_is_the_one_it_always_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = project(tmp_path, monkeypatch, PASSES)
    # The digest main computes for this declaration with no wrapper (unchanged since 1.2.0):
    # a change here means an existing record stopped matching.
    assert loaded_digest(repo, None) == (
        "sha256:8e7e309a03de2f4d734cf69c3e9f47da839efa5a8045770caae9b03b9f72993c"
    )


def test_a_wrapper_changes_the_digest_and_each_part_of_it_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = project(tmp_path, monkeypatch, PASSES)
    plain = loaded_digest(repo, None)
    one = loaded_digest(repo, ["/bin/c", "--"])
    assert one != plain
    assert loaded_digest(repo, ["/bin/c", "--"]) == one  # stable
    assert loaded_digest(repo, ["/bin/c", "-n", "--"]) != one
    assert loaded_digest(repo, ["/bin/d", "--"]) != one
    assert loaded_digest(repo, ["/bin/c", "--", "x"]) != one


def test_the_digest_form_version_is_unchanged() -> None:
    assert declaration._DIGEST_VERSION == 1


# --- run: wrapped, argv, output ---


def run(capsys: pytest.CaptureFixture[str], *extra: str, code: int | None = 0) -> dict[str, Any]:
    return verify(capsys, "run", "--tier", "lite", "--scope", "all", *extra, code=code)[0]


@pytest.mark.parametrize("wrapped", [False, True])
def test_wrapped_says_whether_a_wrapper_applied(
    wrapped: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wrapper = script(tmp_path, "w", MARK)
    project(tmp_path, monkeypatch, PASSES)
    repo: dict[str, Any] = {"enabled": True}
    if wrapped:
        repo["step_wrapper"] = [wrapper, "--"]
    configure({ID: repo})
    document = run(capsys)
    assert document["declaration"]["wrapped"] is wrapped
    assert document["steps"][0]["argv"] == ["sh", "-c", "echo ran"]  # without the wrapper
    assert Path(document["steps"][0]["log"]).read_text() == (
        "wrapped\nran\n" if wrapped else "ran\n"
    )
    stored = (record_dirs()[0] / "record.json").read_text(encoding="utf-8")
    assert f'"wrapped":{"true" if wrapped else "false"}' in stored.replace(" ", "")


def test_wrapped_is_false_when_nothing_is_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    configure({ID: {"enabled": True, "step_wrapper": ["/bin/true"]}})
    document = run(capsys, code=10)
    assert document["reason"] == "no_declaration"
    assert document["declaration"]["wrapped"] is False


def test_a_wrapper_applies_to_a_user_config_declaration_and_every_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", MARK)
    project(tmp_path, monkeypatch, None)
    declared = {"version": 1, "full": [{"run": ["sh", "-c", "echo hi"]}]}
    configure({ID: {"enabled": True, "declaration": declared, "step_wrapper": [wrapper, "--"]}})
    document, _ = verify(capsys, "run", "--tier", "full", "--scope", "all")
    assert document["declaration"]["source"] == "user_config"
    assert document["declaration"]["wrapped"] is True
    assert Path(document["steps"][0]["log"]).read_text() == "wrapped\nhi\n"


def test_a_dry_run_shows_the_wrapped_flag_and_the_digest_a_run_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", EXEC)
    project(tmp_path, monkeypatch, PASSES)
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    dry = run(capsys, "--dry-run")
    real = run(capsys)
    assert dry["declaration"]["wrapped"] is True
    assert dry["declaration"]["digest"] == real["declaration"]["digest"]


def test_a_wrapper_makes_last_see_another_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", EXEC)
    project(tmp_path, monkeypatch, PASSES)
    run(capsys)
    capsys.readouterr()
    assert cli.main(["--json", "last", "--tier", "lite"]) == 0
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    capsys.readouterr()
    assert cli.main(["--json", "last", "--tier", "lite"]) != 0  # the pass is of another one


def test_last_prints_wrapped_of_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", EXEC)
    project(tmp_path, monkeypatch, PASSES)
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    run(capsys)
    capsys.readouterr()
    assert cli.main(["--json", "last", "--tier", "lite"]) == 0
    found = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/last", found)
    assert found["declaration"]["wrapped"] is True


def test_a_wrapper_that_exits_non_zero_makes_the_step_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", "echo refused\nexit 7\n")
    project(tmp_path, monkeypatch, PASSES)
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    document = run(capsys, code=12)
    step = document["steps"][0]
    assert (step["status"], step["exit_code"], step["cause"]) == ("fail", 7, None)


def test_a_command_the_wrapper_cannot_start_is_a_fail_not_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "w", EXEC)
    project(tmp_path, monkeypatch, "version: 1\nlite: [{run: [no-such-command-here]}]\n")
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    document = run(capsys, code=12)
    step = document["steps"][0]
    assert step["status"] == "fail" and step["exit_code"] == 127 and step["cause"] is None


@pytest.mark.parametrize(
    "wrapper",
    ["/no/such/dir/wrapper", "/etc/hostname"],  # missing; not executable
)
def test_a_wrapper_verifyctl_cannot_start_is_error_not_started(
    wrapper: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project(tmp_path, monkeypatch, PASSES)
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    document = run(capsys, code=None)
    step = document["steps"][0]
    assert (step["status"], step["cause"]) == ("error", "not_started")


def test_the_wrapper_is_never_looked_up_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A planted file of the wrapper's name in the tree is not what runs: the path is absolute.
    project(tmp_path, monkeypatch, PASSES, files={"w": "x"})
    configure({ID: {"enabled": True, "step_wrapper": ["/no/such/w", "--"]}})
    document = run(capsys, code=None)
    assert document["steps"][0]["cause"] == "not_started"


def test_the_wrapper_gets_the_step_environment_and_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(
        tmp_path, "w", 'echo "W $VERIFYCTL_TIER $VERIFYCTL_TREE $(pwd)"\nshift\nexec "$@"\n'
    )
    text = "version: 1\nlite: [{run: [sh, -c, 'echo step'], dir: sub}]\n"
    repo = project(tmp_path, monkeypatch, text, files={"sub/f": "1"})
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    document = run(capsys)
    top = os.path.realpath(repo)
    log = Path(document["steps"][0]["log"]).read_text()
    assert log == f"W lite {top} {top}/sub\nstep\n"


# --- the runner: real processes ---


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    return path


@pytest.fixture
def output(tracker: Tracker) -> Output:
    return Output(tracker)


@pytest.fixture
def interrupts() -> Iterator[Interrupts]:
    with Interrupts() as found:
        yield found


def wrapped_runner(interrupts: Interrupts, wrapper: list[str]) -> StepRunner:
    return StepRunner(
        SubprocessGateway(),
        SystemClock(),
        interrupts,
        env=dict(os.environ),
        kill_grace=GRACE,
        wrapper=tuple(wrapper),
    )


def step(argv: tuple[str, ...], timeout: float = 60) -> Step:
    return Step(name="s", argv=argv, timeout_s=timeout)


@needs_proc
@needs_waitid
def test_the_command_runs_after_the_wrapper_and_its_status_is_the_steps(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    wrapper = script(tree.parent, "w", 'echo "args: $#"\n' + EXEC)
    runner = wrapped_runner(interrupts, [wrapper, "--"])
    result = runner.run(step(py("raise SystemExit(5)")), context(tree), output)
    assert (result.status, result.exit_code) == (StepStatus.FAIL, 5)
    assert b"args: 5" in bytes(output.data)  # --, the interpreter, -S, -c, the code


@needs_proc
@needs_waitid
@pytest.mark.parametrize("wrapper_body", [EXEC, CHILD], ids=["exec", "child"])
def test_a_timeout_stops_the_whole_session_through_the_wrapper(
    wrapper_body: str, tree: Path, interrupts: Interrupts, output: Output
) -> None:
    wrapper = script(tree.parent, "w", wrapper_body)
    code = ANNOUNCE + f"spawn({SLEEPER!r})\nannounce()\ntime.sleep(60)\n"
    runner = wrapped_runner(interrupts, [wrapper, "--"])
    result = runner.run(step(py(code), timeout=2), context(tree), output)
    assert (result.status, result.signal) == (StepStatus.TIMEOUT, signal.SIGTERM)
    assert result.cause is None
    assert len(output.procs) == 2 and output.running() == []


@needs_proc
@needs_waitid
def test_a_wrapper_that_ignores_sigterm_is_killed_after_the_grace_with_its_tree(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    wrapper = script(tree.parent, "w", DEAF)
    code = ANNOUNCE + (
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"spawn({SLEEPER!r})\nannounce()\ntime.sleep(60)\n"
    )
    began = time.monotonic()
    result = wrapped_runner(interrupts, [wrapper, "--"]).run(
        step(py(code), timeout=2), context(tree), output
    )
    assert (result.status, result.signal) == (StepStatus.TIMEOUT, signal.SIGKILL)
    assert 2 + GRACE <= time.monotonic() - began < 30
    assert output.running() == []


@needs_proc
@needs_waitid
def test_sigterm_to_the_run_stops_a_wrapped_step(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    wrapper = script(tree.parent, "w", CHILD)
    code = ANNOUNCE + f"spawn({SLEEPER!r})\nannounce()\ntime.sleep(60)\n"
    output.on("proc", 2, lambda: os.kill(os.getpid(), signal.SIGTERM))
    result = wrapped_runner(interrupts, [wrapper, "--"]).run(step(py(code)), context(tree), output)
    assert result.status is StepStatus.INTERRUPTED
    assert output.running() == []


@needs_proc
@needs_waitid
@needs_subreaper
def test_a_background_process_left_by_a_wrapped_step_is_stopped(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    wrapper = script(tree.parent, "w", EXEC)
    code = ANNOUNCE + f"spawn({SLEEPER!r})\nannounce()\n"
    result = wrapped_runner(interrupts, [wrapper, "--"]).run(step(py(code)), context(tree), output)
    assert result.status is StepStatus.PASS
    assert len(output.procs) == 2 and output.running() == []


@needs_proc
@needs_waitid
def test_a_wrapper_that_cannot_be_executed_is_not_started(
    tree: Path, interrupts: Interrupts, output: Output
) -> None:
    result = wrapped_runner(interrupts, ["/no/such/wrapper", "--"]).run(
        step(("true",)), context(tree), output
    )
    assert (result.status, result.cause) == (StepStatus.ERROR, StepCause.NOT_STARTED)


@needs_proc
def test_a_wrapped_step_that_could_not_be_stopped_makes_the_next_run_stale_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stale-step criterion is the same with a wrapper: the entry names the session of the
    step and nothing of the wrapper (its pid is that of the session leader, as without one).

    StepRunner.run is stubbed on purpose, because a real NOT_STOPPED cannot be provoked. The test
    pins the lock-entry shape and the stale_step refusal with a wrapper configured; the real
    wrapped-run session recording is covered by the other real-process wrapper tests in this file.
    """
    repo = project(tmp_path, monkeypatch, PASSES)
    wrapper = script(tmp_path, "w", EXEC)
    configure({ID: {"enabled": True, "step_wrapper": [wrapper, "--"]}})
    (repo / "new.txt").write_text("x", encoding="utf-8")
    started: list[Any] = []

    def stuck(self: StepRunner, step: Step, context: object, **kw: Any) -> StepResult:
        # what a wrapped step that cannot be stopped leaves: a live session whose leader
        # ignores SIGTERM
        child = SubprocessGateway().start(
            ChildSpec(
                (wrapper, "--", "sh", "-c", "trap '' TERM; sleep 60"),
                env=os.environ,
                cwd=str(repo),
                new_session=True,
            )
        )
        started.append(child)
        kw["observer"].started(StepProcess(child.pid, child.start_time(), boot_id()))
        return StepResult(
            StepStatus.ERROR,
            error="processes of the step could not be stopped",
            left_behind=True,
            cause=StepCause.NOT_STOPPED,
        )

    monkeypatch.setattr(StepRunner, "run", stuck)
    try:
        document, _ = verify(capsys, "run", "--tier", "lite", code=12)
        (child,) = started
        assert [s["cause"] for s in document["steps"]] == ["not_stopped"]
        (file,) = (state_root() / "locks").iterdir()
        entry = json.loads(file.read_bytes())
        assert set(entry) == {"run_id", "session_id", "start_time", "boot_id"}
        assert entry["session_id"] == child.pid
        again, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0", code=20)
        assert again["error"]["reason"] == "stale_step"
        assert again["error"]["details"]["holder"]["session_id"] == child.pid
        assert again["error"]["details"]["holder"]["alive"] is True
    finally:
        for left in started:
            left.signal_group(signal.SIGKILL)
            left.wait(30)
