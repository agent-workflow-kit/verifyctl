"""The runnable examples of docs/hooks.md, docs/policy-feed.md and docs/declaration-skeletons.md.

Every example the three documents show is run here against the real command line, in a scratch
repository, under the private HOME and git config of ``isolated_env``.
"""

from __future__ import annotations

import copy
import importlib
import io
import json
import os
import stat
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
from verifyctl.gateway import SubprocessGateway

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
    assert stored["decision"] == "block" and stored["attempt"] == 1

    # Two more failed attempts, then `decide` gives up: an allow that says it is NOT verified.
    for _ in range(2):
        worker.main(args, payload(repo, stop_hook_active=True))
        capsys.readouterr()
    assert worker.main(args, payload(repo, stop_hook_active=True)) == 0
    last = capsys.readouterr()
    assert last.out == ""
    stored = json.loads((out_dir / "s-1.json").read_text(encoding="utf-8"))
    schema_util.assert_valid("cli/decide", stored)
    assert stored["exhausted"] is True and stored["verified"] is False
    assert stored["decision"] == "allow"
    assert "NOT verified" in last.err
    assert f"code {stored['code']}" in last.err and stored["reason"] in last.err

    (repo / "ok.txt").write_text("", encoding="utf-8")
    assert worker.main(args, payload(repo)) == 0
    done = capsys.readouterr()
    stored = json.loads((out_dir / "s-1.json").read_text(encoding="utf-8"))
    assert (stored["decision"], stored["verified"]) == ("allow", True)
    assert done.out == "" and "NOT verified" not in done.err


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


def _counting_verifyctl(tmp_path: Path) -> tuple[str, Path]:
    """A stand-in for the `verifyctl` argument: runs every command for real except `decide`,
    which it only records (so the hook's decision to start the run can be seen)."""
    mark = tmp_path / "decide-started"
    script = tmp_path / "verifyctl-counting.sh"
    script.write_text(
        "#!/bin/sh\n"
        f'for a in "$@"; do [ "$a" = decide ] && {{ echo started >> "{mark}"; exit 0; }}; done\n'
        f'exec "{VERIFYCTL}" "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o700)
    return str(script), mark


@pytest.mark.parametrize("name", ["uv-pytest", "pnpm-vitest", "make"])
def test_the_lead_hook_runs_each_skeleton_full_tier_at_the_default_limit_and_refuses_a_small_one(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    text = (EXAMPLES / "skeletons" / f"{name}.verifyctl.yaml").read_text(encoding="utf-8")
    repo = project(tmp_path, monkeypatch, text)
    lead = load(monkeypatch, "hooks", "lead_stop")
    exe, mark = _counting_verifyctl(tmp_path)
    base = ["--base", "HEAD", "--verifyctl", exe, "--output-dir", str(tmp_path / "out")]

    capsys.readouterr()
    assert lead.main(base, payload(repo)) == 0  # the documented default: --hook-limit 1800
    assert "over the hook limit" not in capsys.readouterr().err
    assert mark.read_text(encoding="utf-8") == "started\n"

    assert lead.main([*base, "--hook-limit", "900"], payload(repo)) == 0
    refused = capsys.readouterr().err
    assert "over the hook limit" in refused and "NOT verified" in refused
    assert mark.read_text(encoding="utf-8") == "started\n"  # not started again


def test_the_lead_hook_compares_the_worst_case_with_the_deadline_not_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # One 5m step: total_s = 300 + 17 (stop) + 60 (lock wait) = 377. `decide` gets limit - 30.
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    lead = load(monkeypatch, "hooks", "lead_stop")
    exe, mark = _counting_verifyctl(tmp_path)
    base = ["--base", "HEAD", "--verifyctl", exe, "--output-dir", str(tmp_path / "out")]
    capsys.readouterr()

    # 392 is above the worst case but its deadline (362) is not: refused.
    assert lead.main([*base, "--hook-limit", "392"], payload(repo)) == 0
    err = capsys.readouterr().err
    assert "over the hook limit" in err and "NOT verified" in err and "deadline is" in err
    assert not mark.exists()

    # 430 leaves a deadline of about 400, above 377 with a margin for the earlier calls.
    assert lead.main([*base, "--hook-limit", "430"], payload(repo)) == 0
    assert mark.read_text(encoding="utf-8") == "started\n"

    # A limit with no room for any deadline says so, not "over the limit".
    assert lead.main([*base, "--hook-limit", "30"], payload(repo)) == 0
    err = capsys.readouterr().err
    assert "no time is left" in err and "NOT verified" in err
    assert mark.read_text(encoding="utf-8") == "started\n"


def test_the_time_budget_counts_down_from_a_monotonic_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = load(monkeypatch, "hooks", "hook_common")
    now = [1000.0]
    monkeypatch.setattr(common.time, "monotonic", lambda: now[0])
    budget = common.Budget(600)
    now[0] += 100
    assert budget.remaining() == 500
    assert common.deadline_s(budget.remaining()) == 500 - 30
    assert budget.left(120) == 120 and budget.left(900) == 500
    now[0] += 10_000
    assert budget.remaining() == 0 and budget.left(60) == 1  # never zero or negative


def test_a_crash_is_no_decision_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK)
    worker = load(monkeypatch, "hooks", "worker_stop")
    lead = load(monkeypatch, "hooks", "lead_stop")
    common = worker.hc
    out = ["--base", "HEAD", "--output-dir", str(tmp_path / "out")]

    # A child that prints bytes which are not UTF-8.
    garbage = tmp_path / "garbage.sh"
    garbage.write_text("#!/bin/sh\nprintf '\\377\\376 not utf-8'\n", encoding="utf-8")
    garbage.chmod(0o700)
    capsys.readouterr()
    assert worker.main([*out, "--verifyctl", str(garbage)], payload(repo)) == 0
    assert "NOT verified" in capsys.readouterr().err

    # An absurd limit, on both hooks.
    for hook in (worker, lead):
        assert hook.main([*out, "--verifyctl", VERIFYCTL, "--hook-limit", "99999999999"],
                         payload(repo)) == 0  # fmt: skip
        err = capsys.readouterr().err
        assert "NOT verified" in err and "Traceback" not in err

    # Deeply nested JSON, and a working directory name no file system accepts.
    nested = io.StringIO("[" * 200_000)
    assert common.read_payload(nested) == {}
    assert common.tree_of({"cwd": "a" * 100_000}) is None
    assert common.tree_of({"cwd": "a\0b"}) is None
    for stdin in (io.StringIO("[" * 200_000), payload(Path("/" + "a" * 100_000))):
        assert worker.main([*out, "--verifyctl", VERIFYCTL], stdin) == 0
        assert "NOT verified" in capsys.readouterr().err

    # Anything else that goes wrong inside the hook ends the same way.
    def boom(_payload: dict[str, Any]) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(worker.hc, "tree_of", boom)
    monkeypatch.setattr(lead.hc, "tree_of", boom)
    for hook in (worker, lead):
        assert hook.main([*out, "--verifyctl", VERIFYCTL], payload(repo)) == 0
        err = capsys.readouterr().err
        assert "NOT verified" in err and "RuntimeError" in err


def _run_script(name: str, **env: str) -> Any:
    return SubprocessGateway().run(
        (str(EXAMPLES / "hooks" / name),), env={**os.environ, **env}, cwd="/", timeout=15
    )


def test_the_disk_check_fails_closed_and_passes_when_there_is_room(tmp_path: Path) -> None:
    script = EXAMPLES / "hooks" / "pre_run_disk_check.sh"
    assert _run_script(script.name, HOOK_MIN_FREE_KB="1", TMPDIR=str(tmp_path)).returncode == 0
    bad = _run_script(script.name, HOOK_MIN_FREE_KB="1", TMPDIR=str(tmp_path / "nonexistent"))
    assert bad.returncode != 0 and bad.stderr
    for value in ("abc", "-1", "1.5", "1 2"):
        done = _run_script(script.name, HOOK_MIN_FREE_KB=value, TMPDIR=str(tmp_path))
        assert done.returncode == 1 and b"not a number" in done.stderr, value
    too_much = _run_script(script.name, HOOK_MIN_FREE_KB=str(2**60), TMPDIR=str(tmp_path))
    assert too_much.returncode == 1 and b"need" in too_much.stderr
    # The default threshold depends on the machine's free space, so it is only checked as text.
    assert "1048576" in script.read_text(encoding="utf-8")
    assert "1 GiB" in (ROOT / "docs" / "hooks.md").read_text(encoding="utf-8")


def test_the_journal_hook_writes_one_line_whatever_a_value_holds(tmp_path: Path) -> None:
    journal = tmp_path / "journal.log"
    done = _run_script(
        "post_run_journal.sh",
        HOOK_JOURNAL=str(journal),
        VERIFYCTL_RUN_ID="r1",
        VERIFYCTL_TIER="lite",
        VERIFYCTL_REPO="github.com/example/demo\nforged line\r\x1b[31m",
        VERIFYCTL_RESULT="fail",
        VERIFYCTL_REASON="a\nb",
    )
    assert done.returncode == 0, done.stderr
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "github.com/example/demoforged line[31m" in lines[0] and "reason=ab" in lines[0]


def test_hooks_run_in_root_with_the_documented_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    dump = tmp_path / "dump.sh"
    dump.write_text(
        '#!/bin/sh\n{ pwd; env; } > "$HOOK_DUMP.$VERIFYCTL_HOOK"\n',
        encoding="utf-8",
    )
    dump.chmod(dump.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOOK_DUMP", str(tmp_path / "dump"))
    monkeypatch.setenv("VERIFYCTL_INHERITED", "1")
    configure({ID: {"enabled": True, "hooks": {"pre_run": [str(dump)], "post_run": [str(dump)]}}})
    capsys.readouterr()
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all"]) == 0
    result = json.loads(capsys.readouterr().out)

    def seen(hook: str) -> tuple[str, dict[str, str]]:
        first, *rest = (tmp_path / f"dump.{hook}").read_text(encoding="utf-8").splitlines()
        return first, dict(line.split("=", 1) for line in rest if "=" in line)

    for hook in ("pre_run", "post_run"):
        cwd, env = seen(hook)
        assert cwd == "/"
        assert env["HOOK_DUMP"] == str(tmp_path / "dump")  # a variable of another name is kept
        assert "VERIFYCTL_INHERITED" not in env
        assert env["VERIFYCTL_HOOK"] == hook and env["VERIFYCTL_RUN_ID"] == result["run_id"]
        assert env["VERIFYCTL_TIER"] == "lite" and env["VERIFYCTL_REPO"] == ID
        assert env["VERIFYCTL_TREE"] == str(Path.cwd())
    assert "VERIFYCTL_RESULT" not in seen("pre_run")[1]
    assert "VERIFYCTL_REASON" not in seen("pre_run")[1]
    post = seen("post_run")[1]
    assert post["VERIFYCTL_RESULT"] == "pass" and post["VERIFYCTL_REASON"] == ""


def test_pre_run_and_post_run_example_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    journal = tmp_path / "journal.log"
    monkeypatch.setenv("HOOK_JOURNAL", str(journal))
    monkeypatch.setenv("HOOK_MIN_FREE_KB", "1")  # whatever this machine's disk holds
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
    for version in (True, 1.0, "1"):
        assert feed({**run, "schema_version": version}, 0)["why_not"] == "unknown schema_version"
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


def test_the_policy_feed_passes_only_a_clean_complete_pass_of_the_asked_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, LITE_NEEDS_OK, files={"ok.txt": ""})
    feed = load(monkeypatch, "policy", "policy_input").policy_input
    head = commit_all(repo)
    capsys.readouterr()
    assert cli.main(["--json", "run", "--tier", "lite", "--scope", "all"]) == 0
    run = json.loads(capsys.readouterr().out)
    decision = decide_doc(capsys, "--tier", "lite", "--scope", "all")
    assert feed(run, 0, head=head)["verdict"] == "pass"
    assert feed(decision, 0, head=head)["verdict"] == "pass"

    def altered(document: dict[str, Any], **changes: Any) -> dict[str, Any]:
        copied = copy.deepcopy(document)
        copied |= changes
        return copied

    partial = copy.deepcopy(run)
    partial["scope"]["coverage"] = "partial"
    cases: list[tuple[dict[str, Any], str]] = [
        (altered(run, dirty=True), "the tree was dirty (or unknown)"),
        (altered(run, dirty=None), "the tree was dirty (or unknown)"),
        (altered(run, changed_during_run=True), "the tree changed during the run"),
        (partial, "coverage is not all"),
        (altered(run, commit=None), "no commit"),
        (altered(run, run_id=None), "no run id"),
        (altered(run, result="fail"), "not a pass"),
        (altered(decision, dirty=True), "the tree was dirty (or unknown)"),
        (altered(decision, changed_during_run=True), "the tree changed during the run"),
        (altered(decision, coverage="partial"), "coverage is not all"),
        (altered(decision, verified=False), "not a pass"),
    ]
    for document, why in cases:
        mapped = feed(document, 0, head=head)
        assert (mapped["verdict"], mapped["why_not"]) == ("not_pass", why), why
    mismatch = feed(run, 0, head="0" * 40)
    assert (mismatch["verdict"], mismatch["why_not"]) == ("not_pass", "not the commit asked for")
    assert mismatch["matches_head"] is False
    # The first reason wins: a wrong exit code is named before a dirty tree.
    assert feed(altered(run, dirty=True), 12)["why_not"] == "exit code 12"
    # A minimal document passes the schema-level checks; the pins are what bind it to a run.
    minimal = {
        "schema_version": 1,
        "result": "pass",
        "dirty": False,
        "changed_during_run": False,
        "commit": head,
        "run_id": "x",
        "declaration": {"digest": "sha256:other"},
        "scope": {"coverage": "all"},
    }
    assert feed(minimal, 0)["verdict"] == "pass"
    assert feed(minimal, 0, "sha256:expected")["verdict"] == "not_pass"
    assert feed(minimal, 0, head="1" * 40)["verdict"] == "not_pass"


def test_the_policy_feed_script_reads_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load(monkeypatch, "policy", "policy_input")
    assert module.main(["--exit-code", "10"], io.StringIO("")) == 0
    assert json.loads(capsys.readouterr().out)["why_not"] == "no document"
