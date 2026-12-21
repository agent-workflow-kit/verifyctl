from pathlib import Path

import pytest

from tests import golden


def test_every_golden_file_is_listed_and_valid() -> None:
    files = sorted(p.stem for p in Path(golden.GOLDEN_DIR).glob("*.json"))
    assert files == sorted(golden.SHAPES)
    for name in files:
        golden.load(name)


def test_output_must_match_byte_for_byte() -> None:
    expected, _ = golden.load("error-usage")
    golden.assert_output("error-usage", expected.decode())
    with pytest.raises(AssertionError):
        golden.assert_output("error-usage", expected.decode().rstrip("\n"))


def test_non_canonical_file_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "error-usage.json").write_text('{"error": {"code": "usage", "message": "m"}}\n')
    monkeypatch.setattr(golden, "GOLDEN_DIR", tmp_path)
    with pytest.raises(AssertionError, match="canonical"):
        golden.load("error-usage")
