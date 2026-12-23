"""``verifyctl run`` as a real process that is signalled while a step runs."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from tests import schema_util
from tests.run_util import ID, project, record_dirs, statuses, touch, without_empty_labels
from verifyctl.gateway import ChildSpec, SubprocessGateway

TEXT = """\
version: 1
lite:
  - {{name: first, run: [sh, -c, 'echo done > {marks}/first.txt']}}
  - {{name: sleeper, run: [sh, -c, 'echo up > {marks}/up.txt; sleep 30'], timeout: 60s}}
  - {{name: last, run: [sh, -c, 'echo ran > {marks}/last.txt']}}
"""


def wait_for(path: Path) -> None:
    deadline = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.05)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_a_signal_during_a_step_stops_it_skips_the_rest_and_records_interrupted(
    signum: signal.Signals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    repo = project(tmp_path, monkeypatch, TEXT.format(marks=marks), kill_grace="1s")
    touch(repo)
    out = tmp_path / "result.json"
    child = SubprocessGateway().start(
        ChildSpec(
            (
                sys.executable,
                "-m",
                "verifyctl",
                "--json",
                "run",
                "--tier",
                "lite",
                "--output",
                str(out),
            ),
            env=os.environ,
            cwd=str(repo),
            new_session=True,
        )
    )
    assert child.stdout is not None and child.stderr is not None
    wait_for(marks / "up.txt")
    child.signal_group(signum)
    assert child.wait(timeout=60) == 12
    document = json.loads(child.stdout.read())
    schema_util.assert_valid("cli/run", document)
    assert (document["result"], document["reason"]) == ("fail", "interrupted")
    assert statuses(document) == ["pass", "interrupted", "not_run"]
    assert document["scope"]["coverage"] == "partial"
    assert (marks / "first.txt").exists() and not (marks / "last.txt").exists()
    assert json.loads(out.read_text()) == document
    (directory,) = record_dirs(ID)
    record = json.loads((directory / "record.json").read_text())
    assert record == without_empty_labels(document) and record["finished"] is not None
    assert child.stderr.read() == b""
