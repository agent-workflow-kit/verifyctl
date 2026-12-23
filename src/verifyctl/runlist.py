"""``runs`` (interface.md, runs; design D49): a bounded, read-only listing of stored runs.

The scan is ``records.scan_runs``. This module chooses the filters, orders what was found and
builds the document: the text of a record that a person or a program other than verifyctl can
influence (the tree path, the label values) is cleaned as a changed path is.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from verifyctl import labels as label_rules
from verifyctl import records
from verifyctl.changes import shown_text
from verifyctl.output import SCHEMA_VERSION

DEFAULT_LIMIT = 20
MAX_LIMIT = 200
COMMIT_SHOWN = 12


@dataclass(frozen=True)
class Listed:
    payload: Mapping[str, Any]  # the --json document
    human: str
    warnings: tuple[str, ...]


def stored_labels(record: Mapping[str, Any]) -> dict[str, str]:
    """The labels of a record: ``{}`` if it has none (or none of the right shape)."""
    found = record.get("labels")
    if not isinstance(found, dict) or len(found) > label_rules.MAX_LABELS:
        return {}
    if not all(isinstance(k, str) and label_rules.KEY.fullmatch(k) for k in found):
        return {}
    # The stored form is masked: its bound is the schemas', not the form of the command line.
    if not all(
        isinstance(v, str) and 1 <= len(v) <= label_rules.STORED_MAX_VALUE for v in found.values()
    ):
        return {}
    return dict(found)


def _accepts(
    tree: str | None, tier: str | None, result: str | None, labels: Mapping[str, str]
) -> Callable[[records.Record], bool]:
    def accept(record: records.Record) -> bool:
        if tree is not None and record["tree"] != tree:
            return False
        if tier is not None and record["tier"] != tier:
            return False
        if result is not None and record["result"] != result:
            return False
        stored = stored_labels(record)
        return all(stored.get(key) == value for key, value in labels.items())

    return accept


def _order(record: Mapping[str, Any]) -> tuple[datetime, str]:
    return datetime.fromisoformat(record["started"]), record["run_id"]


def _entry(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "run_id": record["run_id"],
        "started": record["started"],
        "finished": record["finished"],
        "tier": record["tier"],
        "result": record["result"],
        "reason": record["reason"],
        "commit": record["commit"],
        "tree": shown_text(record["tree"]),
        "dirty": record["dirty"],
        "changed_count": record["changed_count"],
        "duration_s": record["duration_s"],
        "declaration_digest": records.recorded_digest(record),
        "labels": {shown_text(k): shown_text(v) for k, v in sorted(stored_labels(record).items())},
    }


def _line(entry: Mapping[str, Any]) -> str:
    parts = [entry["run_id"], entry["started"], entry["tier"], entry["result"]]
    if entry["reason"]:
        parts.append(f"({entry['reason']})")
    parts.append(entry["commit"][:COMMIT_SHOWN] if entry["commit"] else "-")
    parts += [f"{k}={v}" for k, v in entry["labels"].items()]
    return " ".join(parts)


def execute(
    root: str,
    repo: str | None,
    tree: str | None,
    *,
    tier: str | None,
    result: str | None,
    labels: Mapping[str, str],
    limit: int,
    warnings: Sequence[str] = (),
) -> Listed:
    """The listing. ``repo`` is the id listed, ``None`` if there is none (a tree without one has
    no runs); ``tree`` is the root the runs must name, ``None`` for every tree."""
    assert 1 <= limit <= MAX_LIMIT
    found = list(warnings)
    scan = records.Scan()
    if repo is not None:
        scan = records.scan_runs(
            root, repo, _accepts(tree, tier, result, labels), limit, found.append
        )
    ordered = sorted(scan.records, key=_order, reverse=True)
    entries: list[dict[str, Any]] = []
    unprintable = 0
    for record in ordered:
        try:
            entries.append(_entry(record))
        except UnicodeEncodeError:  # a lone surrogate in a stored text: the record is unusable
            unprintable += 1
    scan.skipped += unprintable
    if scan.skipped:
        found.append(f"skipped {scan.skipped} stored runs that could not be used")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "repo": repo,
        "runs": entries,
        "truncated": scan.truncated,
        "skipped": scan.skipped,
    }
    return Listed(payload, "\n".join(_line(e) for e in entries), tuple(found))
