"""interface.md, Records and logs: where state lives and who may read it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.statedir import open_state_dir, state_root


def mode(path: Path) -> int:
    return os.lstat(path).st_mode & 0o7777


def refused(*args: object) -> str:
    with pytest.raises(VerifyctlError) as raised:
        open_state_dir(*args)  # type: ignore[arg-type]
    assert raised.value.code is ErrorCode.INTERNAL
    return raised.value.message


def test_xdg_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    assert state_root() == str(tmp_path / "s" / "verifyctl")


@pytest.mark.parametrize("value", [None, "", "relative/state"])
def test_without_an_absolute_xdg_state_home(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("XDG_STATE_HOME")
    else:
        monkeypatch.setenv("XDG_STATE_HOME", value)
    assert state_root() == str(isolated_env / ".local" / "state" / "verifyctl")


def test_a_relative_home_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", "here")
    with pytest.raises(VerifyctlError) as raised:
        state_root()
    assert raised.value.code is ErrorCode.INVALID_CONFIG


@pytest.mark.parametrize("umask", [0o000, 0o777])
def test_every_directory_is_private_whatever_the_umask(tmp_path: Path, umask: int) -> None:
    root = tmp_path / "a" / "b" / "verifyctl"
    old = os.umask(umask)
    try:
        os.close(open_state_dir(root, "runs", "key"))
    finally:
        os.umask(old)
    for path in [tmp_path / "a", root.parent, root, root / "runs", root / "runs" / "key"]:
        assert mode(path) == 0o700, path
    os.close(open_state_dir(root, "runs", "key"))  # again


def test_a_readable_directory_is_tightened(tmp_path: Path) -> None:
    root = tmp_path / "verifyctl"
    root.mkdir()
    root.chmod(0o755)
    os.close(open_state_dir(root))
    assert mode(root) == 0o700


@pytest.mark.parametrize("bits", [0o770, 0o707])
def test_a_directory_others_can_write_is_refused(tmp_path: Path, bits: int) -> None:
    root = tmp_path / "verifyctl"
    root.mkdir()
    root.chmod(bits)
    assert "writable" in refused(root)


@pytest.mark.parametrize("where", ["verifyctl", "verifyctl/runs", "verifyctl/runs/key"])
def test_a_symlinked_directory_is_refused(tmp_path: Path, where: str) -> None:
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    link = tmp_path / where
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other)
    refused(tmp_path / "verifyctl", "runs", "key")
    assert os.listdir(other) == []


def test_a_symlinked_parent_of_the_state_dir_is_followed(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    os.close(open_state_dir(tmp_path / "link" / "verifyctl"))
    assert (tmp_path / "real" / "verifyctl").is_dir()


def test_a_file_in_the_way_is_refused(tmp_path: Path) -> None:
    (tmp_path / "verifyctl").write_text("")
    refused(tmp_path / "verifyctl")


def test_another_users_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    assert "another user" in refused(tmp_path / "verifyctl")


@pytest.mark.parametrize("swapped", ["parent", "verifyctl"])
def test_a_symlink_swapped_in_after_mkdir_is_not_chmodded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped: str
) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    victim.chmod(0o755)
    real = os.mkdir

    def swap(path: str, mode: int = 0o777, *, dir_fd: int | None = None) -> None:
        real(path, mode, dir_fd=dir_fd)
        if os.path.basename(path) == swapped:
            os.rmdir(path, dir_fd=dir_fd)
            os.symlink(victim, path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", swap)
    refused(tmp_path / "parent" / "verifyctl")
    assert mode(victim) == 0o755


@pytest.mark.parametrize("part", ["", ".", "..", "a/b"])
def test_a_part_is_one_plain_name(tmp_path: Path, part: str) -> None:
    with pytest.raises(ValueError):
        open_state_dir(tmp_path / "verifyctl", part)
