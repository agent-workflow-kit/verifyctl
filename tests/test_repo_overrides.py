"""Per-repository overrides (#79): ``log_max_bytes``, ``kill_grace`` and ``extra_drop_env``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.run_util import ID, configure, project, verify
from verifyctl import config as config_module
from verifyctl.errors import ErrorCode, VerifyctlError


def load(document: dict[str, Any], base: Path) -> config_module.Config:
    path = base / "c.yaml"
    path.write_text(json.dumps(document), encoding="utf-8")
    return config_module.load_config(str(path))


def touch(repo: Path) -> None:
    (repo / "new.txt").write_text("x\n", encoding="utf-8")


# --- the loader ---


def test_a_repo_value_replaces_the_global_one(tmp_path: Path) -> None:
    document = {
        "kill_grace": "10s",
        "log_max_bytes": 4096,
        "drop_env": ["A"],
        "repos": {
            ID: {"kill_grace": "30s", "log_max_bytes": 8192, "extra_drop_env": ["B"]},
            "github.com/example/other": {"enabled": True},
        },
    }
    schema_util.assert_valid("config", document)
    loaded = load(document, tmp_path)
    assert (loaded.kill_grace_for(ID), loaded.log_max_bytes_for(ID)) == (30.0, 8192)
    assert loaded.drop_env_for(ID) == ["A", "B"]
    other = "github.com/example/other"
    assert (loaded.kill_grace_for(other), loaded.log_max_bytes_for(other)) == (10.0, 4096)
    assert loaded.drop_env_for(other) == ["A"]
    assert (loaded.kill_grace_for(None), loaded.drop_env_for(None)) == (10.0, ["A"])


def test_extra_drop_env_only_adds_and_has_no_duplicates(tmp_path: Path) -> None:
    loaded = load(
        {"drop_env": ["A", "B"], "repos": {ID: {"extra_drop_env": ["B", "C", "C"]}}}, tmp_path
    )
    assert loaded.drop_env_for(ID) == ["A", "B", "C"]
    assert loaded.drop_env == ["A", "B"]  # the global list is untouched


def test_the_overrides_are_not_inherited_from_repo_defaults(tmp_path: Path) -> None:
    for key, value in (("log_max_bytes", 2048), ("kill_grace", "5s"), ("extra_drop_env", ["A"])):
        document = {"repo_defaults": {key: value}}
        assert schema_util.errors("config", document)
        with pytest.raises(VerifyctlError) as caught:
            load(document, tmp_path)
        assert caught.value.code is ErrorCode.INVALID_CONFIG


def test_drop_ins_merge_the_overrides_as_other_keys(tmp_path: Path) -> None:
    (tmp_path / "config.d").mkdir()
    (tmp_path / "config.d" / "a.yaml").write_text(
        f"repos:\n  {ID}:\n    extra_drop_env: [Z]\n    kill_grace: 20s\n", encoding="utf-8"
    )
    (tmp_path / "config.d" / "b.yaml").write_text(
        f"repos:\n  {ID}:\n    kill_grace: 40s\n", encoding="utf-8"
    )
    base = {
        "kill_grace": "10s",
        "repos": {ID: {"extra_drop_env": ["A", "B"], "log_max_bytes": 4096, "kill_grace": "10s"}},
    }
    loaded = load(base, tmp_path)
    assert loaded.drop_env_for(ID) == ["Z"]  # a list is replaced
    assert loaded.kill_grace_for(ID) == 40.0  # a later drop-in overrides an earlier one
    assert loaded.log_max_bytes_for(ID) == 4096  # an unrelated base key of the entry survives


BAD = [
    ("log_max_bytes", 1023),
    ("log_max_bytes", 1_000_000_000_001),
    ("log_max_bytes", 2048.5),
    ("log_max_bytes", "2048"),
    ("log_max_bytes", True),
    ("log_max_bytes", None),
    ("kill_grace", 0),
    ("kill_grace", -1),
    ("kill_grace", "1h"),
    ("kill_grace", "soon"),
    ("kill_grace", 1_000_000_001),
    ("kill_grace", None),
    ("extra_drop_env", "A"),
    ("extra_drop_env", [""]),
    ("extra_drop_env", ["A=B"]),
    ("extra_drop_env", ["A\u0000"]),
    ("extra_drop_env", [1]),
    ("extra_drop_env", [None]),
    ("extra_drop_env", None),
]


@pytest.mark.parametrize(("key", "value"), BAD)
def test_a_bad_value_is_refused_by_loader_and_schema(key: str, value: Any, tmp_path: Path) -> None:
    document = {"repos": {ID: {key: value}}}
    assert schema_util.errors("config", document)
    with pytest.raises(VerifyctlError) as caught:
        load(document, tmp_path)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert key in str(caught.value)


@pytest.mark.parametrize(
    "key,value",
    [
        ("max_attempts", 2),
        ("lock_wait", "5s"),
        ("retention", "1d"),
        ("mask_env", ["A"]),
        ("git_bin", "/usr/bin/git"),
        ("tier", "lite"),
        ("default_tier", "lite"),
        ("deadline", "5m"),
        ("default_deadline", "5m"),
        ("hook_timeout", "5s"),
        ("drop_env", ["A"]),  # additions only: no key that replaces the global list
    ],
)
def test_the_rejected_overrides_stay_rejected(key: str, value: Any, tmp_path: Path) -> None:
    document = {"repos": {ID: {key: value}}}
    assert schema_util.errors("config", document)
    with pytest.raises(VerifyctlError) as caught:
        load(document, tmp_path)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert key in str(caught.value)


def test_max_parallel_is_accepted_per_repo_with_the_bounds_of_the_global_key(
    tmp_path: Path,
) -> None:
    ok = {"max_parallel": 3, "repos": {ID: {"max_parallel": 16}}}
    schema_util.assert_valid("config", ok)
    assert load(ok, tmp_path).max_parallel_for(ID) == 16
    for bad in (0, 17):
        document = {"repos": {ID: {"max_parallel": bad}}}
        assert schema_util.errors("config", document)
        with pytest.raises(VerifyctlError):
            load(document, tmp_path)


def test_a_hard_limit_of_the_global_key_applies_to_the_override_too(tmp_path: Path) -> None:
    ok = {"repos": {ID: {"log_max_bytes": 1024}}}
    schema_util.assert_valid("config", ok)
    assert load(ok, tmp_path).log_max_bytes_for(ID) == 1024
    top = {"repos": {ID: {"log_max_bytes": 1_000_000_000_000, "kill_grace": 1_000_000_000}}}
    schema_util.assert_valid("config", top)
    load(top, tmp_path)


def test_an_unbound_entry_under_require_clone_counts_as_absent(tmp_path: Path) -> None:
    repos = {
        ID: {"enabled": True, "log_max_bytes": 8192, "kill_grace": "30s", "extra_drop_env": ["B"]}
    }
    base = {"kill_grace": "10s", "log_max_bytes": 4096, "drop_env": ["A"], "repos": repos}
    open_ = load(base, tmp_path)
    assert open_.drop_env_for(ID) == ["A", "B"]
    closed = load({**base, "repo_defaults": {"require_clone": True}}, tmp_path)
    assert closed.drop_env_for(ID) == ["A"]
    assert (closed.kill_grace_for(ID), closed.log_max_bytes_for(ID)) == (10.0, 4096)
    bound = {ID: {**repos[ID], "clone": str(tmp_path)}}
    still = load({**base, "repos": bound, "repo_defaults": {"require_clone": True}}, tmp_path)
    assert still.drop_env_for(ID) == ["A", "B"]


# --- the effects of a run ---

TWO = """\
version: 1
lite:
  - {name: one, run: ['true'], timeout: 60s}
  - {name: two, run: ['true'], timeout: 30s}
"""


def test_the_time_bound_follows_the_repo_kill_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, TWO, kill_grace="4s", lock_wait="20s")
    configure({ID: {"enabled": True, "kill_grace": "30s"}}, kill_grace="4s", lock_wait="20s")
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite", "--dry-run")
    assert document["time_bound"]["stop_s"] == 2 * (30 + 5 + 2)
    assert document["time_bound"]["total_s"] == 90 + 74 + 20


ONE_LOUD = json.dumps(
    {"version": 1, "lite": [{"run": ["sh", "-c", "yes xxxxxxxxxxxxxxxx | head -c 100000"]}]}
)


def test_the_log_is_capped_at_the_repo_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = project(tmp_path, monkeypatch, ONE_LOUD, log_max_bytes=2048)
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    small = len(Path(document["steps"][0]["log"]).read_bytes())
    assert document["steps"][0]["truncated"] and small < 2048 + 200
    configure({ID: {"enabled": True, "log_max_bytes": 20000}}, log_max_bytes=2048)
    document, _ = verify(capsys, "run", "--tier", "lite")
    big = len(Path(document["steps"][0]["log"]).read_bytes())
    assert 20000 <= big < 20000 + 200


ENV = json.dumps(
    {
        "version": 1,
        "lite": [
            {
                "name": "env",
                "run": ["sh", "-c", 'echo "[${GLOBAL_V-gone}][${EXTRA_V-gone}][${KEPT_V-gone}]"'],
            }
        ],
    }
)


def test_extra_drop_env_is_withheld_from_steps_with_the_global_list_still_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GLOBAL_V", "g")
    monkeypatch.setenv("EXTRA_V", "e")
    monkeypatch.setenv("KEPT_V", "k")
    repo = project(tmp_path, monkeypatch, ENV, drop_env=["GLOBAL_V"])
    touch(repo)
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert Path(document["steps"][0]["log"]).read_text() == "[gone][e][k]\n"
    digest_before = document["declaration"]["digest"]
    configure({ID: {"enabled": True, "extra_drop_env": ["EXTRA_V"]}}, drop_env=["GLOBAL_V"])
    document, _ = verify(capsys, "run", "--tier", "lite")
    assert Path(document["steps"][0]["log"]).read_text() == "[gone][gone][k]\n"
    assert document["declaration"]["digest"] != digest_before  # the effective drop_env counts


def test_a_bound_entry_under_require_clone_withholds_its_extra_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EXTRA_V", "e")
    repo = project(tmp_path, monkeypatch, ENV)
    touch(repo)
    entry = {"enabled": True, "extra_drop_env": ["EXTRA_V"], "clone": str(repo)}
    configure({ID: entry}, repo_defaults={"require_clone": True})
    document, _ = verify(capsys, "run", "--tier", "lite")
    # EXTRA_V is withheld; the unbound twin of this entry gets none (config-level test above)
    assert Path(document["steps"][0]["log"]).read_text() == "[gone][gone][gone]\n"


def test_an_unbound_entry_under_require_clone_is_treated_as_absent_in_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("EXTRA_V", "e")
    repo = project(tmp_path, monkeypatch, ENV)
    touch(repo)
    entry = {"enabled": True, "extra_drop_env": ["EXTRA_V"]}  # no clone: unbound
    configure({ID: entry}, repo_defaults={"require_clone": True})
    document, err = verify(capsys, "run", "--tier", "lite", code=None)
    # the entry counts as absent: the tree has no repo id, nothing is enabled and no step runs,
    # so its extra_drop_env withholds nothing (the bound twin above is the reliable form)
    assert (document["result"], document["reason"]) == ("not_declared", "not_enabled")
    assert document["steps"] == [] and "no repo id" in err
