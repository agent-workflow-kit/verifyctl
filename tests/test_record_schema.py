"""``recordschema`` and ``schemas/cli/run.json`` describe the same record."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests import schema_util
from tests.record_util import failed, incomplete, result, step
from verifyctl import records
from verifyctl.recordschema import RunResult

MODEL = RunResult.model_json_schema()
RUN = schema_util.load("cli/run")
DEFS = schema_util.load("defs")
ALWAYS_WRITTEN = {
    "step": {"cause"},
    "run": {"changed_files", "changed_files_truncated", "changed_files_altered"},
}


def _resolve(node: dict[str, Any]) -> dict[str, Any]:
    if "$ref" not in node:
        return node
    name = node["$ref"].rsplit("/", 1)[-1]
    return (MODEL if node["$ref"].startswith("#/$defs/") and name[0] == "_" else DEFS)["$defs"][
        name
    ]


def _values(node: dict[str, Any]) -> set[object]:
    """The values an enumerated property allows, apart from null; empty if not enumerated."""
    node = _resolve(node)
    if "const" in node:
        return {node["const"]}
    found: set[object] = set(node.get("enum", []))
    for branch in node.get("anyOf", []):
        found |= _values(branch)
    return found


@pytest.mark.parametrize(
    "schema, model, id_",
    [
        (RUN, MODEL, "run"),
        (RUN["properties"]["steps"]["items"], MODEL["$defs"]["_Step"], "step"),
        (DEFS["$defs"]["base"], MODEL["$defs"]["_Base"], "base"),
        (DEFS["$defs"]["scope"], MODEL["$defs"]["_Scope"], "scope"),
        (DEFS["$defs"]["declaration_info"], MODEL["$defs"]["_Declaration"], "declaration"),
    ],
    ids=["run", "step", "base", "scope", "declaration"],
)
def test_the_same_properties_and_values(
    schema: dict[str, Any], model: dict[str, Any], id_: str
) -> None:
    assert set(schema["properties"]) == set(model["properties"])
    # Optional in the model so that old records stay readable, required in the current output.
    assert set(schema["required"]) == set(model["required"]) | ALWAYS_WRITTEN.get(id_, set())
    for name, node in schema["properties"].items():
        assert _values(node) == _values(model["properties"][name]), name


def _nothing(reason: str = "no_declaration", **over: Any) -> dict[str, Any]:
    return {
        "result": "not_declared",
        "reason": reason,
        "base": None,
        "dirty": None,
        "changed_count": None,
        "scope": None,
        "declaration": {"source": "none", "differs_from_base": None, "digest": None},
        "steps": [],
        **over,
    }


def _undeclared(reason: str, **over: Any) -> dict[str, Any]:
    return {"result": "not_declared", "reason": reason, "steps": [], **over}


_COMMITTED = {"source": "committed", "differs_from_base": None}


@pytest.mark.parametrize(
    "over, valid",
    [
        ({}, True),
        (failed(), True),
        (incomplete(), True),
        (_nothing(), True),
        (_nothing("not_enabled"), True),
        (_nothing(declaration=_COMMITTED), False),
        (_nothing("not_enabled", declaration=_COMMITTED), False),
        (_nothing(dirty=False), False),
        (_nothing(steps=[step()]), False),
        (_undeclared("no_changes"), True),
        (_undeclared("no_steps"), True),
        (_undeclared("tier_missing"), True),
        (_undeclared("no_changes", steps=[step()]), False),
        (_undeclared("no_steps", steps=[step()]), False),
        ({"reason": "step_failed"}, False),
        ({"steps": []}, False),
        (failed(reason="no_changes"), False),
        (failed(scope=None), False),
        (_undeclared("step_failed"), False),
    ],
)
def test_the_same_documents_are_accepted(over: dict[str, Any], valid: bool) -> None:
    document = result(**over)
    assert (records.parse_record(json.dumps(document).encode()) is not None) is valid
    assert (not schema_util.errors("cli/run", document)) is valid


def test_a_record_written_before_the_digest_is_still_a_record() -> None:
    """Old records stay readable (``last --repo``, ``prune``); they never count in a tree."""
    old = result()
    del old["declaration"]["digest"]
    assert records.parse_record(json.dumps(old).encode()) is not None
    old["declaration"]["digest"] = 7
    assert records.parse_record(json.dumps(old).encode()) is None


def test_a_record_written_before_the_cause_is_still_a_record() -> None:
    old = result()
    del old["steps"][0]["cause"]
    assert records.parse_record(json.dumps(old).encode()) is not None
    old["steps"][0]["cause"] = "boom"
    assert records.parse_record(json.dumps(old).encode()) is None
    assert schema_util.errors("cli/run", old)


@pytest.mark.parametrize("cause", ["not_started", "not_stopped", None])
def test_every_cause_is_accepted(cause: str | None) -> None:
    document = result(
        steps=[{**step("error"), "cause": cause}], reason="step_failed", result="fail"
    )
    assert records.parse_record(json.dumps(document).encode()) is not None
    schema_util.assert_valid("cli/run", document)


def test_a_record_written_before_changed_files_is_still_a_record() -> None:
    old = result()
    for key in ("changed_files", "changed_files_truncated", "changed_files_altered"):
        del old[key]
    assert records.parse_record(json.dumps(old).encode()) is not None
    assert schema_util.errors("cli/run", old)  # required in what a version prints


@pytest.mark.parametrize(
    "over",
    [
        {"changed_files": None},  # null only when changed_count is
        {"changed_files": ["a"], "changed_count": None},  # and the other way round
        {"changed_files": ["a"], "changed_count": 0},  # more listed than counted
        {"changed_files": ["a"] * 201, "changed_count": 201},
        {"changed_files": ["a" * 513]},
        {"changed_files": ["a" * 500] * 40, "changed_count": 40},
        {"changed_files": [1]},
        {"changed_files_truncated": None},
        {"changed_files_altered": -1},
        {"changed_files_altered": "1"},
        {"changed_count": 3, "changed_files": ["a"]},  # not truncated yet short of the count
        {"changed_count": 1, "changed_files": ["a"], "changed_files_truncated": True},
        {"changed_files_altered": 2},  # more altered than listed
        {"changed_files": ["a\tb"]},
        {"changed_files": ["a\nb"]},
        {"changed_files": ["a\rb"]},
        {"changed_files": ["a\x1b[31mb"]},
        {"changed_files": ["a\udcffb"]},  # a lone surrogate
    ],
)
def test_changed_files_fields_are_checked(over: dict[str, Any]) -> None:
    document = result(**over)
    assert records.parse_record(json.dumps(document).encode()) is None


def test_the_changed_files_fields_are_accepted_in_a_clean_record() -> None:
    document = result(
        changed_count=300,
        changed_files=["a/b"] * 200,
        changed_files_truncated=True,
        changed_files_altered=2,
    )
    assert records.parse_record(json.dumps(document).encode()) is not None
    schema_util.assert_valid("cli/run", document)


def test_a_replacement_character_is_a_valid_listed_path() -> None:
    document = result(changed_files=["a\ufffdb"])
    assert records.parse_record(json.dumps(document).encode()) is not None


@pytest.mark.parametrize("kept", ["changed_files_truncated", "changed_files_altered"])
def test_a_partial_set_of_the_changed_files_fields_is_not_a_record(kept: str) -> None:
    """All three or none: the other two without ``changed_files`` are rejected."""
    document = result()
    for key in ("changed_files", "changed_files_truncated", "changed_files_altered"):
        if key != kept:
            del document[key]
    assert kept in document
    assert records.parse_record(json.dumps(document).encode()) is None


def test_the_result_helper_caps_the_listed_files_at_200() -> None:
    document = result(changed_count=300)
    assert len(document["changed_files"]) == 200
    assert document["changed_files_truncated"] is True
    assert records.parse_record(json.dumps(document).encode()) is not None
