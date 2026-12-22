"""``changed_files`` in the run result, the record and the dry run (interface.md, Changed files in
the result): the path text rule, the bounds, and the fields end to end with real git."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.git_util import commit_all, git
from tests.run_util import project, stored, verify
from verifyctl import changes

FFFD = "\ufffd"
ONE = "version: 1\nlite:\n  - run: [sh, -c, 'echo hello']\n"


def shown(*paths: bytes) -> changes.ShownPaths:
    return changes.shown_paths(paths)


# --- the path text rule ---


def test_a_plain_path_is_shown_as_it_is() -> None:
    result = shown(b"a/b.py", "caf\u00e9/\u65e5\u672c.txt".encode(), b"sub/")
    assert result.files == ["a/b.py", "caf\u00e9/\u65e5\u672c.txt", "sub/"]
    assert (result.truncated, result.altered) == (False, 0)


@pytest.mark.parametrize(
    "raw, text",
    [
        (b"new\nline", f"new{FFFD}line"),
        (b"tab\there", f"tab{FFFD}here"),
        (b"cr\rhere", f"cr{FFFD}here"),
        (b"nul\x00here", f"nul{FFFD}here"),
        (b"del\x7fhere", f"del{FFFD}here"),
        (b"c1\xc2\x85here", f"c1{FFFD}here"),
        (b"bad\xff\xfename", f"bad{FFFD}{FFFD}name"),
        (b"lone\x80", f"lone{FFFD}"),
        ("rtl\u202eover".encode(), f"rtl{FFFD}over"),
        ("zw\u200bsp\u2060ace".encode(), f"zw{FFFD}sp{FFFD}ace"),
        ("bom\ufeffx".encode(), f"bom{FFFD}x"),
        # a surrogate encoded as UTF-8 is not UTF-8: three invalid bytes
        (b"s\xed\xa0\x80x", f"s{FFFD}{FFFD}{FFFD}x"),
    ],
)
def test_unsafe_characters_become_one_replacement_each(raw: bytes, text: str) -> None:
    result = shown(raw)
    assert result.files == [text]
    assert result.altered == 1


def test_an_escape_sequence_is_not_removed_only_its_control_character_is() -> None:
    result = shown(b"a\x1b[31mred\x1b]0;title\x07z")
    assert result.files == [f"a{FFFD}[31mred{FFFD}]0;title{FFFD}z"]
    assert result.altered == 1


def test_a_replacement_character_already_in_the_name_is_not_an_alteration() -> None:
    result = shown(f"a{FFFD}b".encode())
    assert result.files == [f"a{FFFD}b"] and result.altered == 0


def test_two_altered_paths_can_look_equal_and_both_are_counted() -> None:
    result = shown(b"x\ny", b"x\ty", b"plain")
    assert result.files == [f"x{FFFD}y", f"x{FFFD}y", "plain"]
    assert result.altered == 2


def test_the_output_is_always_valid_json_text() -> None:
    raw = bytes(range(256)) + b"\xed\xa0\x80\xf4\x90\x80\x80"
    text = shown(raw).files[0]
    assert json.loads(json.dumps(text)) == text
    text.encode("utf-8")  # no lone surrogate left


# --- the bounds ---


def test_a_long_path_is_cut_at_512_bytes_at_a_character_boundary() -> None:
    assert shown(b"n" * 512).files == ["n" * 512] and shown(b"n" * 512).altered == 0
    cut = shown(b"n" * 513)
    assert cut.files == ["n" * 512] and cut.altered == 1 and not cut.truncated
    # the 512th byte falls inside a three-byte character: the whole character goes
    text = shown(("a" * 511 + "\u65e5").encode()).files[0]
    assert text == "a" * 511
    assert len(shown(("\u65e5" * 400).encode()).files[0].encode()) <= 512


def test_the_cut_counts_bytes_of_the_text_shown() -> None:
    # 200 invalid bytes show as 600 bytes of text: cut at 512 (170 characters)
    text = shown(b"\xff" * 200).files[0]
    assert len(text.encode()) <= 512 and set(text) == {FFFD}


def test_at_most_200_paths() -> None:
    paths = [f"f{i:03}".encode() for i in range(201)]
    result = changes.shown_paths(paths)
    assert result.files == [p.decode() for p in paths[:200]] and result.truncated
    exact = changes.shown_paths(paths[:200])
    assert len(exact.files) == 200 and not exact.truncated


def test_at_most_16384_bytes_of_path_text_and_the_list_is_a_prefix() -> None:
    paths = [b"%03d" % i + b"x" * 497 for i in range(40)]  # 500 bytes each
    result = changes.shown_paths(paths)
    assert len(result.files) == 32 and result.truncated  # 32 * 500 = 16000, 33 * 500 > 16384
    assert result.files == [p.decode() for p in paths[:32]]
    assert sum(len(f.encode()) for f in result.files) <= 16384


def test_the_byte_total_can_be_met_exactly() -> None:
    paths = [b"a" * 512] * 32  # exactly 16384
    result = changes.shown_paths(paths)
    assert len(result.files) == 32 and not result.truncated
    assert changes.shown_paths([*paths, b"b"]).truncated


def test_altered_counts_only_listed_paths() -> None:
    paths = [b"a\nb"] * 5 + [b"c" * 512] * 40
    result = changes.shown_paths(paths)
    assert result.truncated and result.altered == 5


def test_no_paths() -> None:
    result = changes.shown_paths([])
    assert (result.files, result.truncated, result.altered) == ([], False, 0)


# --- end to end ---


def test_the_result_the_record_and_the_list_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE, files={"keep": "k\n", "gone": "g\n", "old": "o\n"})
    (repo / "keep").write_text("changed\n")
    (repo / "gone").unlink()
    git(repo, "mv", "old", "renamed")
    (repo / "new").mkdir()
    (repo / "new" / "untracked").write_text("u\n")
    document, _ = verify(capsys, "run", "--tier", "lite")
    expected = ["gone", "keep", "new/untracked", "old", "renamed"]
    assert document["changed_files"] == expected
    assert document["changed_count"] == 5
    assert (document["changed_files_truncated"], document["changed_files_altered"]) == (False, 0)
    record = stored(document["run_id"])
    for key in ("changed_files", "changed_files_truncated", "changed_files_altered"):
        assert record[key] == document[key]


def test_a_clean_tree_with_scope_all_lists_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, ONE)
    document, _ = verify(capsys, "run", "--tier", "lite", "--scope", "all")
    assert document["changed_files"] == []
    assert (document["changed_files_truncated"], document["changed_files_altered"]) == (False, 0)


def test_no_changes_has_an_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, ONE)
    document, _ = verify(capsys, "run", "--tier", "lite", code=None)
    assert document["reason"] == "no_changes"
    assert document["changed_files"] == [] and document["changed_files_altered"] == 0


def test_nothing_declared_has_a_null_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project(tmp_path, monkeypatch, None)
    document, _ = verify(capsys, "run", "--tier", "lite", code=None)
    assert document["changed_count"] is None
    assert document["changed_files"] is None
    assert (document["changed_files_truncated"], document["changed_files_altered"]) == (False, 0)


def test_hostile_names_are_shown_one_for_one_and_the_exact_bytes_stay_in_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "seen"
    step = f"[sh, -c, 'cp \"$VERIFYCTL_CHANGED_FILES\" {out}']"
    repo = project(tmp_path, monkeypatch, "version: 1\nlite:\n  - run: " + step + "\n")
    top = os.fsencode(repo)
    names = [b"new\nline", b"tab\there", b"bad\xff\xfe", b"esc\x1b[31m", "x\u202ey".encode(), b"ok"]
    for name in names:
        with open(top + b"/" + name, "wb") as file:
            file.write(b"x")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert sorted(document["changed_files"]) == sorted(
        [
            f"new{FFFD}line",
            f"tab{FFFD}here",
            f"bad{FFFD}{FFFD}",
            f"esc{FFFD}[31m",
            f"x{FFFD}y",
            "ok",
        ]
    )
    assert document["changed_files_altered"] == 5
    assert set(out.read_bytes().split(b"\0")[:-1]) == set(names)
    assert stored(document["run_id"])["changed_files"] == document["changed_files"]


def test_more_than_200_files_are_bounded_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    for i in range(205):
        (repo / f"f{i:03}").write_text("x")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["changed_count"] == 205
    assert document["changed_files"] == [f"f{i:03}" for i in range(200)]
    assert document["changed_files_truncated"] is True


def test_many_long_paths_stop_at_the_byte_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    for i in range(40):
        (repo / (f"{i:02}" + "n" * 200)).write_text("x")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["changed_count"] == 40
    assert len(document["changed_files"]) == 40  # 40 * 202 = 8080 bytes: all fit
    assert document["changed_files_truncated"] is False
    for i in range(40):
        (repo / "d" / f"{i:02}" / ("m" * 250)).parent.mkdir(parents=True, exist_ok=True)
        (repo / "d" / f"{i:02}" / ("m" * 250)).write_text("x")
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["changed_files_truncated"] is True
    assert sum(len(f.encode()) for f in document["changed_files"]) <= 16384


def test_a_nested_repository_keeps_its_trailing_slash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    inner = repo / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "f").write_text("x")
    commit_all(inner)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert document["changed_files"] == ["inner/"]


def test_the_dry_run_has_the_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE)
    (repo / "a\nb").write_text("x")
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run")
    assert document["dry_run"] is True
    assert document["changed_files"] == [f"a{FFFD}b"]
    assert (document["changed_files_truncated"], document["changed_files_altered"]) == (False, 1)
