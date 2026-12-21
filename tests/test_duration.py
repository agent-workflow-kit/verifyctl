import pytest

from verifyctl.duration import MAX_SECONDS, parse_duration


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        (1, 1.0),
        (1.5, 1.5),
        ("90", 90.0),
        ("90s", 90.0),
        ("250ms", 0.25),
        ("1.5m", 90.0),
        ("0010m", 600.0),
        (MAX_SECONDS, float(MAX_SECONDS)),
    ],
)
def test_accepted(value: object, seconds: float) -> None:
    assert parse_duration(value) == seconds


@pytest.mark.parametrize(("value", "seconds"), [("2h", 7200.0), ("30d", 2_592_000.0)])
def test_hours_and_days_only_where_allowed(value: str, seconds: float) -> None:
    assert parse_duration(value, days=True) == seconds
    with pytest.raises(ValueError, match="use minutes"):
        parse_duration(value)


@pytest.mark.parametrize("value", [0, 0.0, -0.0, "0", "0.0", "0ms", "00m"])
def test_zero_only_where_allowed(value: object) -> None:
    assert parse_duration(value, zero=True) == 0.0
    with pytest.raises(ValueError, match="above zero"):
        parse_duration(value)
    with pytest.raises(ValueError, match="above zero"):
        parse_duration(value, days=True)


@pytest.mark.parametrize(
    "value",
    [
        -1,
        -0.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        MAX_SECONDS + 1,
        10**400,
        "9" * 400,
        "9" * 10_000 + "d",
        "",
        " 1",
        "1 ",
        "1\n",
        "+1",
        "-1",
        "1.",
        ".5",
        "1e3",
        "1_000",
        "1:30",
        "1m30s",
        "1S",
        "1w",
        "1y",
        "\u0661s",  # a non-ASCII digit
        "nan",
        "inf",
        "1; rm -rf x",
        True,
        False,
        None,
        [1],
        {"s": 1},
        b"1",
    ],
)
@pytest.mark.parametrize("zero", [True, False])
@pytest.mark.parametrize("days", [True, False])
def test_refused_without_naming_the_value(value: object, zero: bool, days: bool) -> None:
    with pytest.raises(ValueError) as caught:
        parse_duration(value, zero=zero, days=days)
    message = str(caught.value)
    assert len(message) < 200
    if isinstance(value, str) and len(value) > 2:
        assert value not in message
