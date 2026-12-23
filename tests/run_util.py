"""Helpers for the tests of ``run``: real repositories, real configuration, the real runner."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from verifyctl import cli, records

ID = "github.com/example/shop"


def state_root() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / "verifyctl"


def configure(repos: dict[str, Any] | None = None, **other: Any) -> Path:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"repos": repos or {}, **other}), encoding="utf-8")
    return path


def project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declaration: str | None,
    *,
    files: dict[str, str] | None = None,
    enabled: bool = True,
    remote: bool = True,
    **config: Any,
) -> Path:
    """A committed repository with the declaration, the current directory, user config that
    enables it. The tree is clean."""
    repo = make_repo(tmp_path / "shop")
    if remote:
        git(repo, "remote", "add", "origin", f"https://{ID}.git")
    for name, text in (files or {}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    if declaration is not None:
        (repo / ".verifyctl.yaml").write_text(declaration, encoding="utf-8")
    commit_all(repo, "initial")
    configure({ID: {"enabled": enabled}} if remote else {}, **config)
    monkeypatch.chdir(repo)
    return repo


def verify(
    capsys: pytest.CaptureFixture[str], *argv: str, code: int | None = 0
) -> tuple[dict[str, Any], str]:
    """``verifyctl --json <argv>``: the JSON on stdout, checked against its schema, and stderr."""
    capsys.readouterr()
    exit_code = cli.main(["--json", *argv])
    captured = capsys.readouterr()
    if code is not None:
        assert exit_code == code, captured.err
    assert captured.out.endswith("\n") and captured.out.count("\n") == 1
    document = json.loads(captured.out)
    if "error" in document:
        schema_util.assert_valid("cli/error", document)
    elif document.get("dry_run"):
        schema_util.assert_valid("cli/run-dry-run", document)
    else:
        schema_util.assert_valid("cli/run", document)
    document["_exit"] = exit_code
    return document, captured.err


def record_dirs(repo_id: str = ID) -> list[Path]:
    runs = state_root() / "runs" / records.state_key(repo_id)
    return sorted(runs.iterdir()) if runs.is_dir() else []


def stored(run_id: str, repo_id: str = ID) -> dict[str, Any]:
    path = state_root() / "runs" / records.state_key(repo_id) / run_id / "record.json"
    return json.loads(path.read_text(encoding="ascii"))


def without_empty_labels(document: dict[str, Any]) -> dict[str, Any]:
    """The stored form of a printed result: an empty ``labels`` is printed but not stored."""
    no_hooks = {"pre_run": None, "post_run": None}
    return {
        k: v
        for k, v in document.items()
        if (k != "labels" or v) and (k != "hooks" or v != no_hooks)
    }


def touch(repo: Path, name: str = "change.txt") -> None:
    """Make the tree dirty with a file that belongs to no package."""
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text("changed\n", encoding="utf-8")


def statuses(document: dict[str, Any]) -> list[str]:
    return [step["status"] for step in document["steps"]]
