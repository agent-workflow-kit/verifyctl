from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.proc_util import Tracker, track_gateway

_GITCONFIG = """\
[user]
\tname = Test User
\temail = test@example.com
[init]
\tdefaultBranch = main
"""


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private HOME, XDG dirs and git config; no test reads or writes the user's. Returns HOME."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(_GITCONFIG, encoding="ascii")
    for name in list(os.environ):
        if name.startswith(("GIT_", "VERIFYCTL_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    return home


@pytest.fixture(autouse=True)
def tracker(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tracker]:
    """Records every child started through the real gateway; kills exactly those, fails on a
    leak. A test that learns of a descendant's pid records it with ``track_pid``."""
    t = Tracker()
    track_gateway(t, monkeypatch)
    yield t
    leaked = t.teardown()
    assert not leaked, f"processes outlived the test (killed by their recorded handle): {leaked}"
