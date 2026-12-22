"""Run results in the shape of schemas/cli/run.json, and records on disk for the tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from verifyctl import records

REPO = "github.com/example/shop"
NOW = datetime(2026, 12, 21, 14, 0, 0, tzinfo=UTC)
SHA = "0123456789012345678901234567890123456789"
DIGEST = "sha256:" + "ab" * 32


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def result(run_id: str = "20261221T140000Z-aaaaaa", **over: Any) -> dict[str, Any]:
    """A clean pass."""
    document: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "result": "pass",
        "reason": None,
        "tier": "lite",
        "repo": REPO,
        "tree": "/src/shop",
        "commit": SHA,
        "base": {"ref": "HEAD", "commit": SHA, "merge_base": SHA},
        "dirty": False,
        "changed_during_run": False,
        "changed_count": 1,
        "scope": {
            "requested": ["auto"],
            "coverage": "all",
            "uncovered": [],
            "uncovered_repo_wide": False,
        },
        "packages": [],
        "missing": [],
        "declaration": {"source": "committed", "differs_from_base": False, "digest": DIGEST},
        "started": "2026-12-21T14:00:00Z",
        "finished": "2026-12-21T14:00:09Z",
        "duration_s": 9.0,
        "steps": [step()],
    }
    document.update(over)
    if "changed_files" not in over:  # the list that goes with the count, at most 200 of it
        count = document["changed_count"]
        document["changed_files"] = (
            None if count is None else [f"f{i}" for i in range(min(count, 200))]
        )
        document.setdefault("changed_files_truncated", count is not None and count > 200)
    document.setdefault("changed_files_truncated", False)
    document.setdefault("changed_files_altered", 0)
    return document


def step(status: str = "pass") -> dict[str, Any]:
    return {
        "package": None,
        "name": "step-1",
        "argv": ["true"],
        "status": status,
        "exit_code": 0 if status == "pass" else 1,
        "signal": None,
        "duration_s": 0.1,
        "log": None,
        "truncated": False,
        "cause": None,
    }


def failed(**over: Any) -> dict[str, Any]:
    return {"result": "fail", "reason": "step_failed", "steps": [step("fail")], **over}


def incomplete(**over: Any) -> dict[str, Any]:
    return {
        "result": "fail",
        "reason": "incomplete",
        "finished": None,
        "duration_s": None,
        "steps": [step("not_run")],
        **over,
    }


def add_run(
    root: str | Path, age: timedelta, *, repo: str = REPO, tree: str = "/src/shop", **over: Any
) -> Path:
    """A recorded run that started ``age`` before ``NOW``, with one step log."""
    started = NOW - age
    with records.create_run(root, repo, started) as run:
        run.write(result(run.run_id, repo=repo, tree=tree, started=stamp(started), **over))
        path = Path(run.path)
    (path / "001-step-1.log").write_text("output\n")
    return path


def runs_dir(root: str | Path, repo: str = REPO) -> Path:
    return Path(root) / "runs" / records.state_key(repo)
