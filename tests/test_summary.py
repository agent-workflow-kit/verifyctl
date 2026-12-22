"""``summary.build``: the object, the shares and the bound."""

from __future__ import annotations

import pytest

from tests import schema_util
from verifyctl.summary import HEADER, MAX_STEPS, FailedStep, build, started_failure


def step(name: str = "t", text: bytes = b"boom\n", **over: object) -> FailedStep:
    base: dict[str, object] = {
        "package": None,
        "name": name,
        "status": "fail",
        "cause": None,
        "exit_code": 1,
        "signal": None,
        "text": text,
    }
    return FailedStep(**{**base, **over})  # type: ignore[arg-type]


def test_nothing_failed_is_none() -> None:
    assert build([], 100, ()) is None


def test_the_shape_and_the_schema() -> None:
    found = build([step(package="a", exit_code=3)], 100, ())
    assert found == {
        "header": HEADER,
        "steps": [
            {
                "package": "a",
                "name": "t",
                "status": "fail",
                "cause": None,
                "exit_code": 3,
                "signal": None,
                "tail": "boom\n",
            }
        ],
        "omitted_steps": 0,
        "bytes": 5,
    }
    schema_util.assert_valid_def("summary", found)


def test_shares_are_equal_and_not_redistributed() -> None:
    steps = [step("a", b"x" * 1000), step("b", b"y\n"), step("c", b"z" * 1000)]
    found = build(steps, 100, ())
    assert found is not None
    assert [len(s["tail"]) for s in found["steps"]] == [33, 2, 33]
    assert found["bytes"] == 68


def test_at_most_ten_steps_are_listed_and_the_rest_counted() -> None:
    steps = [step(f"s{i}", b"x" * 500) for i in range(13)]
    found = build(steps, 640, ())
    assert found is not None
    assert len(found["steps"]) == MAX_STEPS == 10
    assert found["omitted_steps"] == 3
    assert [s["name"] for s in found["steps"]] == [f"s{i}" for i in range(10)]
    assert found["bytes"] == 640
    schema_util.assert_valid_def("summary", found)


def test_a_step_without_a_log_has_an_empty_tail() -> None:
    found = build([step(text=b"", status="timeout", exit_code=None, signal=15)], 64, ())
    assert found is not None and found["steps"][0]["tail"] == ""
    assert found["bytes"] == 0


@pytest.mark.parametrize("limit", [0, 63, 8193, -1])
def test_the_limit_is_checked(limit: int) -> None:
    with pytest.raises(ValueError):
        build([step()], limit, ())


def test_bytes_is_measured_on_the_final_text() -> None:
    found = build([step(text=b"\xff" * 5000)], 64, ())
    assert found is not None
    assert found["bytes"] == len(found["steps"][0]["tail"].encode()) <= 64


@pytest.mark.parametrize(
    "status, cause, expected",
    [
        ("fail", None, True),
        ("timeout", None, True),
        ("interrupted", None, True),
        ("error", "not_stopped", True),
        ("error", "not_started", False),
        ("pass", None, False),
        ("not_run", None, False),
    ],
)
def test_which_steps_count(status: str, cause: str | None, expected: bool) -> None:
    assert started_failure(status, cause) is expected


def test_the_kept_end_of_a_log_does_not_start_inside_a_character() -> None:
    from verifyctl.logtail import WINDOW_EXTRA
    from verifyctl.summary import MAX_BYTES, keep

    limit = MAX_BYTES + WINDOW_EXTRA

    body = ("\u00e9\u00e9\n" * 40000).encode()  # five bytes a line; the limit is not a multiple
    assert len(body) > limit
    kept = keep(body)
    assert len(kept) <= limit
    kept.decode("utf-8")  # strict: raises on a continuation byte at the start
    assert body.endswith(kept)
