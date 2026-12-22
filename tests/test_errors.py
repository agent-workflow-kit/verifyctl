import pytest

from tests import schema_util
from verifyctl.errors import ErrorCode, RefusalReason, VerifyctlError


def test_codes_and_reasons_are_those_of_the_schema() -> None:
    fields = schema_util.load("cli/error")["properties"]["error"]["properties"]
    assert [c.value for c in ErrorCode] == fields["code"]["enum"]
    assert [r.value for r in RefusalReason] == fields["reason"]["enum"]


def test_a_reason_goes_with_refused_only() -> None:
    error = VerifyctlError(ErrorCode.REFUSED, "held", RefusalReason.BUSY)
    assert (error.code, error.reason, str(error)) == ("refused", "busy", "held")
    with pytest.raises(ValueError):
        VerifyctlError(ErrorCode.REFUSED, "no reason")
    with pytest.raises(ValueError):
        VerifyctlError(ErrorCode.USAGE, "m", RefusalReason.BUSY)


def test_the_envelope_is_valid_without_lone_surrogates() -> None:
    error = VerifyctlError(ErrorCode.NOT_FOUND, "no file \udcff")
    document = error.envelope()
    schema_util.assert_valid("cli/error", document)
    assert document["error"]["message"] == "no file \ufffd"


def test_holder_details_are_in_the_envelope_and_the_schema() -> None:
    holder = {"run_id": "20261221T140000Z-k3m7qa", "session_id": 4242, "alive": True}
    error = VerifyctlError(
        ErrorCode.REFUSED, "held", RefusalReason.STALE_STEP, details={"holder": holder}
    )
    document = error.envelope()
    assert document["error"]["details"] == {"holder": holder}
    schema_util.assert_valid("cli/error", document)


def test_an_envelope_without_details_has_no_details_key() -> None:
    document = VerifyctlError(ErrorCode.REFUSED, "held", RefusalReason.BUSY).envelope()
    assert "details" not in document["error"]


def test_details_go_only_with_busy_and_stale_step() -> None:
    holder = {"run_id": None, "session_id": None, "alive": True}
    with pytest.raises(ValueError):
        VerifyctlError(ErrorCode.USAGE, "m", details={"holder": holder})
    with pytest.raises(ValueError):
        VerifyctlError(
            ErrorCode.REFUSED, "m", RefusalReason.UNTRUSTED_TREE, details={"holder": holder}
        )


@pytest.mark.parametrize(
    "details",
    [
        {"holder": {"run_id": "not a run id", "session_id": None, "alive": True}},
        {"holder": {"run_id": None, "session_id": 1, "alive": True}},
        {"holder": {"run_id": None, "session_id": None, "alive": False}},
        {"holder": {"run_id": None, "session_id": None}},
        {"holder": {"run_id": None, "session_id": None, "alive": True, "x": 1}},
        {"other": 1},
        {},
    ],
)
def test_the_schema_rejects_malformed_details(details: dict[str, object]) -> None:
    document = VerifyctlError(ErrorCode.REFUSED, "held", RefusalReason.BUSY).envelope()
    document["error"]["details"] = details
    assert schema_util.errors("cli/error", document)


def test_the_schema_rejects_details_on_other_errors() -> None:
    document = VerifyctlError(ErrorCode.USAGE, "m").envelope()
    document["error"]["details"] = {"holder": {"run_id": None, "session_id": None, "alive": True}}
    assert schema_util.errors("cli/error", document)


def _stale(holder: dict[str, object]) -> dict[str, object]:
    document = VerifyctlError(ErrorCode.REFUSED, "held", RefusalReason.STALE_STEP).envelope()
    document["error"]["details"] = {"holder": holder}
    return document


def test_the_schema_accepts_a_stale_step_with_its_run_and_session() -> None:
    holder = {"run_id": "20261221T140000Z-k3m7qa", "session_id": 4242, "alive": True}
    assert not schema_util.errors("cli/error", _stale(holder))


@pytest.mark.parametrize(
    "holder",
    [
        {"run_id": None, "session_id": 4242, "alive": True},
        {"run_id": "20261221T140000Z-k3m7qa", "session_id": None, "alive": True},
        {"run_id": None, "session_id": None, "alive": True},
        {"run_id": "20261221T140000Z-k3m7qa", "session_id": 4_194_305, "alive": True},
    ],
)
def test_the_schema_rejects_a_stale_step_without_run_or_session(
    holder: dict[str, object],
) -> None:
    assert schema_util.errors("cli/error", _stale(holder))
