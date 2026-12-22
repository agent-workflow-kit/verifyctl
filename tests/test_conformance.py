"""The outcome table and exit codes of docs/interface.md, run through the real command line, and the
documents that restate them. Detailed behaviour is tested elsewhere; this file is the cross-check
that interface, schemas and behaviour agree (issue #20)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from tests import schema_util
from tests.run_util import project, touch, verify
from verifyctl import cli

ROOT = Path(__file__).resolve().parent.parent

PASS = "version: 1\nlite:\n  - run: ['true']\n"
FAIL = "version: 1\nlite:\n  - run: [sh, -c, 'exit 3']\n"
EMPTY = "version: 1\nlite: []\n"
NO_LITE = "version: 1\nfull:\n  - run: ['true']\n"
PACKAGES = """\
version: 1
packages:
  a:
    paths: [a]
    lite:
      - run: ['true']
  b:
    paths: [b]
"""


# (declaration, enabled, dirty, argv, exit, result, reason)
OUTCOMES = [
    pytest.param(PASS, True, True, [], 0, "pass", None, id="pass"),
    pytest.param(FAIL, True, True, [], 12, "fail", "step_failed", id="step_failed"),
    pytest.param(None, True, False, [], 10, "not_declared", "no_declaration", id="no_declaration"),
    pytest.param(PASS, False, False, [], 10, "not_declared", "not_enabled", id="not_enabled"),
    pytest.param(PASS, True, False, [], 22, "not_declared", "no_changes", id="no_changes"),
    pytest.param(NO_LITE, True, True, [], 23, "not_declared", "tier_missing", id="tier_missing"),
    pytest.param(EMPTY, True, True, [], 10, "not_declared", "no_steps", id="no_steps"),
    # A dry run exits with the code of the not_declared result the real run would give.
    pytest.param(PASS, True, True, ["--dry-run"], 0, None, None, id="dry-run would run"),
    pytest.param(PASS, True, False, ["--dry-run"], 22, "not_declared", "no_changes", id="dry-22"),
    pytest.param(EMPTY, True, True, ["--dry-run"], 10, "not_declared", "no_steps", id="dry-10"),
    pytest.param(
        PACKAGES, True, True, ["--dry-run", "--scope", "all"], 23, "not_declared", "tier_missing",
        id="dry tier_missing with steps that would run",
    ),
]  # fmt: skip


@pytest.mark.parametrize(
    ("declaration", "enabled", "dirty", "argv", "code", "result", "reason"), OUTCOMES
)
def test_outcome_and_exit_code_agree_with_the_interface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    declaration: str | None,
    enabled: bool,
    dirty: bool,
    argv: list[str],
    code: int,
    result: str | None,
    reason: str | None,
) -> None:
    repo = project(tmp_path, monkeypatch, declaration, enabled=enabled)
    if dirty:
        touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", *argv, code=code)
    assert document["result"] == result
    assert document["reason"] == reason
    if result is None:
        assert document["dry_run"] is True and document["steps"]


def test_last_in_a_tree_without_a_repo_id_is_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, PASS, remote=False)
    document, err = verify(capsys, "last", "--tier", "lite", code=10)
    assert document["error"]["code"] == "not_found"
    assert "no repo id" in err


def test_show_declaration_without_a_declaration_prints_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, PASS, enabled=False)
    capsys.readouterr()
    assert cli.main(["--json", "show-declaration"]) == 10
    document = json.loads(capsys.readouterr().out)
    schema_util.assert_valid("cli/show-declaration", document)
    assert (document["source"], document["reason"], document["declaration"]) == (
        "none",
        "not_enabled",
        None,
    )


def exit_codes(path: Path) -> dict[int, str]:
    text = path.read_text(encoding="utf-8")
    section = text[text.index("## Exit codes") :]
    found = re.search(r"^\| Code \| Meaning \|\n(?:\|.*\n)+", section, re.MULTILINE)
    assert found, f"no Code/Meaning table under Exit codes in {path.name}"
    table = found.group(0)
    rows = re.findall(r"^\| (\d+) \| (.*) \|$", table, re.MULTILINE)
    return {int(code): meaning for code, meaning in rows}


def test_the_readme_exit_codes_are_those_of_the_interface() -> None:
    interface = exit_codes(ROOT / "docs" / "interface.md")
    readme = exit_codes(ROOT / "README.md")
    assert set(interface) == {0, 1, 2, 10, 12, 20, 22, 23}
    assert set(readme) == set(interface)
    # The README words the rows for readers; the reasons it names must still be there.
    for code, meaning in interface.items():
        for reason in re.findall(
            r"`(no_[a-z_]+|not_enabled|tier_missing|busy|stale_step|untrusted_tree)`", meaning
        ):
            assert f"`{reason}`" in readme[code], (code, reason)


def test_the_monorepo_example_selects_the_dependents_of_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        str(p.relative_to(ROOT / "examples" / "monorepo")): p.read_text(encoding="utf-8")
        for p in (ROOT / "examples" / "monorepo").rglob("*")
        if p.is_file() and p.name != "README.md"
    }
    declaration = files.pop(".verifyctl.yaml")
    repo = project(tmp_path, monkeypatch, declaration, files=files)
    (repo / "libs" / "core" / "core.sh").write_text("echo changed\n", encoding="utf-8")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["packages"] == ["core", "api", "web"]
    assert [step["status"] for step in document["steps"]] == ["pass"] * 4
    document, _ = verify(capsys, "run", "--tier", "full", "--scope", "all", code=23)
    assert document["reason"] == "tier_missing"


def test_the_caller_table_covers_every_exit_code_and_reason_of_the_interface() -> None:
    interface = exit_codes(ROOT / "docs" / "interface.md")
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("## Calling verifyctl from a tool")
    end = text.find("\n## ", start + 1)
    section = text[start : end if end != -1 else len(text)]
    header = r"^\| Exit \| Meaning \| The caller should \|\n(?:\|.*\n)+"
    found = re.search(header, section, re.MULTILINE)
    assert found, "no Exit/Meaning/The caller should table in the calling convention"
    rows = re.findall(r"^\| (\d+) \| (.*?) \| (.*) \|$", found.group(0), re.MULTILINE)
    caller = {int(code): meaning for code, meaning, _ in rows}
    assert set(caller) == set(interface)
    for code, meaning in interface.items():
        for reason in re.findall(
            r"`(no_[a-z_]+|not_enabled|tier_missing|busy|stale_step|untrusted_tree)`", meaning
        ):
            assert f"`{reason}`" in caller[code], (code, reason)
    assert "2.34" in caller[1]


def test_every_command_is_in_the_readme_and_interface_command_tables() -> None:
    parser = cli.build_parser()
    action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    commands = set(action.choices)
    assert commands == set(cli.HANDLERS)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_table = readme[readme.index("\n## Commands\n") :].split("\n\n[`docs/")[0]
    interface = (ROOT / "docs" / "interface.md").read_text(encoding="utf-8")
    interface_table = interface[interface.index("\n## Commands\n") :].split("\n### ")[0]
    for command in commands:
        assert f"| `{command}` |" in readme_table, command
        assert f"| [`{command}`](#{command}) |" in interface_table, command
