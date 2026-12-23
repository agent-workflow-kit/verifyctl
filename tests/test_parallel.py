"""Parallel packages (interface.md, Parallel packages; #76): real processes, a few at a time.

The steps meet through files in a marks directory and give up after 30 seconds, so a run that
is not really parallel fails instead of hanging.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.proc_util import needs_proc, proc_stat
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
)
from verifyctl import cli, lock
from verifyctl.gateway import Child, ChildSpec, SubprocessGateway, step_alive

GIVE_UP = 300  # times 0.1 s


def waiting(marks: Path, *names: str) -> str:
    """Shell text: wait (at most 30 s) until every named mark exists, else exit 3."""
    tests = " ".join(f'[ ! -e "{marks}/{n}" ] &&' for n in names)
    return (
        f"i=0; while {tests} true; do i=$((i+1)); [ $i -gt {GIVE_UP} ] && exit 3; sleep 0.1; done"
        if names
        else "true"
    )


def step(name: str, script: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "run": ["sh", "-c", script], **extra}


def declaration(
    packages: dict[str, dict[str, Any]], *, parallel: bool = True, tier: str = "lite"
) -> str:
    """``packages`` maps a name to ``{"steps": [...], "depends_on": [...]}``."""
    body: dict[str, Any] = {"version": 1, "packages": {}}
    for name, spec in packages.items():
        body["packages"][name] = {
            "paths": [name],
            "depends_on": spec.get("depends_on", []),
            tier: spec["steps"],
        }
    if parallel:
        body["parallel_packages"] = True
    return json.dumps(body)


def go(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packages: dict[str, dict[str, Any]],
    *,
    parallel: bool = True,
    **config: Any,
) -> Path:
    repo = project(tmp_path, monkeypatch, declaration(packages, parallel=parallel), **config)
    touch(repo)  # a file no package owns selects every package
    return repo


def marks_dir(tmp_path: Path) -> Path:
    marks = tmp_path / "marks"
    marks.mkdir()
    return marks


def run_lite(
    capsys: pytest.CaptureFixture[str], *argv: str, code: int | None = 0
) -> dict[str, Any]:
    return verify(capsys, "run", "--tier", "lite", *argv, code=code)[0]


def by_name(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["name"]: s for s in document["steps"]}


# --- the two consents ---


def test_the_declaration_and_the_limit_must_both_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The packages overlap only if the declaration allows it and max_parallel is above 1. Each
    package waits for the other's mark: sequentially that is a give-up (exit 3, a failed step)."""
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"touch {marks}/a; {waiting(marks, 'b')}")]},
        "b": {"steps": [step("b", f"touch {marks}/b; {waiting(marks, 'a')}")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    document = run_lite(capsys)
    assert (document["result"], statuses(document)) == ("pass", ["pass", "pass"])
    assert document["concurrency"] == 2
    assert stored(document["run_id"])["concurrency"] == 2


def test_without_the_declaration_nothing_changes_whatever_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"echo a >> {marks}/order; sleep 0.3; echo a >> {marks}/order")]},
        "b": {"steps": [step("b", f"echo b >> {marks}/order")]},
    }
    go(tmp_path, monkeypatch, packages, parallel=False, max_parallel=8)
    document = run_lite(capsys)
    assert "concurrency" not in document
    assert "concurrency" not in stored(document["run_id"])
    assert (marks / "order").read_text() == "a\na\nb\n"


def test_an_opted_in_declaration_with_the_default_limit_runs_serially(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"echo a >> {marks}/order; sleep 0.3; echo a >> {marks}/order")]},
        "b": {"steps": [step("b", f"echo b >> {marks}/order")]},
    }
    go(tmp_path, monkeypatch, packages)  # no max_parallel: 1
    document = run_lite(capsys)
    assert document["concurrency"] == 1
    assert (marks / "order").read_text() == "a\na\nb\n"


def test_a_per_repo_limit_replaces_the_global_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    packages = {"a": {"steps": [step("a", "true")]}, "b": {"steps": [step("b", "true")]}}
    go(tmp_path, monkeypatch, packages, max_parallel=6)
    configure({ID: {"enabled": True, "max_parallel": 3}}, max_parallel=6)
    assert run_lite(capsys)["concurrency"] == 3
    configure({ID: {"enabled": True, "max_parallel": 1}}, max_parallel=6)
    assert run_lite(capsys)["concurrency"] == 1
    configure({ID: {"enabled": True}}, max_parallel=6)  # not set for the repository: global
    assert run_lite(capsys)["concurrency"] == 6


def test_the_limit_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    packages = {"a": {"steps": [step("a", "true")]}}
    go(tmp_path, monkeypatch, packages)
    for bad in (0, 17, -1, "2", 1.5, True, None):
        configure({ID: {"enabled": True}}, max_parallel=bad)
        assert cli.main(["--json", "run", "--tier", "lite"]) == 2
        configure({ID: {"enabled": True, "max_parallel": bad}})
        assert cli.main(["--json", "run", "--tier", "lite"]) == 2


# --- what runs at once ---


def test_independent_packages_overlap_and_the_result_is_in_the_serial_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``a`` ends last, ``c`` first; the result lists a, b, c and each log holds its own output."""
    marks = marks_dir(tmp_path)
    packages = {
        "a": {
            "steps": [
                step("a", f"touch {marks}/a; {waiting(marks, 'b', 'c', 'cdone')}; echo ours-a")
            ]
        },
        "b": {
            "steps": [step("b", f"touch {marks}/b; {waiting(marks, 'c', 'cdone')}; echo ours-b")]
        },
        "c": {
            "steps": [
                step(
                    "c",
                    f"touch {marks}/c; {waiting(marks, 'a', 'b')}; "
                    f"touch {marks}/cdone; echo ours-c",
                )
            ]
        },
    }
    go(tmp_path, monkeypatch, packages, max_parallel=3)
    document = run_lite(capsys)
    assert [s["name"] for s in document["steps"]] == ["a", "b", "c"]
    assert statuses(document) == ["pass"] * 3 and document["concurrency"] == 3
    assert document["packages"] == ["a", "b", "c"]
    for item in document["steps"]:
        text = Path(item["log"]).read_text()
        assert f"ours-{item['name']}" in text
        assert not any(f"ours-{other}" in text for other in "abc" if other != item["name"])
    assert [Path(s["log"]).name for s in document["steps"]][0].startswith("001-")


def test_at_most_max_parallel_packages_run_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    running = marks / "running"
    running.mkdir()
    script = (
        f"touch {running}/$$; n=$(ls {running} | wc -l); echo $n >> {marks}/counts; "
        f"sleep 0.4; rm {running}/$$"
    )
    packages = {name: {"steps": [step(name, script)]} for name in "abcd"}
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    document = run_lite(capsys)
    assert statuses(document) == ["pass"] * 4
    counts = [int(n) for n in (marks / "counts").read_text().split()]
    assert max(counts) == 2


def test_a_limit_above_the_package_count_and_a_single_package_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    packages = {"a": {"steps": [step("a", "true"), step("a2", "true")]}}
    go(tmp_path, monkeypatch, packages, max_parallel=16)
    document = run_lite(capsys)
    assert (document["result"], statuses(document)) == ("pass", ["pass", "pass"])
    assert document["concurrency"] == 16


def test_the_steps_of_a_package_stay_in_order_and_a_failure_does_not_skip_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {
            "steps": [
                step("one", f"echo 1 >> {marks}/a; sleep 0.2; exit 1"),
                step("two", f"echo 2 >> {marks}/a"),
            ]
        },
        "b": {"steps": [step("b", "true")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    document = run_lite(capsys, code=12)
    assert statuses(document) == ["fail", "pass", "pass"]
    assert (marks / "a").read_text() == "1\n2\n"


def test_a_dependent_starts_after_what_it_depends_on_ended_failed_or_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``b`` needs ``a`` (which fails), ``c`` needs ``b`` (so also ``a``, directly or not); ``d``
    is independent and runs beside ``a``."""
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"{waiting(marks, 'd')}; sleep 0.2; touch {marks}/a; exit 1")]},
        "b": {
            "depends_on": ["a"],
            "steps": [step("b", f"[ -e {marks}/a ] || exit 4; touch {marks}/b")],
        },
        "c": {
            "depends_on": ["b"],
            "steps": [step("c", f"[ -e {marks}/b ] || exit 5")],
        },
        "d": {"steps": [step("d", f"touch {marks}/d")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=4)
    document = run_lite(capsys, code=12)
    assert by_name(document)["a"]["exit_code"] == 1
    assert by_name(document)["b"]["status"] == "pass"  # ran although its dependency failed
    assert by_name(document)["c"]["status"] == "pass"
    assert by_name(document)["d"]["status"] == "pass"
    assert document["reason"] == "step_failed"


def test_a_dependency_cycle_runs_together_in_its_serial_order_beside_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {
            "depends_on": ["b"],
            "steps": [
                step("a", f"echo a >> {marks}/cycle; touch {marks}/a; {waiting(marks, 'c')}")
            ],
        },
        "b": {
            "depends_on": ["a"],
            "steps": [step("b", f"echo b >> {marks}/cycle; {waiting(marks, 'a')}")],
        },
        "c": {"steps": [step("c", f"touch {marks}/c; {waiting(marks, 'a')}")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=3)
    document = run_lite(capsys)
    assert statuses(document) == ["pass"] * 3
    assert (marks / "cycle").read_text() == "a\nb\n"  # one unit: a, then b, never at once


def test_an_unselected_dependency_is_no_constraint_and_repo_wide_steps_come_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    body = {
        "version": 1,
        "parallel_packages": True,
        "lite": [step("wide", f"sleep 0.3; echo wide >> {marks}/order")],
        "packages": {
            "a": {"paths": ["a"], "lite": [step("a", f"echo a >> {marks}/order")]},
            "b": {
                "paths": ["b"],
                "depends_on": ["a"],
                "lite": [step("b", f"echo b >> {marks}/order")],
            },
        },
    }
    repo = project(tmp_path, monkeypatch, json.dumps(body), max_parallel=4)
    (repo / "b").mkdir()
    (repo / "b" / "x").write_text("x")  # only b changes: a (which b needs) is not selected
    document = run_lite(capsys)
    assert statuses(document) == ["pass", "pass"]
    assert (marks / "order").read_text() == "wide\nb\n"


# --- failure and the result ---


def test_two_failing_steps_are_in_the_summary_and_decide_in_the_serial_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"{waiting(marks, 'b')}; echo boom-a; exit 1")]},
        "b": {"steps": [step("b", f"echo boom-b; touch {marks}/b; exit 2")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    document = run_lite(capsys, "--summary", "2000", code=12)
    assert statuses(document) == ["fail", "fail"]
    assert [s["name"] for s in document["steps"]] == ["a", "b"]
    failed = [f["name"] for f in document["summary"]["steps"]]
    assert failed == ["a", "b"]
    text = json.dumps(document["summary"])
    assert text.index("boom-a") < text.index("boom-b")

    # ``decide`` reports the same, as its own document
    for found in marks.iterdir():
        found.unlink()
    capsys.readouterr()
    assert cli.main(["decide", "--tier", "lite"]) == 0
    decided = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/decide", decided)
    assert decided["decision"] == "block"
    assert [f["name"] for f in decided["summary"]["steps"]] == ["a", "b"]


def test_a_failing_step_stops_nothing_and_a_timeout_is_per_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", "exit 1")]},
        "b": {"steps": [step("b", "sleep 30", timeout="1s")]},
        "c": {"steps": [step("c", "sleep 1.5; touch " + str(marks / "c"))]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=3, kill_grace="1s")
    document = run_lite(capsys, code=12)
    assert statuses(document) == ["fail", "timeout", "pass"]
    assert (marks / "c").exists()


def test_the_record_during_the_run_shows_a_step_that_has_not_ended_as_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"touch {marks}/a; {waiting(marks, 'go')}")]},
        "b": {"steps": [step("b", "true")]},
    }
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2)
    child = start_run(repo)
    wait_for(marks / "a")
    # b has ended: the record is written after it; a is running and shows as not_run
    deadline = time.monotonic() + 30
    while True:
        (run_dir,) = record_dirs(ID)
        record = json.loads((run_dir / "record.json").read_text())
        if [s["status"] for s in record["steps"]] == ["not_run", "pass"]:
            break
        assert time.monotonic() < deadline, record["steps"]
        time.sleep(0.05)
    assert record["result"] == "fail" and record["reason"] == "incomplete"
    assert record["finished"] is None and record["concurrency"] == 2
    (marks / "go").write_text("")
    code, document = finish(child)
    assert code == 0 and document["result"] == "pass"


# --- hooks, labels, changed files, wrapper ---


def test_hooks_run_once_around_all_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"echo a >> {marks}/order; sleep 0.3")]},
        "b": {"steps": [step("b", f"echo b >> {marks}/order; sleep 0.3")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    pre = ["/bin/sh", "-c", f"echo pre >> {marks}/order"]
    post = ["/bin/sh", "-c", f"echo post >> {marks}/order"]
    configure({ID: {"enabled": True, "hooks": {"pre_run": pre, "post_run": post}}}, max_parallel=2)
    document = run_lite(capsys)
    lines = (marks / "order").read_text().split()
    assert lines[0] == "pre" and lines[-1] == "post" and sorted(lines[1:-1]) == ["a", "b"]
    assert document["hooks"]["pre_run"]["status"] == "pass"
    assert document["hooks"]["post_run"]["status"] == "pass"


def test_labels_changed_files_and_the_step_wrapper_work_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    script = f'cat "$VERIFYCTL_CHANGED_FILES" > {marks}/changed-$VERIFYCTL_PACKAGE'
    packages = {
        "a": {"steps": [step("a", script)]},
        "b": {"steps": [step("b", script)]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    configure({ID: {"enabled": True, "step_wrapper": ["/usr/bin/env"]}}, max_parallel=2)
    document = run_lite(capsys, "--label", "ci=yes")
    assert statuses(document) == ["pass", "pass"]
    assert document["labels"] == {"ci": "yes"} and document["declaration"]["wrapped"] is True
    assert (marks / "changed-a").read_bytes() == (marks / "changed-b").read_bytes() != b""
    assert stored(document["run_id"])["labels"] == {"ci": "yes"}


def test_two_steps_that_write_the_same_file_are_not_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Independence is the repository's to promise (``parallel_packages``): nothing serialises
    or detects two packages that write one file."""
    marks = marks_dir(tmp_path)
    packages = {
        "a": {
            "steps": [
                step("a", f"touch {marks}/a; {waiting(marks, 'b')}; echo a >> {marks}/shared")
            ]
        },
        "b": {
            "steps": [
                step("b", f"touch {marks}/b; {waiting(marks, 'a')}; echo b >> {marks}/shared")
            ]
        },
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    document = run_lite(capsys)
    assert statuses(document) == ["pass", "pass"]
    assert sorted((marks / "shared").read_text().split()) == ["a", "b"]


def test_a_step_that_forks_is_cleaned_up_beside_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"(sleep 30 & echo $! > {marks}/pid); exit 0")]},
        "b": {"steps": [step("b", "sleep 0.5")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2, kill_grace="1s")
    document = run_lite(capsys)
    assert statuses(document) == ["pass", "pass"]
    pid = int((marks / "pid").read_text())
    deadline = time.monotonic() + 10
    while (found := proc_stat(pid)) is not None and found[0] != "Z":  # a zombie is dead
        assert time.monotonic() < deadline, "the forked child was left behind"
        time.sleep(0.1)


# --- signals, the deadline and cleanup, with a verifyctl that is a real process ---


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


def start_run(cwd: Path, *argv: str) -> Child:
    return SubprocessGateway().start(
        ChildSpec(
            (sys.executable, "-m", "verifyctl", "--json", "run", "--tier", "lite", *argv),
            env=os.environ,
            cwd=str(cwd),
            new_session=True,
        )
    )


def finish(child: Child) -> tuple[int, dict[str, Any]]:
    assert child.stdout is not None
    code = child.wait(60)
    return code, json.loads(child.stdout.read())


def sleepers(marks: Path, count: int, *, deaf: bool = False) -> dict[str, dict[str, Any]]:
    """``count`` independent packages whose step announces its pid and then sleeps."""
    trap = 'trap "" TERM; ' if deaf else ""
    return {
        f"p{n}": {
            "steps": [
                step(
                    f"s{n}",
                    f"{trap}echo $$ > {marks}/pid{n}; touch {marks}/up{n}; sleep 60",
                    timeout="120s",
                )
            ]
        }
        for n in range(count)
    }


@needs_proc
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_stops_every_running_step_and_starts_no_more(
    signum: signal.Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = marks_dir(tmp_path)
    repo = go(tmp_path, monkeypatch, sleepers(marks, 3), max_parallel=2, kill_grace="1s")
    child = start_run(repo)
    wait_for(marks / "up0")
    wait_for(marks / "up1")
    pids = [int((marks / f"pid{n}").read_text()) for n in (0, 1)]
    os.kill(child.pid, signum)
    code, document = finish(child)
    assert code == 12 and (document["result"], document["reason"]) == ("fail", "interrupted")
    assert statuses(document) == ["interrupted", "interrupted", "not_run"]
    assert not (marks / "up2").exists()
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert stored(document["run_id"])["reason"] == "interrupted"


@needs_proc
def test_steps_that_ignore_sigterm_are_killed_after_the_grace_all_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = marks_dir(tmp_path)
    repo = go(tmp_path, monkeypatch, sleepers(marks, 3, deaf=True), max_parallel=3, kill_grace="1s")
    child = start_run(repo)
    for n in range(3):
        wait_for(marks / f"up{n}")
    pids = [int((marks / f"pid{n}").read_text()) for n in range(3)]
    began = time.monotonic()
    os.kill(child.pid, signal.SIGTERM)
    code, document = finish(child)
    took = time.monotonic() - began
    assert statuses(document) == ["interrupted"] * 3 and code == 12
    assert took < 20  # one grace for all of them, not one each plus the rest
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@needs_proc
def test_a_deadline_stops_every_running_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = marks_dir(tmp_path)
    repo = go(tmp_path, monkeypatch, sleepers(marks, 3), max_parallel=2, kill_grace="1s")
    child = start_run(repo, "--deadline", "4s")
    code, document = finish(child)
    assert code == 12 and document["reason"] == "deadline"
    assert statuses(document) == ["interrupted", "interrupted", "not_run"]


@needs_proc
def test_a_failing_package_beside_a_running_one_leaves_the_other_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"touch {marks}/a; exit 1")]},
        "b": {"steps": [step("b", f"{waiting(marks, 'a')}; sleep 1; touch {marks}/b-done")]},
    }
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2)
    code, document = finish(start_run(repo))
    assert code == 12 and statuses(document) == ["fail", "pass"]
    assert (marks / "b-done").exists()


# --- the lock file ---


@needs_proc
def test_the_lock_file_of_a_parallel_run_has_one_line_per_running_step_and_is_busy_for_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"touch {marks}/a; {waiting(marks, 'go')}")]},
        "b": {"steps": [step("b", f"touch {marks}/b; {waiting(marks, 'go')}")]},
    }
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2)
    child = start_run(repo)
    wait_for(marks / "a")
    wait_for(marks / "b")
    (lock_file,) = (state_root() / "locks").iterdir()
    deadline = time.monotonic() + 30
    while len(entries := lock.parse_entries(lock_file.read_bytes())) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    data = lock_file.read_bytes()
    assert data.endswith(b"\n") and data.count(b"\n") == 2
    sessions = sorted(e.session_id for e in entries)

    document, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0", code=20)
    assert document["error"]["reason"] == "busy"
    holder = document["error"]["details"]["holder"]
    assert holder["session_id"] == sessions[0] and holder["session_ids"] == sessions
    assert holder["run_id"] == entries[0].run_id

    (marks / "go").write_text("")
    code, result = finish(child)
    assert code == 0 and result["result"] == "pass"
    assert lock_file.read_bytes() == b""  # nothing runs: emptied


@needs_proc
def test_a_sequential_run_keeps_the_single_entry_form_of_the_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Not opted in, or opted in with the limit 1: the exact form of 1.x, one entry, no newline."""
    marks = marks_dir(tmp_path)
    script = f"cat {state_root()}/locks/* > {marks}/lock"
    packages = {"a": {"steps": [step("a", script)]}, "b": {"steps": [step("b", "true")]}}
    go(tmp_path, monkeypatch, packages, parallel=False, max_parallel=4)
    run_lite(capsys)
    text = (marks / "lock").read_bytes()
    assert text.startswith(b"{") and b"\n" not in text and json.loads(text)["session_id"] > 1
    configure({ID: {"enabled": True}}, max_parallel=1)
    (tmp_path / "shop" / ".verifyctl.yaml").write_text(declaration(packages), encoding="utf-8")
    run_lite(capsys)
    assert b"\n" not in (marks / "lock").read_bytes()


@needs_proc
def test_a_killed_parallel_run_leaves_every_running_step_to_refuse_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    hold = f'trap "" TERM; echo up > {marks}/$NAME; while [ ! -e {marks}/go ]; do sleep 0.1; done'
    packages = {
        "a": {"steps": [step("a", hold.replace("$NAME", "a"), timeout="120s")]},
        "b": {"steps": [step("b", hold.replace("$NAME", "b"), timeout="120s")]},
    }
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2, kill_grace="1s")
    child = start_run(repo)
    wait_for(marks / "a")
    wait_for(marks / "b")
    (lock_file,) = (state_root() / "locks").iterdir()
    deadline = time.monotonic() + 30
    while len(entries := lock.parse_entries(lock_file.read_bytes())) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    child.kill()  # SIGKILL of verifyctl only: the steps ignore the SIGTERM they are sent
    child.wait(30)
    time.sleep(0.3)
    assert all(step_alive(e.session_id, e.start_time) for e in entries)

    document, _ = verify(capsys, "run", "--tier", "lite", "--wait", "0", code=20)
    assert document["error"]["reason"] == "stale_step"
    holder = document["error"]["details"]["holder"]
    assert holder["session_ids"] == sorted(e.session_id for e in entries)
    assert holder["session_id"] == holder["session_ids"][0]
    assert all(step_alive(e.session_id, e.start_time) for e in entries)  # never signalled

    (marks / "go").write_text("")
    deadline = time.monotonic() + 30
    while any(step_alive(e.session_id, e.start_time) for e in entries):
        assert time.monotonic() < deadline
        time.sleep(0.1)
    verify(capsys, "run", "--tier", "lite", "--wait", "0")  # gone: entries are discarded


def test_show_run_has_concurrency_only_for_a_run_that_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    packages = {"a": {"steps": [step("a", "true")]}, "b": {"steps": [step("b", "true")]}}
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    opted = run_lite(capsys)
    configure({ID: {"enabled": True}}, max_parallel=2)
    (tmp_path / "shop" / ".verifyctl.yaml").write_text(
        declaration(packages, parallel=False), encoding="utf-8"
    )
    plain = run_lite(capsys)
    shown: dict[str, dict[str, Any]] = {}
    for name, document in (("opted", opted), ("plain", plain)):
        capsys.readouterr()
        assert cli.main(["--json", "show-run", document["run_id"]]) == 0
        shown[name] = json.loads(capsys.readouterr().out)
    assert shown["opted"]["concurrency"] == 2
    assert "concurrency" not in shown["plain"]
    assert [s["name"] for s in shown["opted"]["steps"]] == ["a", "b"]


def test_show_declaration_and_validate_know_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    packages = {"a": {"steps": [step("a", "true")]}}
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    capsys.readouterr()
    assert cli.main(["--json", "show-declaration"]) == 0
    shown = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/show-declaration", shown)
    assert shown["declaration"]["parallel_packages"] is True
    assert cli.main(["--json", "validate"]) == 0
    schema_util.assert_valid("cli/validate", json.loads(capsys.readouterr().out))
    (tmp_path / "shop" / ".verifyctl.yaml").write_text(
        declaration(packages, parallel=False), encoding="utf-8"
    )
    assert cli.main(["--json", "show-declaration"]) == 0
    assert "parallel_packages" not in json.loads(capsys.readouterr().out)["declaration"]


def test_a_pre_run_hook_that_fails_starts_no_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"touch {marks}/a")]},
        "b": {"steps": [step("b", f"touch {marks}/b")]},
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    hooks = {"pre_run": ["/bin/sh", "-c", "exit 3"]}
    configure({ID: {"enabled": True, "hooks": hooks}}, max_parallel=2)
    document = run_lite(capsys, code=12)
    assert (document["reason"], statuses(document)) == ("hook_failed", ["not_run", "not_run"])
    assert document["concurrency"] == 2 and not list(marks.iterdir())


class _Mixed:
    """Real git, scripted steps: ``run`` goes to the real gateway, ``start`` to the fake."""

    def __init__(self, fake: Any) -> None:
        self._fake, self._real = fake, SubprocessGateway()

    def run(self, *args: Any, **kwargs: Any) -> Any:
        return self._real.run(*args, **kwargs)

    def start(self, spec: Any) -> Any:
        return self._fake.start(spec)


def test_a_step_that_could_not_be_stopped_starts_no_more_and_keeps_its_lock_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.fake_gateway import FakeGateway, FakeResult
    from verifyctl import run as run_module

    stuck = FakeResult(leftovers=True, stopped_by=())

    def script(spec: Any) -> FakeResult:
        return stuck if "stuck" in spec.argv[-1] else FakeResult()

    fake = FakeGateway(script)
    monkeypatch.setattr(run_module, "SubprocessGateway", lambda: _Mixed(fake))
    packages = {
        "a": {"steps": [step("a", "true  # stuck")]},
        "b": {"steps": [step("b", "true")]},
        "c": {"depends_on": ["a"], "steps": [step("c", "true")]},  # waits for a, which is stuck
    }
    go(tmp_path, monkeypatch, packages, max_parallel=2)
    document = run_lite(capsys, code=12)
    assert statuses(document) == ["error", "pass", "not_run"]
    assert by_name(document)["a"]["cause"] == "not_stopped"
    assert len(fake.children) == 2  # c never started
    (lock_file,) = (state_root() / "locks").iterdir()
    left = lock.parse_entries(lock_file.read_bytes())
    assert [e.session_id for e in left] == [fake.children[0].pid]  # b's entry ended, a's stays


# --- the deadline while some steps have ended (Scheduler._last) ---


@needs_proc
def test_the_deadline_stays_armed_while_a_sibling_ends_and_another_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = marks_dir(tmp_path)
    packages = {
        "a": {"steps": [step("a", f"touch {marks}/a")]},
        "b": {"steps": [step("b", f"touch {marks}/up; sleep 60", timeout="120s")]},
    }
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2, kill_grace="1s")
    code, document = finish(start_run(repo, "--deadline", "3s"))
    assert (marks / "a").exists()
    assert statuses(document) == ["pass", "interrupted"]
    assert code == 12 and document["reason"] == "deadline"


@needs_proc
def test_the_deadline_stays_armed_while_a_dependent_waits_for_the_last_running_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages = {
        "a": {"steps": [step("a", "true")]},
        "b": {"steps": [step("b", "sleep 60", timeout="120s")], "depends_on": ["a"]},
    }
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2, kill_grace="1s")
    code, document = finish(start_run(repo, "--deadline", "3s"))
    assert statuses(document) == ["pass", "interrupted"]
    assert code == 12 and document["reason"] == "deadline"


@needs_proc
def test_a_deadline_that_expires_while_the_last_step_is_cleaned_up_counts_for_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The step exits at once and leaves a process that ignores SIGTERM: clean-up takes the whole
    # 3 s grace, and the 1 s deadline expires in the middle of it.
    script = '(trap "" TERM; sleep 30) & exit 0'
    packages = {"a": {"steps": [step("a", script)]}}
    repo = go(tmp_path, monkeypatch, packages, max_parallel=2, kill_grace="3s")
    code, document = finish(start_run(repo, "--deadline", "1s"))
    assert statuses(document) == ["pass"]
    assert code == 0 and document["result"] == "pass" and document["reason"] is None
