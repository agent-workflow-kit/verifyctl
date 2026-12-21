from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from tests import schema_util

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("name", schema_util.names())
def test_schema_is_valid_and_its_id_matches_its_path(name: str) -> None:
    document = schema_util.load(name)
    Draft202012Validator.check_schema(document)
    assert document["$id"] == f"verifyctl/{name}.json"


@pytest.mark.parametrize(
    "example, schema",
    [
        ("config.yaml", "config"),
        ("multi-package.verifyctl.yaml", "declaration"),
        ("single-package.verifyctl.yaml", "declaration"),
    ],
)
def test_example_matches_its_schema(example: str, schema: str) -> None:
    document = yaml.safe_load((ROOT / "examples" / example).read_text(encoding="utf-8"))
    schema_util.assert_valid(schema, document)


def test_cross_file_refs_reject_bad_values() -> None:
    # config -> declaration: the reference is followed, not ignored.
    bad = {"repos": {"local/x": {"clone": "/x", "declaration": {"version": 2}}}}
    assert schema_util.errors("config", bad)
