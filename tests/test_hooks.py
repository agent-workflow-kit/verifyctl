"""Hooks (issue #72): ``repos.<id>.hooks`` and ``repo_defaults.hooks`` of the user config run a
command before the first step and after the last. Real repositories, real processes."""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.run_util import (
    ID,
    configure,
    project,
    record_dirs,
    state_root,
    statuses,
    touch,
    verify,
    without_empty_labels,
)
from verifyctl import config as config_module
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import ChildSpec, SubprocessGateway, step_alive
from verifyctl.runner import Step, StepCause, StepProcess, StepResult, StepRunner, StepStatus

STEP = "version: 1\nlite: [{name: build, run: [sh, -c, 'echo ran >> steps.txt; echo step-out']}]\n"
FAILING = "version: 1\nlite: [{name: build, run: [sh, -c, 'echo bad; exit 3']}]\n"


def script(directory: Path, name: str, body: str) -> str:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def hooked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declaration: str = STEP,
    *,
    pre: str | None = None,
    post: str | None = None,
    entry: dict[str, Any] | None = None,
    **config: Any,
) -> Path:
    """A project whose entry has ``pre`` and ``post`` as shell bodies of hook scripts."""
    repo = project(tmp_path, monkeypatch, declaration)
    hooks: dict[str, Any] = {}
    if pre is not None:
        hooks["pre_run"] = [script(tmp_path, "pre.sh", pre)]
    if post is not None:
        hooks["post_run"] = [script(tmp_path, "post.sh", post)]
    configure({ID: {"enabled": True, "hooks": hooks, **(entry or {})}}, **config)
    touch(repo)
    return repo


def run(capsys: pytest.CaptureFixture[str], *extra: str, code: int | None = 0) -> Any:
    return verify(capsys, "run", "--tier", "lite", *extra, code=code)


def printed(document: dict[str, Any]) -> dict[str, Any]:
    """The stored form of a printed result (``verify`` adds ``_exit``)."""
    return without_empty_labels({k: v for k, v in document.items() if k != "_exit"})


def only_record() -> dict[str, Any]:
    (directory,) = record_dirs(ID)
    return json.loads((directory / "record.json").read_text())


# --- config ---


def load(text: dict[str, Any], base: Path) -> config_module.Config:
    path = base / "c.yaml"
    path.write_text(json.dumps(text), encoding="utf-8")
    return config_module.load_config(str(path))


def test_hooks_come_from_user_config_with_a_timeout(tmp_path: Path) -> None:
    document = {
        "hook_timeout": "5s",
        "repos": {ID: {"hooks": {"pre_run": ["/bin/a", "x"], "post_run": ["/bin/b"]}}},
    }
    schema_util.assert_valid("config", document)
    loaded = load(document, tmp_path)
    assert loaded.hook_timeout == 5.0
    assert loaded.hooks_for(ID).pre_run == ["/bin/a", "x"]
    assert loaded.hooks_for(ID).post_run == ["/bin/b"]
    assert config_module.Config().hook_timeout == 60.0
    assert config_module.Config().hooks_for(ID).pre_run is None


def test_a_default_hook_applies_per_key_and_can_be_replaced_not_removed(tmp_path: Path) -> None:
    other = "github.com/example/other"
    document = {
        "repo_defaults": {"hooks": {"pre_run": ["/bin/default-pre"], "post_run": ["/bin/d-post"]}},
        "repos": {
            ID: {"hooks": {"pre_run": ["/bin/own-pre"]}},
            other: {"hooks": {}},
        },
    }
    schema_util.assert_valid("config", document)
    loaded = load(document, tmp_path)
    assert loaded.hooks_for(ID).pre_run == ["/bin/own-pre"]
    assert loaded.hooks_for(ID).post_run == ["/bin/d-post"]  # the default, per key
    assert loaded.hooks_for(other).pre_run == ["/bin/default-pre"]  # {} removes nothing
    assert loaded.hooks_for(None).pre_run == ["/bin/default-pre"]
    assert loaded.hooks_for("github.com/example/unknown").post_run == ["/bin/d-post"]


BAD = [
    pytest.param([], id="empty"),
    pytest.param(["hook"], id="relative"),
    pytest.param(["./hook"], id="dot-relative"),
    pytest.param(["-rf"], id="leading-dash"),
    pytest.param([""], id="empty-first"),
    pytest.param(["/bin/h\u0000x"], id="nul"),
    pytest.param(["/bin/h", "a\u0000b"], id="nul-later"),
    pytest.param(["/bin/h", 1], id="not-a-string"),
    pytest.param(["/bin/h"] + ["x"] * 64, id="65-entries"),
    pytest.param("/bin/h", id="a-string"),
    pytest.param(None, id="null"),
]


@pytest.mark.parametrize("value", BAD)
@pytest.mark.parametrize("where", ["entry", "defaults"])
def test_a_bad_hook_is_refused_by_loader_and_schema(value: Any, where: str, tmp_path: Path) -> None:
    hooks = {"pre_run": value}
    document = (
        {"repos": {ID: {"hooks": hooks}}}
        if where == "entry"
        else {"repo_defaults": {"hooks": hooks}}
    )
    assert schema_util.errors("config", document)
    with pytest.raises(VerifyctlError) as caught:
        load(document, tmp_path)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert "hooks" in str(caught.value)


@pytest.mark.parametrize("document", [{"hooks": {"later": ["/bin/h"]}}, {"hooks": ["/bin/h"]}])
def test_an_unknown_hook_key_or_a_list_is_refused(document: Any, tmp_path: Path) -> None:
    with pytest.raises(VerifyctlError):
        load({"repos": {ID: document}}, tmp_path)


@pytest.mark.parametrize("value", ["0s", "-1s", "soon", 0])
def test_a_bad_hook_timeout_is_refused(value: Any, tmp_path: Path) -> None:
    assert schema_util.errors("config", {"hook_timeout": value})
    with pytest.raises(VerifyctlError):
        load({"hook_timeout": value}, tmp_path)


def test_a_committed_declaration_cannot_set_a_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "ran"
    text = f"version: 1\nhooks: {{pre_run: [/bin/touch, {marker}]}}\nlite: [{{run: [true]}}]\n"
    project(tmp_path, monkeypatch, text)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all", code=None)
    assert document["error"]["code"] == "invalid_declaration"
    assert not marker.exists()


def test_a_user_config_declaration_cannot_set_a_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declaration = {"version": 1, "hooks": {"pre_run": ["/bin/true"]}, "lite": [{"run": ["true"]}]}
    with pytest.raises(VerifyctlError) as caught:
        load({"repos": {ID: {"declaration": declaration}}}, tmp_path)
    assert caught.value.code is ErrorCode.INVALID_CONFIG


# --- a run with hooks ---


def test_a_run_without_hooks_has_null_hooks_and_a_record_without_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, STEP)
    touch(Path.cwd())
    document, _ = run(capsys)
    assert document["hooks"] == {"pre_run": None, "post_run": None}
    assert "hooks" not in only_record()


def test_both_hooks_run_around_the_steps_and_are_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    order = tmp_path / "order.txt"
    repo = hooked(
        tmp_path,
        monkeypatch,
        pre=f'echo pre >> {order}; echo "pre-says-$VERIFYCTL_HOOK"',
        post=f'echo post >> {order}; echo "post-says-$VERIFYCTL_RESULT"',
    )
    document, err = run(capsys)
    assert document["result"] == "pass" and err == ""
    hooks = document["hooks"]
    assert hooks["pre_run"]["status"] == "pass" and hooks["post_run"]["status"] == "pass"
    assert set(hooks["pre_run"]) == {
        "status",
        "exit_code",
        "signal",
        "duration_s",
        "log",
        "truncated",
        "cause",
    }  # no package, name or argv
    assert order.read_text().split() == ["pre", "post"]
    assert (repo / "steps.txt").read_text() == "ran\n"
    # the record holds the same, post_run included
    assert only_record() == printed(document)
    (directory,) = record_dirs(ID)
    assert "pre-says-pre_run" in (directory / "hook-pre_run.log").read_text()
    assert "post-says-pass" in (directory / "hook-post_run.log").read_text()
    assert hooks["pre_run"]["log"].endswith("hook-pre_run.log")


def test_a_hook_gets_the_root_as_its_directory_no_stdin_and_a_fixed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("VERIFYCTL_PACKAGE", "inherited")
    monkeypatch.setenv("VERIFYCTL_ANYTHING", "inherited")
    body = (
        f"pwd > {tmp_path}/pwd.$VERIFYCTL_HOOK; env | sort > {tmp_path}/env.$VERIFYCTL_HOOK;"
        f" cat > {tmp_path}/stdin.$VERIFYCTL_HOOK < /dev/stdin"
    )
    repo = hooked(tmp_path, monkeypatch, pre=body, post=body)
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    monkeypatch.setenv("KEEP_ME", "kept")
    document, _ = run(capsys)
    for name in ("pre_run", "post_run"):
        assert (tmp_path / f"pwd.{name}").read_text() == "/\n"
        assert (tmp_path / f"stdin.{name}").read_text() == ""
        env = dict(
            line.split("=", 1) for line in (tmp_path / f"env.{name}").read_text().splitlines()
        )
        assert env["VERIFYCTL_HOOK"] == name
        assert env["VERIFYCTL_RUN_ID"] == document["run_id"]
        assert env["VERIFYCTL_TIER"] == "lite"
        assert env["VERIFYCTL_TREE"] == str(repo.resolve())
        assert env["VERIFYCTL_BASE"] == document["base"]["merge_base"]
        assert env["VERIFYCTL_REPO"] == ID
        assert env["KEEP_ME"] == "kept"
        assert "GIT_DIR" not in env
        for gone in ("VERIFYCTL_PACKAGE", "VERIFYCTL_ANYTHING", "VERIFYCTL_PACKAGES"):
            assert gone not in env
        assert "VERIFYCTL_CHANGED_FILES" not in env
        assert ("VERIFYCTL_RESULT" in env) == (name == "post_run")
    post = dict(line.split("=", 1) for line in (tmp_path / "env.post_run").read_text().splitlines())
    assert (post["VERIFYCTL_RESULT"], post["VERIFYCTL_REASON"]) == ("pass", "")


def test_the_config_variable_and_drop_env_are_withheld_from_a_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GLOBAL_SECRET", "g")
    monkeypatch.setenv("REPO_SECRET", "r")
    monkeypatch.setenv(
        "VERIFYCTL_CONFIG", str(Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml")
    )
    hooked(
        tmp_path,
        monkeypatch,
        pre=f"env | sort > {tmp_path}/env.txt",
        entry={"extra_drop_env": ["REPO_SECRET"]},
        drop_env=["GLOBAL_SECRET"],
    )
    run(capsys)
    names = [line.split("=")[0] for line in (tmp_path / "env.txt").read_text().splitlines()]
    assert "GLOBAL_SECRET" not in names and "REPO_SECRET" not in names
    assert "VERIFYCTL_CONFIG" not in names


def test_a_hook_is_not_run_through_the_step_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapper = script(tmp_path, "wrap.sh", f'echo wrapped >> {tmp_path}/wrapped.txt\nexec "$@"\n')
    hooked(tmp_path, monkeypatch, pre="true", post="true", entry={"step_wrapper": [wrapper]})
    run(capsys)
    # one line: the step. Neither hook went through it.
    assert (tmp_path / "wrapped.txt").read_text() == "wrapped\n"


def test_the_hook_log_is_masked_cleaned_and_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "s3cr3t-token-value")
    hooked(
        tmp_path,
        monkeypatch,
        pre='echo "token=$GITHUB_TOKEN"; printf "\\033[31mred\\033[0m\\n"',
        post="head -c 4000000 /dev/zero | tr '\\0' x; echo; echo \"$GITHUB_TOKEN\"",
        entry={},
        log_max_bytes=2048,
    )
    document, _ = run(capsys)
    (directory,) = record_dirs(ID)
    pre = (directory / "hook-pre_run.log").read_text()
    assert "s3cr3t" not in pre and "\x1b" not in pre and "red" in pre
    post = document["hooks"]["post_run"]
    assert post["truncated"] is True
    big = (directory / "hook-post_run.log").read_bytes()
    assert len(big) < 4096 and b"s3cr3t" not in big
    assert "s3cr3t" not in json.dumps(document)


# --- when a hook does not pass ---


def test_a_failing_pre_run_is_hook_failed_and_no_step_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = hooked(
        tmp_path,
        monkeypatch,
        pre="echo nope; exit 7",
        post=f'echo "$VERIFYCTL_REASON" > {tmp_path}/reason.txt',
    )
    document, err = run(capsys, code=12)
    assert (document["result"], document["reason"]) == ("fail", "hook_failed")
    # a warning like the one of a post_run: no log text, no argv
    assert (
        f"hook pre_run did not pass: fail (exit 7); see show-run {document['run_id']}"
        " --log hook:pre_run"
    ) in err
    assert "nope" not in err and "pre.sh" not in err
    assert statuses(document) == ["not_run"]
    assert not (repo / "steps.txt").exists()
    assert document["hooks"]["pre_run"]["status"] == "fail"
    assert document["hooks"]["pre_run"]["exit_code"] == 7
    assert document["scope"]["coverage"] == "partial"
    assert only_record() == printed(document)
    # judgment call: post_run still runs, and says why
    assert (tmp_path / "reason.txt").read_text() == "hook_failed\n"
    assert document["hooks"]["post_run"]["status"] == "pass"


def test_a_pre_run_that_cannot_start_is_hook_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, STEP)
    configure({ID: {"enabled": True, "hooks": {"pre_run": [str(tmp_path / "missing")]}}})
    touch(repo)
    document, err = run(capsys, code=12)
    assert document["reason"] == "hook_failed"
    assert document["hooks"]["pre_run"]["status"] == "error"
    assert document["hooks"]["pre_run"]["cause"] == "not_started"
    assert "hook pre_run" in err


def test_a_pre_run_that_times_out_is_hook_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, pre="sleep 30", hook_timeout="1s", kill_grace="1s")
    document, _ = run(capsys, code=12)
    assert document["reason"] == "hook_failed"
    assert document["hooks"]["pre_run"]["status"] == "timeout"
    assert document["hooks"]["pre_run"]["duration_s"] < 10


def test_a_pre_run_that_ignores_sigterm_is_killed_after_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(
        tmp_path,
        monkeypatch,
        pre="trap '' TERM; while :; do sleep 1; done",
        hook_timeout="1s",
        kill_grace="1s",
    )
    document, _ = run(capsys, code=12)
    assert document["hooks"]["pre_run"]["status"] == "timeout"
    assert document["hooks"]["pre_run"]["duration_s"] < 15  # the harness fails a survivor


def test_a_hook_that_forks_has_what_it_left_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, pre="sleep 300 & echo $! > " + str(tmp_path / "pid"))
    document, _ = run(capsys)
    # the session is emptied when the hook ends; the harness fails a test that leaves one
    assert document["hooks"]["pre_run"]["status"] == "pass"
    pid = int((tmp_path / "pid").read_text())
    time.sleep(0.2)
    assert not Path(f"/proc/{pid}").exists() or "Z" in Path(f"/proc/{pid}/stat").read_text()


def test_a_failing_post_run_changes_nothing_of_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, post="echo broken; exit 9")
    document, err = run(capsys, code=0)
    assert (document["result"], document["reason"]) == ("pass", None)
    assert document["hooks"]["post_run"]["status"] == "fail"
    assert document["hooks"]["post_run"]["exit_code"] == 9
    assert "post_run" in err
    assert only_record() == printed(document)


def test_a_post_run_cannot_turn_a_failure_into_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, FAILING, post="exit 0")
    document, _ = run(capsys, code=12)
    assert (document["result"], document["reason"]) == ("fail", "step_failed")
    assert document["hooks"]["post_run"]["status"] == "pass"
    assert only_record()["result"] == "fail"


def test_a_post_run_that_times_out_or_hangs_is_bounded_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(
        tmp_path,
        monkeypatch,
        post="trap '' TERM; sleep 30",
        hook_timeout="1s",
        kill_grace="1s",
    )
    document, _ = run(capsys, code=0)
    assert document["result"] == "pass"
    assert document["hooks"]["post_run"]["status"] == "timeout"


def test_post_run_starts_after_everything_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.json"
    log = state_root() / "log.jsonl"
    body = (
        f'cp "{state_root()}"/runs/*/"$VERIFYCTL_RUN_ID"/record.json {tmp_path}/seen.json; '
        f"cp {out} {tmp_path}/seen-out.json; cp {log} {tmp_path}/seen-log.jsonl"
    )
    hooked(tmp_path, monkeypatch, post=body)
    document, _ = run(capsys, "--output", str(out))
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["result"] == "pass" and seen["finished"] is not None
    assert seen["hooks"]["post_run"]["status"] == "not_run"
    seen_out = json.loads((tmp_path / "seen-out.json").read_text())
    assert seen_out == seen | {"labels": {}}  # the first --output and the first record agree
    assert document["run_id"] in (tmp_path / "seen-log.jsonl").read_text()
    # afterwards both were rewritten once, and differ only in hooks.post_run
    final = json.loads(out.read_text())
    assert final == {k: v for k, v in document.items() if k != "_exit"}
    assert final == only_record() | {"labels": {}}
    assert final["hooks"]["post_run"]["status"] == "pass"
    assert {k: v for k, v in final.items() if k != "hooks"} == {
        k: v for k, v in seen_out.items() if k != "hooks"
    } | {"labels": {}}


def test_post_run_does_not_run_where_no_step_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = tmp_path / "marks"
    body = f"echo x >> {marks}"
    repo = hooked(tmp_path, monkeypatch, pre=body, post=body)
    # a dry run
    document, _ = run(capsys, "--dry-run")
    assert not marks.exists() and document["time_bound"]["hooks_s"] > 0
    # no changed files: nothing selected
    (repo / "change.txt").unlink()
    document, _ = run(capsys, code=22)
    assert document["reason"] == "no_changes" and not marks.exists()
    assert not record_dirs(ID)


def test_a_tree_that_is_not_declared_runs_no_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = tmp_path / "marks"
    repo = project(tmp_path, monkeypatch, None, enabled=True)
    body = script(tmp_path, "h.sh", f"echo x >> {marks}\n")
    configure({ID: {"enabled": True, "hooks": {"pre_run": [body], "post_run": [body]}}})
    touch(repo)
    document, _ = run(capsys, "--scope", "all", code=10)
    assert document["result"] == "not_declared" and not marks.exists()


def test_the_dry_run_bound_counts_each_configured_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, pre="true", post="true", hook_timeout="10s", kill_grace="4s")
    document, _ = run(capsys, "--dry-run")
    bound = document["time_bound"]
    assert bound["hooks_s"] == 2 * (10 + 4 + 7)
    assert (
        bound["total_s"]
        == bound["steps_s"] + bound["stop_s"] + bound["hooks_s"] + bound["lock_wait_s"]
    )


def test_the_log_of_a_hook_is_read_with_show_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, pre="echo from-the-pre-hook")
    document, _ = run(capsys)
    capsys.readouterr()
    from verifyctl import cli

    assert cli.main(["--json", "show-run", document["run_id"], "--log", "hook:pre_run"]) == 0
    shown = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/show-run-log", shown)
    assert "from-the-pre-hook" in shown["tail"]
    assert shown["position"] is None and shown["name"] == "pre_run"
    # no such hook, or a step that is not named so: not_found / usage
    assert cli.main(["--json", "show-run", document["run_id"], "--log", "hook:post_run"]) == 10
    assert cli.main(["--json", "show-run", document["run_id"], "--log", "hook:bogus"]) == 2
    capsys.readouterr()


def test_a_record_without_hooks_reads_as_two_nulls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl.recordschema import RunResult

    project(tmp_path, monkeypatch, STEP)
    touch(Path.cwd())
    document, _ = run(capsys)
    stored = only_record()
    assert "hooks" not in stored
    model = RunResult.model_validate(stored)
    assert model.hooks.pre_run is None and model.hooks.post_run is None
    assert model.model_dump(mode="json")["hooks"] == document["hooks"]


# --- decide ---


def test_decide_allows_unverified_and_uncounted_after_a_failed_pre_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import cli

    hooked(tmp_path, monkeypatch, pre="exit 1")
    capsys.readouterr()
    assert cli.main(["decide", "--tier", "lite"]) == 0
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/decide", document)
    assert document["code"] == "hook_failed"
    assert document["decision"] == "allow" and document["verified"] is False
    assert document["attempt"] is None
    assert "hooks" not in document


def test_decide_runs_post_run_and_its_failure_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from verifyctl import cli

    hooked(tmp_path, monkeypatch, post=f"echo done > {tmp_path}/post.txt; exit 4")
    capsys.readouterr()
    assert cli.main(["decide", "--tier", "lite"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["code"] == "pass" and document["verified"] is True
    assert (tmp_path / "post.txt").exists()
    assert only_record()["hooks"]["post_run"]["exit_code"] == 4


# --- the lock, a deadline and a signal ---


def test_the_hook_runs_under_the_tree_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, STEP)
    nested = tmp_path / "nested.py"
    nested.write_text(
        "import json, subprocess, sys\n"
        f"p = subprocess.run([sys.executable, '-m', 'verifyctl', '--json', '--tree', {str(repo)!r},"
        " 'run', '--tier', 'lite', '--wait', '0'], capture_output=True, text=True)\n"
        f"open({str(tmp_path / 'nested.json')!r}, 'w').write(p.stdout)\n",
        encoding="utf-8",
    )
    configure({ID: {"enabled": True, "hooks": {"pre_run": [sys.executable, str(nested)]}}})
    touch(repo)
    run(capsys)
    nested_result = json.loads((tmp_path / "nested.json").read_text())
    assert nested_result["error"]["reason"] == "busy"


def test_a_deadline_stops_a_running_pre_run_and_skips_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = tmp_path / "marks"
    repo = hooked(tmp_path, monkeypatch, pre="sleep 60", post=f"echo x > {marks}", kill_grace="1s")
    document, _ = run(capsys, "--deadline", "1s", code=12)
    assert (document["result"], document["reason"]) == ("fail", "deadline")
    assert document["hooks"]["pre_run"]["status"] == "interrupted"
    assert document["hooks"]["post_run"]["status"] == "not_run"
    assert statuses(document) == ["not_run"] and not marks.exists()
    assert not (repo / "steps.txt").exists()


def test_a_deadline_during_post_run_stops_it_and_keeps_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, post="sleep 60", kill_grace="1s")
    began = time.monotonic()
    document, _ = run(capsys, "--deadline", "3s", code=0)
    assert document["result"] == "pass"
    assert document["hooks"]["post_run"]["status"] == "interrupted"
    assert time.monotonic() - began < 30


def test_a_signal_during_post_run_stops_the_hook_and_changes_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = tmp_path / "up"
    repo = hooked(tmp_path, monkeypatch, post=f"echo up > {up}; sleep 60", kill_grace="1s")
    out = tmp_path / "out.json"
    child = SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-m", "verifyctl", "--json", "run", "--tier", "lite")
            + ("--output", str(out)),
            env=os.environ,
            cwd=str(repo),
            new_session=True,
        )
    )
    assert child.stdout is not None
    deadline = time.monotonic() + 30
    while not up.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    child.signal_group(signal.SIGTERM)
    assert child.wait(timeout=60) == 0
    document = json.loads(child.stdout.read())
    schema_util.assert_valid("cli/run", document)
    assert document["result"] == "pass"
    assert document["hooks"]["post_run"]["status"] == "interrupted"
    assert json.loads(out.read_text()) == document
    assert only_record()["hooks"]["post_run"]["status"] == "interrupted"


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


def start_run(repo: Path, *extra: str) -> Any:
    return SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-m", "verifyctl", "--json", "run", "--tier", "lite", *extra),
            env=os.environ,
            cwd=str(repo),
            new_session=True,
        )
    )


def test_a_signal_during_pre_run_is_an_interruption_and_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up, marks = tmp_path / "up", tmp_path / "marks"
    repo = hooked(
        tmp_path, monkeypatch, pre=f"echo up > {up}; sleep 60", post=f"echo x > {marks}",
        kill_grace="1s",
    )  # fmt: skip
    child = start_run(repo)
    assert child.stdout is not None
    wait_for(up)
    child.signal_group(signal.SIGTERM)
    assert child.wait(timeout=60) == 12
    document = json.loads(child.stdout.read())
    assert document["error"]["code"] == "interrupted"
    assert child.stderr is not None
    assert "did not pass" not in child.stderr.read().decode()  # an interruption, not a failure
    assert not marks.exists()  # post_run is skipped on an interruption
    assert not (repo / "steps.txt").exists()
    record = only_record()
    assert (record["result"], record["reason"]) == ("fail", "interrupted")
    assert record["hooks"]["pre_run"]["status"] == "interrupted"


def stuck_hooks(monkeypatch: pytest.MonkeyPatch, called: list[str]) -> None:
    real = StepRunner.run

    def run_stuck(self: StepRunner, step: Step, context: object, **kw: Any) -> StepResult:
        called.append(step.name)
        if not step.name.startswith("hook:"):
            return real(self, step, context, **kw)  # type: ignore[arg-type]
        kw["observer"].started(StepProcess(4242, 7, "boot"))
        return StepResult(
            StepStatus.ERROR,
            error="processes of the step could not be stopped",
            left_behind=True,
            cause=StepCause.NOT_STOPPED,
        )

    monkeypatch.setattr(StepRunner, "run", run_stuck)


def test_a_pre_run_that_leaves_a_process_is_hook_failed_keeps_its_lock_entry_and_no_post_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = tmp_path / "marks"
    repo = hooked(tmp_path, monkeypatch, pre="true", post=f"echo x > {marks}")
    called: list[str] = []
    stuck_hooks(monkeypatch, called)
    document, err = run(capsys, code=12)
    assert called == ["hook:pre_run"]
    assert "processes of the step could not be stopped" in err
    assert "did not pass" not in err  # the left-behind warning already says it
    assert (document["result"], document["reason"]) == ("fail", "hook_failed")
    assert document["hooks"]["pre_run"]["cause"] == "not_stopped"
    assert document["hooks"]["post_run"]["status"] == "not_run"
    assert not marks.exists() and not (repo / "steps.txt").exists()
    (file,) = (state_root() / "locks").iterdir()
    assert json.loads(file.read_bytes())["session_id"] == 4242  # for the next run to find


def test_a_post_run_that_leaves_a_process_is_a_warning_and_keeps_its_lock_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hooked(tmp_path, monkeypatch, post="true")
    stuck_hooks(monkeypatch, [])
    document, err = run(capsys, code=0)
    assert document["result"] == "pass"
    assert document["hooks"]["post_run"]["cause"] == "not_stopped"
    assert "post_run" in err
    (file,) = (state_root() / "locks").iterdir()
    assert json.loads(file.read_bytes())["session_id"] == 4242


def test_an_output_that_cannot_be_rewritten_after_post_run_is_a_warning_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "out"
    directory.mkdir()
    out = directory / "out.json"
    hooked(tmp_path, monkeypatch, post=f"chmod 500 {directory}")
    try:
        document, err = run(capsys, "--output", str(out), code=0)
        assert document["hooks"]["post_run"]["status"] == "pass"
        assert "--output could not be updated" in err
        first = json.loads(out.read_text())
        assert first["result"] == "pass"  # the first complete file stays
        assert first["hooks"]["post_run"]["status"] == "not_run"
    finally:
        directory.chmod(0o700)


def test_a_run_killed_during_a_hook_leaves_it_for_the_next_run_to_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    up, go = tmp_path / "up", tmp_path / "go"
    repo = hooked(
        tmp_path,
        monkeypatch,
        pre=f'trap "" TERM; echo up > {up}; while [ ! -e {go} ]; do sleep 0.1; done',
        kill_grace="1s",
    )
    first = start_run(repo)
    wait_for(up)
    (lock_file,) = (state_root() / "locks").iterdir()
    entry = json.loads(lock_file.read_bytes())
    assert step_alive(entry["session_id"], entry["start_time"])
    first.kill()  # SIGKILL of verifyctl only: the hook ignores the SIGTERM it is sent
    first.wait(30)
    time.sleep(0.3)
    try:
        document, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0", code=20)
        assert document["error"]["reason"] == "stale_step"
        assert document["error"]["details"]["holder"]["alive"] is True
        assert step_alive(entry["session_id"], entry["start_time"])  # never signalled
    finally:
        go.write_text("")
        deadline = time.monotonic() + 30
        while step_alive(entry["session_id"], entry["start_time"]):
            assert time.monotonic() < deadline
            time.sleep(0.1)
