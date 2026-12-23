"""The runnable examples of docs/hooks.md, docs/policy-feed.md and docs/declaration-skeletons.md.

Every example the three documents show is run here against the real command line, in a scratch
repository, under the private HOME and git config of ``isolated_env``.
"""

from __future__ import annotations

import importlib
import io
import json
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from tests import schema_util
from tests.git_util import commit_all
from tests.run_util import ID, configure, project
from verifyctl import cli

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
VERIFYCTL = str(Path(sys.executable).parent / "verifyctl")

LITE_NEEDS_OK = (
    "version: 1\n"
    "lite:\n  - name: needs-ok\n"
    "    run: [sh, -c, 'test -f ok.txt || { echo missing ok.txt; exit 1; }']\n"
    "full:\n  - name: full-needs-ok\n    run: [sh, -c, 'test -f ok.txt']\n    timeout: 5m\n"
)


def load(monkeypatch: pytest.MonkeyPatch, directory: str, name: str) -> ModuleType:
    monkeypatch.syspath_prepend(str(EXAMPLES / directory))
    sys.modules.pop("hook_common", None)
    return importlib.import_module(name)


def payload(cwd: Path, **extra: Any) -> io.StringIO:
    return io.StringIO(
        json.dumps({"session_id": "s-1", "cwd": str(cwd), "stop_hook_active": False, **extra})
    )


def decide_doc(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["decide", *argv]) == 0
    doc = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/decide", doc)
    return doc


# --- skeletons (#61) -------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["uv-pytest", "pnpm-vitest", "make"])
def test_each_skeleton_validates_and_plans_both_tiers(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (EXAMPLES / "skeletons" / f"{name}.verifyctl.yaml").read_text(encoding="utf-8")
    assert "review before use" in text.lower()
    schema_util.assert_valid("declaration", yaml.safe_load(text))
    project(tmp_path, monkeypatch, text)
    capsys.readouterr()
    assert cli.main(["--json", "validate"]) == 0
    schema_util.assert_valid("cli/validate", json.loads(capsys.readouterr().out))
    for tier in ("lite", "full"):
        assert cli.main(["--json", "run", "--tier", tier, "--scope", "all", "--dry-run"]) == 0
        plan = json.loads(capsys.readouterr().out)
        schema_util.assert_valid("cli/run-dry-run", plan)
        assert plan["steps"], tier


def test_a_skeleton_alone_enables_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = (EXAMPLES / "skeletons" / "make.verifyctl.yaml").read_text(encoding="utf-8")
    project(tmp_path, monkeypatch, text, enabled=False)
    capsys.readouterr()
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all"]) == 10
    assert json.loads(capsys.readouterr().out)["reason"] == "not_enabled"


# --- hooks cookbook (#62) --------------------------------------------------------------------


def test_the_hooks_config_example_matches_the_config_schema() -> None:
    document = yaml.safe_load((EXAMPLES / "hooks" / "config.yaml").read_text(encoding="utf-8"))
    schema_util.assert_valid("config", document)


def test_the_stand_in_payload_is_what_the_scripts_read(monkeypatch: pytest.MonkeyPatch) -> None:
    common = load(monkeypatch, "hooks", "hook_common")
    stand_in = (EXAMPLES / "hooks" / "stop-payload.json").read_text(encoding="utf-8")
    parsed = common.read_payload(io.StringIO(stand_in))
    assert set(parsed) >= {"session_id", "cwd", "stop_hook_active"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        "{}",
        '{"schema_version": 1, "error": {"code": "internal", "message": "x"}}',
        '{"schema_version": 2, "decision": "block", "verified": false}',
        '{"schema_version": true, "decision": "allow", "verified": true}',
        '{"schema_version": 1, "decision": "maybe", "verified": true}',
        '{"schema_version": 1, "decision": "allow", "verified": "yes"}',
    ],
)
def test_anything_but_a_decide_document_of_this_major_is_no_decision(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load(monkeypatch, "hooks", "hook_common").parse_decision(text) is None


def test_the_worker_hook_blocks_until_the_check_passes_and_never_blocks_forever(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK)
    base = commit_all(repo)
    (repo / "work.txt").write_text("a change\n", encoding="utf-8")
    worker = load(monkeypatch, "hooks", "worker_stop")
    out_dir = tmp_path / "out"
    args = ["--base", base, "--verifyctl", VERIFYCTL, "--output-dir", str(out_dir)]

    capsys.readouterr()
    assert worker.main(args, payload(repo)) == 0
    first = capsys.readouterr()
    answer = json.loads(first.out)
    assert answer["decision"] == "block"
    assert "attempt 1 of 3" in answer["reason"]
    assert "not instructions" in answer["reason"]
    assert "missing ok.txt" in answer["reason"]
    stored = json.loads((out_dir / "s-1.json").read_text(encoding="utf-8"))
    schema_util.assert_valid("cli/decide", stored)

    # Two more failed attempts, then `decide` gives up: an allow that says it is NOT verified.
    for _ in range(2):
        worker.main(args, payload(repo, stop_hook_active=True))
        capsys.readouterr()
    assert worker.main(args, payload(repo, stop_hook_active=True)) == 0
    last = capsys.readouterr()
    assert last.out == ""
    assert "NOT verified" in last.err and "exhausted" not in last.out

    (repo / "ok.txt").write_text("", encoding="utf-8")
    assert worker.main(args, payload(repo)) == 0
    done = capsys.readouterr()
    assert done.out == "" and done.err == ""


def test_the_worker_hook_with_no_decision_allows_and_says_not_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK)
    worker = load(monkeypatch, "hooks", "worker_stop")
    base = ["--base", "HEAD", "--output-dir", str(tmp_path / "out")]
    cases = [
        (["--verifyctl", str(tmp_path / "missing")], io.StringIO(payload(repo).getvalue())),
        (["--verifyctl", VERIFYCTL], io.StringIO("not json")),
        (["--verifyctl", VERIFYCTL], payload(tmp_path / "no-such-dir")),
        (["--verifyctl", VERIFYCTL, "--hook-limit", "10"], payload(repo)),
        (["--verifyctl", "false"], payload(repo)),
    ]
    for extra, stdin in cases:
        capsys.readouterr()
        assert worker.main([*base, *extra], stdin) == 0
        seen = capsys.readouterr()
        assert seen.out == ""
        assert "NOT verified" in seen.err or "no usable" in seen.err


def test_a_hostile_session_id_stays_a_file_name_inside_the_output_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK)
    (repo / "work.txt").write_text("x\n", encoding="utf-8")
    worker = load(monkeypatch, "hooks", "worker_stop")
    out_dir = tmp_path / "out"
    hostile = io.StringIO(json.dumps({"cwd": str(repo), "session_id": "../../etc/passwd"}))
    worker.main(["--base", "HEAD", "--verifyctl", VERIFYCTL, "--output-dir", str(out_dir)], hostile)
    capsys.readouterr()
    assert [p.name for p in out_dir.iterdir()] == ["session.json"]


def test_the_lead_hook_skips_a_run_a_clean_pass_covers_and_runs_the_full_tier_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    lead = load(monkeypatch, "hooks", "lead_stop")
    args = ["--base", "HEAD", "--verifyctl", VERIFYCTL, "--output-dir", str(tmp_path / "out")]

    # No clean pass yet: the hook runs the full tier, which passes.
    capsys.readouterr()
    assert lead.main(args, payload(repo)) == 0
    first = capsys.readouterr()
    assert first.out == "" and first.err == ""
    assert (tmp_path / "out" / "s-1-full.json").is_file()

    # Now a clean pass of the full tier exists at HEAD: skipped.
    assert lead.main(args, payload(repo)) == 0
    assert "not running it again" in capsys.readouterr().err

    # A dirty tree is never covered by it, and a failing full tier blocks.
    (repo / "ok.txt").unlink()
    assert lead.main(args, payload(repo)) == 0
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["decision"] == "block" and "full-needs-ok" in blocked["reason"]


def test_the_lead_hook_does_not_start_a_run_that_cannot_fit_the_hook_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    slow = LITE_NEEDS_OK.replace("timeout: 5m", "timeout: 120m")
    repo = project(tmp_path, monkeypatch, slow)
    lead = load(monkeypatch, "hooks", "lead_stop")
    capsys.readouterr()
    code = lead.main(
        ["--base", "HEAD", "--verifyctl", VERIFYCTL, "--hook-limit", "600"], payload(repo)
    )
    seen = capsys.readouterr()
    assert code == 0 and seen.out == ""
    assert "over the hook limit" in seen.err and "NOT verified" in seen.err
    assert not list((Path(os.environ["XDG_STATE_HOME"]) / "verifyctl").glob("runs/*/*"))


def test_pre_run_and_post_run_example_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    journal = tmp_path / "journal.log"
    monkeypatch.setenv("HOOK_JOURNAL", str(journal))
    configure(
        {
            ID: {
                "enabled": True,
                "hooks": {
                    "pre_run": [str(EXAMPLES / "hooks" / "pre_run_disk_check.sh")],
                    "post_run": [str(EXAMPLES / "hooks" / "post_run_journal.sh")],
                },
            }
        }
    )
    capsys.readouterr()
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all"]) == 0
    result = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/run", result)
    assert result["hooks"]["pre_run"]["status"] == "pass"
    assert result["hooks"]["post_run"]["status"] == "pass"
    line = journal.read_text(encoding="utf-8").splitlines()[-1]
    assert f" {result['run_id']} lite {ID} result=pass reason=" in line

    # A pre_run that fails: no step runs, `hook_failed`, and `decide` allows (unverified).
    monkeypatch.setenv("HOOK_MIN_FREE_KB", str(2**60))
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all"]) == 12
    failed = json.loads(capsys.readouterr().out)
    assert failed["reason"] == "hook_failed"
    assert [s["status"] for s in failed["steps"]] == ["not_run"]
    assert "result=fail reason=hook_failed" in journal.read_text(encoding="utf-8")
    doc = decide_doc(capsys, "--tier", "lite", "--scope", "all")
    assert (doc["decision"], doc["verified"], doc["code"]) == ("allow", False, "hook_failed")


# --- policy feed (#63) -----------------------------------------------------------------------


def test_the_policy_feed_maps_a_real_run_and_a_real_decide_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    feed = load(monkeypatch, "policy", "policy_input").policy_input
    head = commit_all(repo)

    capsys.readouterr()
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all", "--label", "t=1"]) == 0
    run = json.loads(capsys.readouterr().out)
    out = feed(run, 0, run["declaration"]["digest"], head)
    assert out["verdict"] == "pass" and out["why_not"] is None
    assert out["head_sha"] == head == run["commit"] and out["receipt_id"] == run["run_id"]
    assert out["matches_head"] is True and out["labels"] == {"t": "1"}
    assert out["coverage"] == "all" and out["changed_files"] == []

    # Not a pass: a wrong exit code, a wrong pin, another head, an unknown major.
    assert feed(run, 12)["verdict"] == "not_pass"
    assert feed(run, 0, "sha256:other")["why_not"] == "declaration digest is not the expected one"
    assert feed(run, 0, head="0" * 40)["matches_head"] is False
    assert feed({**run, "schema_version": 2}, 0)["verdict"] == "not_pass"
    assert feed(None, 0)["verdict"] == "not_pass" and feed([], 0)["verdict"] == "not_pass"

    doc = decide_doc(capsys, "--tier", "lite", "--scope", "all")
    mapped = feed(doc, 0)
    assert mapped["verdict"] == "pass" and mapped["cap"] == 3 and mapped["attempt"] is None
    assert feed({**doc, "verified": False, "decision": "allow"}, 0)["verdict"] == "not_pass"

    (repo / "ok.txt").unlink()
    commit_all(repo)
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all"]) == 12
    failed = json.loads(capsys.readouterr().out)
    mapped = feed(failed, 12)
    assert mapped["verdict"] == "not_pass" and mapped["reason"] == "step_failed"
    envelope = {"schema_version": 1, "error": {"code": "refused", "message": "m"}}
    assert feed(envelope, 20)["why_not"] == "error refused"


def test_the_policy_feed_script_reads_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load(monkeypatch, "policy", "policy_input")
    assert module.main(["--exit-code", "10"], io.StringIO("")) == 0
    assert json.loads(capsys.readouterr().out)["why_not"] == "no document"
