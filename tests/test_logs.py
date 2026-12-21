"""interface.md, Step logs and Masking. Fake tokens are joined at run time."""

from __future__ import annotations

import errno
import os
import sys
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest

from verifyctl import logs
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import SubprocessGateway, SystemClock
from verifyctl.logs import StepLog, log_name, secret_values
from verifyctl.runner import Interrupts, Step, StepContext, StepRunner, StepStatus
from verifyctl.statedir import open_state_dir

MARK = "[masked]"
KIB64 = 64 * 1024

GH = "gh" + "p_" + "A1b2C3d4" * 5
SECRET = "s3cr3t-Value-0123456789"


def render(data: bytes, *, max_bytes: int = 1 << 20, secrets: tuple[str, ...] = ()) -> str:
    log = StepLog(max_bytes, secrets)
    log.write(data)
    return log.render().data.decode("utf-8")


def clean(text: str, **kwargs: object) -> str:
    return render(text.encode("utf-8", "surrogateescape"), **kwargs)  # type: ignore[arg-type]


def body(data: bytes) -> str:
    """Without the header line."""
    text = data.decode("utf-8")
    head, _, rest = text.partition("\n")
    assert head.startswith("[verifyctl: earlier output dropped; ")
    return rest


# --- cleaning ---


def test_plain_text_tabs_and_unicode_are_kept() -> None:
    assert clean("a\tb\nhéllo 漢字 🎉\n") == "a\tb\nhéllo 漢字 🎉\n"


def test_empty_output_is_an_empty_log() -> None:
    log = StepLog(1024)
    rendered = log.render()
    assert (rendered.data, rendered.truncated) == (b"", False)


@pytest.mark.parametrize(
    "sequence",
    [
        "\x1b[31;1m",
        "\x1b[?25l",
        "\x9b0m",
        "\x1b]0;title\x07",
        "\x1b]8;;http://example.com\x1b\\",
        "\x1bP1$r\x1b\\",
        "\x1b(B",
        "\x1b7",
        "\x1bM",
    ],
)
def test_escape_sequences_are_removed(sequence: str) -> None:
    assert clean(f"a{sequence}b") == "ab"


def test_an_unterminated_string_sequence_ends_at_the_line() -> None:
    assert clean("a\x1b]0;never ends\nnext\n") == "a\nnext\n"


def test_a_lone_escape_becomes_the_replacement_character() -> None:
    assert clean("a\x1b") == "a\ufffd"


def test_carriage_returns_become_newlines() -> None:
    assert clean("10%\r20%\r\n") == "10%\n20%\n\n"


def test_every_control_and_format_character_is_replaced() -> None:
    bad = [
        chr(c)
        for c in range(sys.maxunicode + 1)
        if unicodedata.category(chr(c)) in {"Cc", "Cf", "Zl", "Zp"} and chr(c) not in "\t\n\r\x1b"
    ]
    bad = [c for c in bad if c != "\x9b" and not "\x80" <= c <= "\x9f"]
    assert clean(".".join(bad)) == ".".join("\ufffd" for _ in bad)
    c1 = [chr(c) for c in range(0x80, 0xA0)]
    assert not set(c1) & set(clean(".".join(c1)))


@pytest.mark.parametrize("char", ["\u034f", "\u115f", "\u3164", "\uffa0", "\ufe0f", "\U000e0100"])
def test_invisible_characters_are_replaced(char: str) -> None:
    assert clean(f"a{char}b") == "a\ufffdb"


def test_invalid_utf8_becomes_the_replacement_character() -> None:
    assert render(b"a\xff\xfe b\x9b \xed\xa0\x80 \xc3") == (
        "a\ufffd\ufffd b\ufffd \ufffd\ufffd\ufffd \ufffd"
    )


# --- masking ---


def test_secret_values_takes_the_named_variables_of_eight_characters_or_more() -> None:
    env = {"A": "12345678", "B": "1234567", "C": "abcdefghij", "D": ""}
    assert set(secret_values(env, ["A", "B", "D", "MISSING"])) == {"12345678"}


def test_a_value_is_masked_wherever_it_is() -> None:
    assert clean(f"x{SECRET}y {SECRET}\n", secrets=(SECRET,)) == f"x{MARK}y {MARK}\n"


def test_a_value_split_across_chunks_is_masked() -> None:
    log = StepLog(1 << 20, (SECRET,))
    for byte in f"a {SECRET} b".encode():
        log.write(bytes([byte]))
    assert log.render().data.decode() == f"a {MARK} b"


@pytest.mark.parametrize(
    "secret,output",
    [
        ("abcdefghij", "abcdefghijabcdefghij"),
        ("aaaaaaaa", "a" * 21),
        ("abababab", "ababababab"),
    ],
)
def test_overlapping_and_repeated_values_leave_nothing(secret: str, output: str) -> None:
    result = clean(f"<{output}>", secrets=(secret,))
    assert result.replace(MARK, "") == "<>"


def test_values_that_overlap_each_other_leave_nothing() -> None:
    assert clean("<abcdefghijklm>", secrets=("abcdefgh", "fghijklm")) == f"<{MARK}>"


def test_a_value_with_non_utf8_bytes_is_masked() -> None:
    value = os.fsdecode(b"pass\xff\xfeword")
    assert render(b"<pass\xff\xfeword>", secrets=secret_values({"K": value}, ["K"])) == (
        f"<{MARK}>"
    )


@pytest.mark.parametrize(
    "output",
    [
        "\x1b" + SECRET,  # the introducer would swallow the first character
        "\x1b[" + SECRET,
        "\x1b]" + SECRET,
        SECRET[:5] + "\x1b[0m" + SECRET[5:],
    ],
)
def test_escape_sequences_do_not_expose_a_value(output: str) -> None:
    result = clean(output, secrets=(SECRET,))
    assert SECRET[5:] not in result
    assert SECRET[1:] not in result


@pytest.mark.parametrize("output", ["\x1b" + GH, "\x1b[" + GH, "\x1b[31m" + GH + "\x1b[0m"])
def test_escape_sequences_do_not_expose_a_token(output: str) -> None:
    assert GH[8:] not in clean(output)


def test_a_multi_line_value_is_masked_whole_and_by_line() -> None:
    value = "first-line-of-it\nsecond-line-of-it\n"
    secrets = secret_values({"K": value}, ["K"])
    assert clean(f"<{value}>", secrets=secrets) == f"<{MARK}>"
    assert clean("> second-line-of-it\n", secrets=secrets) == f"> {MARK}\n"
    assert "of-it" not in clean(value.replace("\n", "\r\n"), secrets=secrets)


def test_a_value_holding_escapes_is_masked() -> None:
    value = "ab\x1b[1mcdefghij"
    assert "cdefghij" not in clean(f"<{value}>", secrets=(value,))


def test_a_value_holding_an_escape_is_masked_when_printed_without_it() -> None:
    assert clean("<abcdefgh>", secrets=("abcd\x1b[1mefgh",)) == f"<{MARK}>"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("printed_newline", ["\n", "\r\n"])
def test_a_multi_line_value_is_masked_whole_with_either_line_end(
    newline: str, printed_newline: str
) -> None:
    value = newline.join(["first-line-of-it", "ab", "last-line-of-it"])
    printed = printed_newline.join(["first-line-of-it", "ab", "last-line-of-it"])
    assert clean(f"<{printed}>", secrets=(value,)) == f"<{MARK}>"


@pytest.mark.parametrize(
    "token",
    [
        *(f"gh{kind}_" + "a1B2" * 5 for kind in "pousr"),
        "github_" + "pat_" + "a_1B" * 5,
        "glp" + "at-" + "a-_B" * 5,
        "s" + "k-" + "ant-api03-" + "a-_B" * 5,
        "xo" + "xb-" + "12345-abcde",
        "AK" + "IA" + "ABCDEFGH01234567",
    ],
)
def test_tokens_are_masked(token: str) -> None:
    assert clean(f"key={token} end") == f"key={MARK} end"


@pytest.mark.parametrize(
    "text",
    [
        "disk-usage-of-the-whole-volume-is-high",
        "task-runner-configuration-was-loaded",
        "my_sk-aaaaaaaaaaaaaaaaaaaaaaaaaa",
        "1gh" + "p_" + "a" * 30,
        "gh" + "p_short",
        "AK" + "IAlowercase",
        "http://example.com:8080/a@b",
        "https://user@example.com/repo.git",
        "git@example.com:org/repo.git",
        "https://hooks.slack.com/",
        "test http::header::authorization::tests::parses ... ok",
        "tests/test_authorization::test_login PASSED",
        "http://localhost:8080/?m=a@b",
        "http://localhost:8080#a@b",
        "http://[::1]:8080/a@b",
    ],
)
def test_look_alikes_are_not_masked(text: str) -> None:
    assert clean(text) == text


def test_slack_hook_path() -> None:
    url = "https://hooks.slack.com/services/" + "T000/B000/XXXXYYYY"
    assert clean(f"POST {url} failed") == (f"POST https://hooks.slack.com/services/{MARK} failed")


@pytest.mark.parametrize(
    "userinfo", ["user:hunter2", ":hunter2", "u:p@ss@w'rd", "x-access-token:abc"]
)
def test_url_userinfo_with_a_password(userinfo: str) -> None:
    assert clean(f"clone https://{userinfo}@host.example/r.git") == (
        f"clone https://{MARK}@host.example/r.git"
    )


@pytest.mark.parametrize("password", ["Ab/cd+Efgh", "Ab?cdEfgh", "Ab#cdEfgh", "/34abc:x"])
def test_url_password_holding_delimiters(password: str) -> None:
    assert clean(f"db postgres://app:{password}@db:5432/x end") == (
        f"db postgres://{MARK}@db:5432/x end"
    )


def test_many_urls_without_an_at_are_processed_in_linear_time() -> None:
    text = "://a:b/" * 30_000
    started = time.monotonic()
    assert clean(text) == text
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "line",
    [
        "Authorization: Bearer abc.def",
        "> authorization:Basic dXNlcjpwYXNz",
        "Proxy-Authorization: token abc.def",
        '{"Authorization": "Bearer abc.def"}',
        "{'Authorization': 'Bearer abc.def'}",
        "Author\x1b[1mization: Bearer abc.def",
        "HTTP_AUTHORIZATION: Bearer abc.def",
        '{\\"Authorization\\": \\"Bearer abc.def\\"}',
        '{\\\\\\"Authorization\\\\\\": \\\\\\"Bearer abc.def\\\\\\"}',
    ],
)
def test_authorization_header(line: str) -> None:
    result = clean(f"{line}\nnext line\n")
    assert "abc.def" not in result and "dXNlcjpwYXNz" not in result
    assert MARK in result and result.endswith("\nnext line\n")


def test_a_carriage_return_ends_the_authorization_value() -> None:
    assert clean("Authorization: Bearer abc.def\rprogress 100%\n") == (
        f"Authorization: {MARK}\nprogress 100%\n"
    )


def test_an_empty_authorization_header_keeps_the_next_line() -> None:
    assert clean("Authorization:\nnext\n") == "Authorization:\nnext\n"


def pem(label: str = "RSA PRIVATE KEY") -> tuple[str, str, str]:
    dashes = "-" * 5
    lines = "MIIEowIBAAKCAQEA0Zq7\n" * 3 + "c2hvcnQ=\n"
    return f"{dashes}BEGIN {label}{dashes}\n", lines, f"{dashes}END {label}{dashes}\n"


@pytest.mark.parametrize(
    "label",
    ["PRIVATE KEY", "OPENSSH PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"],
)
def test_a_private_key_block(label: str) -> None:
    begin, lines, end = pem(label)
    assert clean(f"a\n{begin}{lines}{end}b\n") == f"a\n{MARK}\nb\n"


def test_a_key_block_without_its_end() -> None:
    begin, lines, _ = pem()
    headers = "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0011\n\n"
    result = clean(f"a\n{begin}{headers}{lines}FAILED tests/test_x.py - boom\n")
    assert result == f"a\n{MARK}\nFAILED tests/test_x.py - boom\n"


def test_a_key_block_without_its_end_behind_a_line_prefix() -> None:
    begin, lines, _ = pem()
    prefixed = "".join(f"12:00 DEBUG {line}\n" for line in (begin + lines).splitlines()[:-1])
    assert "MIIE" not in clean(prefixed)


def test_two_truncated_keys() -> None:
    begin, lines, _ = pem()
    first = f"a\n{begin}{lines}FAILED one\n"
    result = clean(f"{first}{begin}{lines}FAILED two\n")
    assert result == f"a\n{MARK}\nFAILED one\n{MARK}\nFAILED two\n"
    assert clean(f"{begin}{lines}{begin}{lines}") == f"{MARK}\n{MARK}"


def test_a_key_cut_within_a_line_before_the_next_key() -> None:
    begin, lines, _ = pem()
    cut = lines + "MIIEowIBAAKCAQEA0Zq7"
    assert "MIIE" not in clean(f"{begin}{cut}{begin}{lines}")


def test_a_key_block_without_its_end_printed_as_json_array_lines() -> None:
    begin, _, _ = pem()
    lines = [begin.strip()] + ["MIIEowIBAAKCAQEA0Zq7abcd"] * 3
    printed = "".join(f'  "{line}",\n' for line in lines)
    assert "MIIE" not in clean(f"[\n{printed}")


def test_a_mention_of_the_marker_then_a_truncated_key() -> None:
    begin, lines, _ = pem()
    mention = f"looking for {begin.strip()} in the file\nnot found\n"
    result = clean(f"{mention}{begin}{lines}done: ok\n")
    assert result == f"looking for {MARK}\nnot found\n{MARK}\ndone: ok\n"


def test_output_between_a_mention_and_a_complete_key_survives() -> None:
    begin, lines, end = pem()
    result = clean(f"grep '{begin.strip()}'\nFAILED a test\n{begin}{lines}{end}b\n")
    assert result == f"grep '{MARK}\nFAILED a test\n{MARK}\nb\n"


def test_a_short_last_line_behind_a_prefix_before_the_end() -> None:
    _, lines, end = pem()
    prefixed = "".join(f"12:00:01 {line}\n" for line in (lines + end).splitlines())
    result = clean(f"reading the key\n{prefixed}b\n")
    assert result == f"reading the key\n{MARK}\nb\n"


def test_a_key_block_without_its_beginning() -> None:
    _, lines, end = pem()
    assert clean(f"reading the key:\n{lines}{end}b\n") == f"reading the key:\n{MARK}\nb\n"


def test_a_key_on_one_line() -> None:
    begin, lines, end = pem()
    escaped = (begin + lines + end).replace("\n", "\\n")
    assert "MIIE" not in clean(f'"{escaped}"\nb\n')
    assert "MIIE" not in clean((begin + lines).replace("\n", "\\n") + "\nb\n")
    assert "MIIE" not in clean((lines + end).replace("\n", "\\n") + "\nb\n")


def test_a_public_key_is_not_masked() -> None:
    dashes = "-" * 5
    text = f"{dashes}BEGIN PUBLIC KEY{dashes}\nMIIB\n{dashes}END PUBLIC KEY{dashes}\n"
    assert clean(text) == text


def test_a_long_run_of_blanks_after_a_key_beginning_is_processed_in_linear_time() -> None:
    begin, _, _ = pem()
    text = begin + " " * 200_000 + "!\n"
    started = time.monotonic()
    assert clean(text).endswith("!\n")
    assert time.monotonic() - started < 5


# --- size ---


def test_the_end_is_kept_from_a_line_start() -> None:
    log = StepLog(1024)
    data = b"".join(b"line %05d\n" % i for i in range(1000))
    log.write(data)
    rendered = log.render()
    assert rendered.truncated
    assert rendered.data.startswith(
        b"[verifyctl: earlier output dropped; %d bytes received]\nline " % len(data)
    )
    kept = body(rendered.data)
    assert kept.endswith("line 00999\n") and len(kept.encode()) <= 1024
    assert len(kept.encode()) > 1024 - 11


def test_the_header_counts_the_bytes_the_raw_buffer_dropped() -> None:
    log = StepLog(1024)
    log.write(b"x" * 200_000)
    assert log.render().data.startswith(
        b"[verifyctl: earlier output dropped; 200000 bytes received]\n"
    )


def test_write_does_not_process_the_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object) -> str:
        raise AssertionError("output processed inside write")

    monkeypatch.setattr(logs, "_process", fail)
    log = StepLog(1024, (SECRET,))
    log.write(SECRET.encode())
    log.write(b"x" * (1024 + KIB64 + 1))
    log.write(SECRET.encode())


def test_exactly_the_limit_is_not_truncated() -> None:
    log = StepLog(1024)
    log.write(b"x" * 1024)
    assert log.render() == logs.Rendered(b"x" * 1024, False)


def test_a_line_start_exactly_at_the_cut_is_taken() -> None:
    log = StepLog(1024)
    log.write(b"a\n" + b"b" * 1024)
    assert body(log.render().data) == "b" * 1024


@pytest.mark.parametrize("tail", [b"", b"\n"])
def test_one_huge_line_keeps_the_end(tail: bytes) -> None:
    log = StepLog(1024)
    for _ in range(50):
        log.write(b"y" * 4096)
    log.write(b"THE END" + tail)
    rendered = log.render()
    assert rendered.truncated
    kept = body(rendered.data)
    assert len(kept) == 1024 and kept.endswith("THE END" + tail.decode())


@pytest.mark.parametrize("tail", ["\r\n", "\n\n", "\n   \n"])
def test_a_long_line_followed_by_blank_lines_keeps_its_end(tail: str) -> None:
    log = StepLog(1024)
    log.write(b"y" * 4096 + b"THE END" + tail.encode())
    kept = body(log.render().data)
    assert len(kept) == 1024 and "yTHE END" in kept


def test_the_cut_is_at_a_character_boundary() -> None:
    log = StepLog(1024)
    log.write("é".encode() * 2000 + b"x")
    kept = body(log.render().data)
    assert kept == "é" * 511 + "x"


def test_the_raw_buffer_is_bounded() -> None:
    log = StepLog(1024)
    for _ in range(100):
        log.write(b"z" * 10_000)
    assert log.buffered == 1024 + KIB64
    log.write(b"w" * 200_000)
    assert log.buffered == 1024 + KIB64


@pytest.mark.parametrize("cut", [1, 7, 20])
def test_a_value_cut_by_the_raw_buffer_does_not_appear(cut: int) -> None:
    # The buffer starts inside the value, and escapes shrink everything after it, so the
    # remains would be within the last log_max_bytes.
    filler = b"\x1b[0m" * (KIB64 // 4)
    rest = SECRET[cut:].encode() + filler
    rest += b"\x1b[0m" * ((1024 + KIB64 - len(rest)) // 4)
    rest += b"." * (1024 + KIB64 - len(rest))
    log = StepLog(1024, (SECRET,))
    log.write(SECRET[:cut].encode() + rest)
    rendered = log.render()
    assert rendered.truncated
    assert SECRET[cut:][-3:] not in rendered.data.decode()


def test_a_value_cut_by_the_raw_buffer_when_masking_shortened_it() -> None:
    size = 1024 + KIB64
    # One mask replaces nearly the whole buffer, so little enough follows the remains of the
    # cut value for them to be within the last log_max_bytes.
    long_value = "v" * (size - len(SECRET[4:]) - 500)
    rest = SECRET[4:] + long_value + "." * 500
    log = StepLog(1024, (SECRET, long_value))
    log.write((SECRET[:4] + rest).encode())
    kept = body(log.render().data)
    assert SECRET[-6:] not in kept
    assert kept.endswith("...")


def test_the_first_64_kib_of_a_dropped_buffer_are_discarded() -> None:
    size = 100_000 + KIB64
    data = bytearray(b"." * (size + 10))
    data[10 + KIB64 - 5 : 10 + KIB64] = b"FIRST"
    data[10 + KIB64 : 10 + KIB64 + 4] = b"KEPT"
    log = StepLog(100_000)
    log.write(bytes(data))
    kept = body(log.render().data)
    assert kept.startswith("KEPT") and "FIRST" not in kept


def test_nothing_is_discarded_when_the_raw_buffer_dropped_nothing() -> None:
    log = StepLog(1024)
    log.write(b"start " + b"\x1b[0m" * 1000 + b"end")
    assert log.render().data == b"start end"


def test_a_mask_across_the_64_kib_mark_is_dropped_whole() -> None:
    data = bytearray(b"." * (100_000 + KIB64 + 1))
    at = 1 + KIB64 - 10
    data[at : at + len(SECRET)] = SECRET.encode()
    log = StepLog(100_000, (SECRET,))
    log.write(bytes(data))
    kept = body(log.render().data)
    assert set(kept) == {"."}


def test_the_mark_does_not_split_a_character() -> None:
    # The mark is after two of the four bytes of the character.
    rest = 100_000 - 2
    data = b"x" * 10 + b"." * (KIB64 - 2) + "🎉".encode() + b"K" * rest
    log = StepLog(100_000)
    log.write(data)
    assert body(log.render().data) == "K" * rest


def test_a_run_of_continuation_bytes_at_the_mark_is_kept() -> None:
    log = StepLog(1024)
    log.write(b"\x80" * (1024 + KIB64 + 10))
    kept = body(log.render().data)
    assert kept and set(kept) == {"\ufffd"}


# --- the file ---


@pytest.fixture
def run_dir(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    path = tmp_path / "state" / "runs" / "key" / "id"
    fd = open_state_dir(tmp_path / "state", "runs", "key", "id")
    yield fd, path
    os.close(fd)


def test_the_log_file_holds_only_processed_output(run_dir: tuple[int, Path]) -> None:
    fd, path = run_dir
    log = StepLog(1024, (SECRET,))
    log.write(f"\x1b[1m{SECRET}\n".encode())
    old = os.umask(0o777)  # would take every bit of the mode
    try:
        saved = log.save(fd, str(path), log_name(1, "unit"))
    finally:
        os.umask(old)
    assert saved.path == str(path / "001-unit.log") and saved.truncated is False
    assert Path(saved.path).read_bytes() == f"{MARK}\n".encode()
    assert os.stat(saved.path).st_mode & 0o777 == 0o600
    assert os.listdir(path) == ["001-unit.log"]


def test_log_name() -> None:
    assert log_name(7, "a.b_c-d") == "007-a.b_c-d.log"
    assert log_name(1234, "x") == "1234-x.log"
    for name in ["", "../x", "a/b", "a\0b", "a\n", ".hidden", "a" * 65]:
        with pytest.raises(ValueError):
            log_name(1, name)


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling"])
def test_an_existing_log_path_is_not_written_through(
    run_dir: tuple[int, Path], tmp_path: Path, kind: str
) -> None:
    fd, path = run_dir
    target = tmp_path / "victim"
    if kind == "file":
        (path / "001-a.log").write_text("mine")
    else:
        if kind == "symlink":
            target.write_text("mine")
        (path / "001-a.log").symlink_to(target)
    log = StepLog(1024)
    log.write(b"output")
    with pytest.raises(VerifyctlError) as raised:
        log.save(fd, str(path), "001-a.log")
    assert raised.value.code is ErrorCode.INTERNAL
    assert "output" not in raised.value.message
    if kind == "file":
        assert (path / "001-a.log").read_text() == "mine"
    elif kind == "symlink":
        assert target.read_text() == "mine"
    else:
        assert not target.exists()


def test_a_full_disk_leaves_no_partial_log(
    run_dir: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fd, path = run_dir
    real = os.write
    calls: list[int] = []

    def full(target: int, data: bytes) -> int:
        calls.append(target)
        if len(calls) == 1:
            return real(target, data[:3])  # a short write, then no room
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(logs, "_write", full)
    log = StepLog(1024)
    log.write(b"output")
    with pytest.raises(VerifyctlError) as raised:
        log.save(fd, str(path), "001-a.log")
    assert raised.value.code is ErrorCode.INTERNAL
    assert os.listdir(path) == []


def test_a_failed_close_leaves_no_log(
    run_dir: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fd, path = run_dir
    real = os.close
    closed: list[int] = []

    def fail(target: int) -> None:
        closed.append(target)
        real(target)
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(logs, "_close", fail)
    log = StepLog(1024)
    log.write(b"output")
    with pytest.raises(VerifyctlError) as raised:
        log.save(fd, str(path), "001-a.log")
    assert raised.value.code is ErrorCode.INTERNAL
    assert os.listdir(path) == []
    assert len(closed) == 1


def test_short_writes_are_completed(
    run_dir: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    fd, path = run_dir
    real = os.write
    monkeypatch.setattr(logs, "_write", lambda target, data: real(target, data[:2]))
    log = StepLog(1024)
    log.write(b"abcdefg")
    assert Path(log.save(fd, str(path), "001-a.log").path).read_bytes() == b"abcdefg"


# --- with the runner ---


def test_a_timed_out_step_still_gets_its_log(tmp_path: Path, run_dir: tuple[int, Path]) -> None:
    fd, path = run_dir
    log = StepLog(1024, (SECRET,))
    code = (
        "import os,sys,time\n"
        f"os.write(1, {SECRET[:6]!r}.encode()); time.sleep(0.05)\n"
        f"os.write(2, {SECRET[6:]!r}.encode() + b' on stderr\\n')\n"
        "time.sleep(60)\n"
    )
    context = StepContext(str(tmp_path), "id", "lite", "", str(tmp_path / "changed"), ())
    with Interrupts() as interrupts:
        runner = StepRunner(
            SubprocessGateway(), SystemClock(), interrupts, env=os.environ, kill_grace=1
        )
        result = runner.run(Step("a", [sys.executable, "-c", code], 2), context, sink=log.write)
    assert result.status is StepStatus.TIMEOUT
    saved = log.save(fd, str(path), "001-a.log")
    assert Path(saved.path).read_text() == f"{MARK} on stderr\n"


def test_a_value_equal_to_the_replacement_does_not_loop() -> None:
    assert clean("[masked]", secrets=("[masked]",)) == MARK
