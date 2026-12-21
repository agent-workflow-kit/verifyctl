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
