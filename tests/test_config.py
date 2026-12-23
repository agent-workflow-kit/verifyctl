from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests import schema_util
from verifyctl import config, yamlio
from verifyctl.errors import ErrorCode, VerifyctlError

ROOT = Path(__file__).resolve().parent.parent
REMOTE = "github.com/example/shop"

DEFAULT_MASK = [
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GITLAB_TOKEN",
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
]


@pytest.fixture
def home(isolated_env: Path) -> Path:
    return isolated_env


@pytest.fixture
def base(home: Path) -> Path:
    directory = home / ".config" / "verifyctl"
    directory.mkdir(parents=True)
    return directory


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def refused(flag: str | None = None) -> str:
    with pytest.raises(VerifyctlError) as caught:
        config.load_config(flag)
    assert caught.value.code is ErrorCode.INVALID_CONFIG
    assert caught.value.exit_code == 2
    return caught.value.message


def problem(path: Path) -> str:
    """The refusal without the file it names: tmp_path holds the test name and parameters."""
    message = refused()
    prefix = f"{path}: "
    assert message.startswith(prefix), message
    return message.removeprefix(prefix)


def enabled(loaded: config.Config) -> list[str]:
    return sorted(k for k, v in loaded.repos.items() if v.enabled)


# --- defaults and files ---


def test_no_file_is_needed_and_the_defaults_are_the_interfaces() -> None:
    loaded = config.load_config(None)
    assert loaded.step_timeout_s(None, "lite") == 600
    assert loaded.step_timeout_s(None, "full") == 7200
    assert (loaded.kill_grace, loaded.lock_wait) == (10, 60)
    assert loaded.log_max_bytes == 5_242_880
    assert loaded.retention == 30 * 86400
    assert loaded.git_bin is None
    assert loaded.mask_env == DEFAULT_MASK
    assert loaded.drop_env == []
    assert loaded.repos == {}
    assert loaded.repo(REMOTE).enabled is False
    assert loaded.repo(None).enabled is False


@pytest.mark.parametrize("text", ["", "\n", "# nothing\n", "---\n", "{}\n", "null\n"])
def test_an_empty_file(base: Path, text: str) -> None:
    write(base / "config.yaml", text)
    assert config.load_config(None).repos == {}


def test_every_key(base: Path) -> None:
    write(
        base / "config.yaml",
        f"""
step_timeout: {{lite: 30, full: 2.5m}}
kill_grace: 500ms
lock_wait: 0
log_max_bytes: 1024
retention: 12h
git_bin: /usr/bin/git
mask_env: [A]
drop_env: [B, C_2]
repos:
  {REMOTE}:
    enabled: true
    step_timeout: {{full: 45m}}
  local/notes/a.b:
    clone: ~/src/notes
    declaration: {{version: 1, lite: [{{run: [make, lint]}}]}}
""",
    )
    loaded = config.load_config(None)
    assert (loaded.kill_grace, loaded.lock_wait, loaded.log_max_bytes) == (0.5, 0, 1024)
    assert (loaded.retention, loaded.git_bin) == (43200, "/usr/bin/git")
    assert (loaded.mask_env, loaded.drop_env) == (["A"], ["B", "C_2"])
    assert enabled(loaded) == [REMOTE]
    local = loaded.repo("local/notes/a.b")
    assert local.clone == os.path.join(os.environ["HOME"], "src/notes")
    assert local.declaration == {"version": 1, "lite": [{"run": ["make", "lint"]}]}
    assert loaded.declaration_file("local/notes/a.b") == str(base / "config.yaml")
    assert loaded.declaration_file(REMOTE) is None
    assert loaded.repo(REMOTE).declaration is None


def test_the_step_timeout_precedence(base: Path) -> None:
    write(
        base / "config.yaml",
        f"step_timeout: {{lite: 1m, full: 2m}}\nrepos:\n  {REMOTE}:\n"
        "    step_timeout: {full: 3m}\n",
    )
    loaded = config.load_config(None)
    assert loaded.step_timeout_s(REMOTE, "full") == 180
    assert loaded.step_timeout_s(REMOTE, "lite") == 60  # not overridden: global
    assert loaded.step_timeout_s("github.com/example/other", "full") == 120
    assert loaded.step_timeout_s(None, "full") == 120


@pytest.mark.parametrize("key", ["lock_wait", "retention"])
def test_the_rejected_keys_are_not_overridable_per_repo(base: Path, key: str) -> None:
    write(base / "config.yaml", f"repos:\n  {REMOTE}:\n    {key}: 5000\n")
    assert key in problem(base / "config.yaml")


# --- unknown keys, wrong types ---


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("nope: 1", "nope"),
        ("Repos: {}", "Repos"),
        ("enabled: true", "enabled"),
        ("step_timeout: {lit: 1}", "step_timeout.lit"),
        (f"repos: {{{REMOTE}: {{enable: true}}}}", "enable"),
        (f"repos: {{{REMOTE}: {{step_timeout: {{lit: 1}}}}}}", "step_timeout.lit"),
        ("declaration_file: x", "declaration_file"),
        (f"repos: {{{REMOTE}: {{declaration_file: x}}}}", "declaration_file"),
    ],
)
def test_unknown_keys(base: Path, text: str, named: str) -> None:
    write(base / "config.yaml", text)
    assert named in problem(base / "config.yaml")
    assert schema_util.errors("config", yaml.safe_load(text))


@pytest.mark.parametrize(
    "text",
    [
        "step_timeout: 10m",
        "step_timeout: null",
        "step_timeout: {lite: null}",
        "step_timeout: {lite: 0}",
        "step_timeout: {full: 0s}",
        "step_timeout: {full: 2h}",
        "step_timeout: {full: 1d}",
        "step_timeout: {lite: true}",
        "step_timeout: {lite: 1:30}",
        "step_timeout: {lite: 1_000}",
        "step_timeout: {lite: 0x10}",
        "step_timeout: {lite: .nan}",
        "step_timeout: {lite: .inf}",
        "kill_grace: 0",
        "kill_grace: -1",
        "kill_grace: 1h",
        "lock_wait: -1",
        "lock_wait: 1h",
        "retention: 0d",
        "retention: 1w",
        "log_max_bytes: 1023",
        "log_max_bytes: '2048'",
        "log_max_bytes: 2048.5",
        "log_max_bytes: 1023.0",
        "log_max_bytes: 1000000000001",
        "log_max_bytes: .inf",
        "log_max_bytes: .nan",
        "log_max_bytes: true",
        "log_max_bytes: null",
        "git_bin: git",
        "git_bin: ''",
        "git_bin: ~/bin/git",
        'git_bin: "/a\\0b"',
        "mask_env: A",
        "mask_env: null",
        "mask_env: [1]",
        "mask_env: ['']",
        "mask_env: ['A=b']",
        'drop_env: ["A\\0"]',
        "repos: []",
        "repos: null",
        f"repos: {{{REMOTE}: null}}",
        f"repos: {{{REMOTE}: true}}",
        f"repos: {{{REMOTE}: {{enabled: 'true'}}}}",
        f"repos: {{{REMOTE}: {{enabled: 1}}}}",
        f"repos: {{{REMOTE}: {{enabled: null}}}}",
        f"repos: {{{REMOTE}: {{declaration: null}}}}",
        f"repos: {{{REMOTE}: {{declaration: [make]}}}}",
        f"repos: {{{REMOTE}: {{declaration: make}}}}",
        f"repos: {{{REMOTE}: {{step_timeout: null}}}}",
        f"repos: {{{REMOTE}: {{step_timeout: {{full: 0}}}}}}",
        f"repos: {{{REMOTE}: {{clone: null}}}}",
    ],
)
def test_wrong_values_name_the_file_and_key(base: Path, text: str) -> None:
    write(base / "config.yaml", text)
    assert text.split(":")[0] in problem(base / "config.yaml")


def test_a_message_never_holds_the_value(base: Path) -> None:
    for text in (
        "kill_grace: hunter2secret",
        "git_bin: hunter2secret",
        "mask_env: ['hunter2=secret']",
        f"repos: {{{REMOTE}: {{enabled: hunter2secret}}}}",
        "repos: {local/a: {clone: hunter2secret}}",
        "kill_grace: !hunter2secret x",
        "kill_grace: *hunter2secret",
        "kill_grace: [hunter2secret",
        "kill_grace: !!timestamp 2026-99-99",
    ):
        write(base / "config.yaml", text)
        assert "hunter2" not in refused(), text


def test_an_h_value_says_to_use_minutes(base: Path) -> None:
    write(base / "config.yaml", "step_timeout: {full: 2h}")
    assert "use minutes" in problem(base / "config.yaml")


# --- repo keys and clone ---


@pytest.mark.parametrize(
    "key",
    [
        REMOTE,
        "github.com:2222/a",
        "gitlab.example.com/group/sub/proj",
        "local/x",
        "local/a/b-c_d.e",
        "local/...",
    ],
)
def test_accepted_repo_keys(base: Path, key: str) -> None:
    clone = "    clone: /srv/x\n" if key.startswith("local/") else "    enabled: true\n"
    write(base / "config.yaml", f'repos:\n  "{key}":\n{clone}')
    assert list(config.load_config(None).repos) == [key]


@pytest.mark.parametrize(
    "key",
    [
        "",
        "github.com",
        "github.com/",
        "GitHub.com/a/b",
        "github.com/a//b",
        "github.com/a b",
        "github.com/a/b\\n",
        "https://github.com/a/b",
        "git@github.com:a/b",
        "local",
        "local/",
        "Local/x",
        "local:22/a",
        "local/.",
        "local/..",
        "local/a/../b",
        "local/.git",
        "local/a/.git/b",
        "local/a b",
        "local/\\u00e9",
        "local/x\\n",
        "*",
    ],
)
def test_refused_repo_keys(base: Path, key: str) -> None:
    write(base / "config.yaml", f'repos:\n  "{key}":\n    clone: /srv/x\n')
    assert "repos" in problem(base / "config.yaml")
    write(base / "config.yaml", f'repos:\n  "{key}":\n    enabled: true\n')
    assert "repos" in problem(base / "config.yaml")


def test_a_local_key_requires_a_clone(base: Path) -> None:
    write(base / "config.yaml", "repos: {local/x: {enabled: true}}")
    message = problem(base / "config.yaml")
    assert "local/x" in message and "clone" in message


def test_a_remote_key_may_hold_a_clone(base: Path) -> None:
    write(base / "config.yaml", f"repos: {{{REMOTE}: {{clone: /srv/x}}}}")
    assert config.load_config(None).repo(REMOTE).clone == "/srv/x"


@pytest.mark.parametrize(
    "clone", ["", ".", "..", "src/x", "./x", "~", "~other/x", "$HOME/x", "/a\\0b"]
)
def test_a_clone_is_absolute_or_under_home(base: Path, clone: str) -> None:
    # A relative path would be resolved from wherever the command runs: inside any repository.
    write(base / "config.yaml", f'repos: {{local/x: {{clone: "{clone}"}}}}')
    assert "clone" in problem(base / "config.yaml")


def test_a_clone_need_not_exist(base: Path) -> None:
    write(base / "config.yaml", "repos: {local/x: {clone: /no/such/dir}}")
    assert config.load_config(None).repo("local/x").clone == "/no/such/dir"


# --- YAML ---


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (f"repos:\n  {REMOTE}: {{enabled: false}}\n  {REMOTE}: {{enabled: true}}\n", "duplicate"),
        (f"repos: {{{REMOTE}: {{enabled: false, enabled: true}}}}", "duplicate"),
        ("a: &x 1\n", "anchors"),
        (f"repos:\n  {REMOTE}: &e {{enabled: true}}\n  github.com/a/b: *e\n", "anchors"),
        (f"repos:\n  {REMOTE}:\n    <<: {{enabled: true}}\n", "YAML"),
        ("lock_wait: 1\n---\nlock_wait: 2\n", "document"),
        ("- a\n", "mapping"),
        ("just text", "mapping"),
        ("1: 2\n", "not a string"),
        ("? [a]\n: 1\n", "not a string"),
        ("lock_wait: !!python/name:os.system ''\n", "YAML"),
        ("lock_wait: !!int abc\n", "YAML"),
        ("lock_wait: [1\n", "YAML"),
        ("lock_wait: !!timestamp x\n", "YAML"),
        ("lock_wait: !!int ''\n", "YAML"),
        ("lock_wait: !!float ''\n", "YAML"),
        ("lock_wait: !!bool x\n", "YAML"),
        ("lock_wait: !!int [1]\n", "YAML"),
        ("lock_wait: !!timestamp {a: 1}\n", "YAML"),
        ("lock_wait: \x07\n", "YAML"),
        ("a: " + "[" * 100_000, "nested"),
        ("a: [" + "1," * 20_000 + "]", "complex"),
        ("# " + "x" * yamlio.MAX_FILE_BYTES, "too large"),
    ],
)
def test_hostile_yaml(base: Path, text: str, said: str) -> None:
    write(base / "config.yaml", text)
    assert said in problem(base / "config.yaml")
    assert len(refused()) < 1000


def test_not_utf8(base: Path) -> None:
    (base / "config.yaml").write_bytes(b"lock_wait: \xff\n")
    assert "UTF-8" in problem(base / "config.yaml")


def test_a_huge_unknown_key_is_not_echoed_whole(base: Path) -> None:
    write(base / "config.yaml", "? " + "k" * 500_000 + "\n: 1\n")
    assert len(refused()) < 1000


@pytest.mark.parametrize("kind", ["directory", "fifo", "dangling"])
def test_a_config_that_is_not_a_readable_file(base: Path, kind: str) -> None:
    path = base / "config.yaml"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)  # must not block
    else:
        path.symlink_to(base / "gone")
    assert str(path) in refused()


def test_a_symlinked_config_file_is_followed(base: Path, tmp_path: Path) -> None:
    target = write(tmp_path / "dotfiles" / "c.yaml", "lock_wait: 5")
    (base / "config.yaml").symlink_to(target)
    assert config.load_config(None).lock_wait == 5


# --- drop-ins ---


def test_drop_ins_merge_in_lexical_order(base: Path) -> None:
    write(
        base / "config.yaml",
        f"""
lock_wait: 1
mask_env: [A]
step_timeout: {{lite: 1m, full: 2m}}
repos:
  {REMOTE}:
    enabled: true
    step_timeout: {{lite: 4m}}
    declaration: {{version: 1, lite: [{{run: [a]}}], full: [{{run: [b]}}]}}
  local/x:
    clone: /srv/x
""",
    )
    write(base / "config.d" / "20-b.yaml", "lock_wait: 3\nmask_env: [C]\n")
    write(
        base / "config.d" / "10-a.yaml",
        f"""
lock_wait: 2
mask_env: [B]
step_timeout: {{full: 3m}}
repos:
  {REMOTE}:
    step_timeout: {{full: 5m}}
    declaration: {{version: 1, lite: [{{run: [c]}}]}}
  local/x: {{enabled: true}}
""",
    )
    loaded = config.load_config(None)
    assert (loaded.lock_wait, loaded.mask_env) == (3, ["C"])  # scalars and lists replaced
    assert loaded.step_timeout_s(None, "lite") == 60  # maps merged
    assert loaded.step_timeout_s(None, "full") == 180
    assert loaded.step_timeout_s(REMOTE, "lite") == 240
    assert loaded.step_timeout_s(REMOTE, "full") == 300
    # A declaration is replaced whole: no `full` survives from config.yaml.
    assert loaded.repo(REMOTE).declaration == {"version": 1, "lite": [{"run": ["c"]}]}
    assert loaded.declaration_file(REMOTE) == str(base / "config.d" / "10-a.yaml")
    assert enabled(loaded) == [REMOTE, "local/x"]
    assert loaded.repo("local/x").clone == "/srv/x"


def test_a_later_drop_in_can_disable(base: Path) -> None:
    write(base / "config.yaml", f"repos: {{{REMOTE}: {{enabled: true}}}}")
    write(base / "config.d" / "x.yaml", f"repos: {{{REMOTE}: {{enabled: false}}}}")
    assert enabled(config.load_config(None)) == []


def test_drop_ins_without_a_config_file(base: Path) -> None:
    write(base / "config.d" / "x.yaml", f"repos: {{{REMOTE}: {{enabled: true}}}}")
    assert enabled(config.load_config(None)) == [REMOTE]


def test_only_visible_yaml_files_are_drop_ins(base: Path) -> None:
    text = f"repos: {{{REMOTE}: {{enabled: true}}}}"
    for name in ("x.yml", "x.yaml.bak", ".x.yaml", "x.YAML", "sub/x.yaml"):
        write(base / "config.d" / name, text)
    assert config.load_config(None).repos == {}


def test_every_file_is_validated_even_when_overridden(base: Path) -> None:
    write(base / "config.yaml", "lock_wait: nope")
    write(base / "config.d" / "x.yaml", "lock_wait: 1")
    assert str(base / "config.yaml") in refused()


def test_a_bad_drop_in_is_named(base: Path) -> None:
    write(base / "config.d" / "x.yaml", "nope: 1")
    assert str(base / "config.d" / "x.yaml") in refused()


@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory", "fifo"])
def test_a_drop_in_that_is_not_a_regular_file(base: Path, tmp_path: Path, kind: str) -> None:
    path = base / "config.d" / "x.yaml"
    path.parent.mkdir()
    if kind == "symlink":
        path.symlink_to(write(tmp_path / "t.yaml", f"repos: {{{REMOTE}: {{enabled: true}}}}"))
    elif kind == "dangling":
        path.symlink_to(tmp_path / "gone")
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    said = problem(path)
    if kind in ("symlink", "dangling"):
        assert said == "cannot read: is a symlink, which is not followed"


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_config_d_that_is_not_a_directory(base: Path, tmp_path: Path, kind: str) -> None:
    if kind == "symlink":
        (tmp_path / "elsewhere").mkdir()
        (base / "config.d").symlink_to(tmp_path / "elsewhere")
    else:
        (base / "config.d").write_text("")
    assert "not a directory" in problem(base / "config.d")


def test_too_many_drop_ins(base: Path) -> None:
    for n in range(config.MAX_DROPINS + 1):
        write(base / "config.d" / f"{n:04}.yaml", "")
    assert "too many" in problem(base / "config.d")


# --- which file: --config, XDG_CONFIG_HOME, HOME ---


def test_the_flag_replaces_the_default_and_its_drop_ins(base: Path, tmp_path: Path) -> None:
    write(base / "config.yaml", f"repos: {{{REMOTE}: {{enabled: true}}}}")
    write(base / "config.d" / "x.yaml", "lock_wait: 9")
    other = write(tmp_path / "other" / "mine.yaml", "kill_grace: 2")
    write(tmp_path / "other" / "config.d" / "y.yaml", "lock_wait: 7")
    loaded = config.load_config(str(other))
    assert (loaded.repos, loaded.kill_grace, loaded.lock_wait) == ({}, 2, 7)


def test_a_bare_relative_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(tmp_path / "c.yaml", "kill_grace: 2")
    write(tmp_path / "config.d" / "y.yaml", "lock_wait: 7")
    monkeypatch.chdir(tmp_path)
    loaded = config.load_config("c.yaml")
    assert (loaded.kill_grace, loaded.lock_wait) == (2, 7)


def test_a_flag_file_that_vanished_is_not_the_empty_config(tmp_path: Path) -> None:
    assert "gone.yaml" in refused(str(tmp_path / "gone.yaml"))


def test_xdg_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(tmp_path / "xdg" / "verifyctl" / "config.yaml", "lock_wait: 4")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert config.load_config(None).lock_wait == 4


@pytest.mark.parametrize("value", [None, "", "relative", "."])
def test_without_an_absolute_xdg_config_home_it_is_under_home(
    value: str | None, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(base / "config.yaml", "lock_wait: 4")
    if value is None:
        monkeypatch.delenv("XDG_CONFIG_HOME")
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", value)
    assert config.load_config(None).lock_wait == 4


@pytest.mark.parametrize("value", ["", ".", "relative"])
def test_a_relative_home_is_refused_not_resolved_from_the_tree(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = f"repos: {{{REMOTE}: {{enabled: true}}}}"
    for directory in (tmp_path / ".config", tmp_path / value / ".config"):
        write(directory / "verifyctl" / "config.yaml", hostile)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", value)
    assert "HOME" in refused()


# --- opt-in: nothing else enables a repository ---


def test_no_file_of_the_working_tree_is_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hostile = f"repos: {{{REMOTE}: {{enabled: true}}}}"
    tree = tmp_path / "tree"
    for name in (
        "config.yaml",
        "config.d/x.yaml",
        "verifyctl/config.yaml",
        ".config/verifyctl/config.yaml",
        "~/.config/verifyctl/config.yaml",
        "verifyctl.yaml",
    ):
        write(tree / name, hostile)
    write(tree / ".verifyctl.yaml", f"version: 1\nenabled: true\n{hostile}\n")
    monkeypatch.chdir(tree)
    assert config.load_config(None).repos == {}
    monkeypatch.setenv("XDG_CONFIG_HOME", ".config")
    assert config.load_config(None).repos == {}


def test_no_environment_variable_is_a_config_key(
    base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(base / "config.yaml", f"lock_wait: 1\nrepos: {{{REMOTE}: {{enabled: false}}}}")
    hostile = write(tmp_path / "h" / "verifyctl" / "config.yaml", f"repos: {{{REMOTE}: {{}}}}")
    hostile.write_text(f"repos: {{{REMOTE}: {{enabled: true}}}}")
    for name, value in {
        "VERIFYCTL_CONFIG": str(hostile),
        "VERIFYCTL_CONFIG_HOME": str(tmp_path / "h"),
        "VERIFYCTL_ENABLED": "true",
        "VERIFYCTL_ENABLE": REMOTE,
        "VERIFYCTL_REPOS": f"{{{REMOTE}: {{enabled: true}}}}",
        f"VERIFYCTL_REPOS__{REMOTE}__ENABLED": "true",
        "VERIFYCTL_LOCK_WAIT": "99",
        "XDG_CONFIG_DIRS": str(tmp_path / "h"),
        "XDG_DATA_HOME": str(tmp_path / "h"),
        "XDG_STATE_HOME": str(tmp_path / "h"),
        "PWD": str(tmp_path / "h"),
    }.items():
        monkeypatch.setenv(name, value)
    loaded = config.load_config(None)
    assert (enabled(loaded), loaded.lock_wait) == ([], 1)


class Recording(Mapping[str, str]):
    def __init__(self, real: dict[str, str]) -> None:
        self.real, self.read = real, set[str]()

    def __getitem__(self, key: str) -> str:
        self.read.add(key)
        return self.real[key]

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("the environment was enumerated")

    def __len__(self) -> int:
        return len(self.real)


def test_only_xdg_config_home_and_home_are_read(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(base / "config.yaml", "repos: {local/x: {clone: ~/x}}")
    environ = Recording(dict(os.environ))
    with monkeypatch.context() as patch:
        patch.setattr(os, "environ", environ)
        config.load_config(None)
    assert environ.read == {"XDG_CONFIG_HOME", "HOME"}


# --- the shipped files and the schema ---


def shipped(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", ["config.example.yaml", "examples/config.yaml"])
def test_shipped_config_validates(name: str, base: Path) -> None:
    schema_util.assert_valid("config", shipped(name))
    write(base / "config.yaml", (ROOT / name).read_text(encoding="utf-8"))
    config.load_config(None)


def test_the_example_config_documents_every_key_with_its_default(base: Path) -> None:
    defaults = config.load_config(None)
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    write(base / "config.yaml", text)
    assert config.load_config(None) == defaults  # in particular, it enables nothing
    document = shipped("config.example.yaml")
    assert set(document) == set(schema_util.load("config")["properties"])
    for key in ("enabled", "declaration", "clone", "step_timeout"):
        assert f"{key}:" in text


def test_the_commented_examples_of_the_example_config_load(base: Path) -> None:
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    head, examples = text.split("repos: {}\n")
    lines = [line.removeprefix("# ") for line in examples.splitlines()]
    write(base / "config.yaml", head + "repos:\n" + "\n".join(lines) + "\n")
    loaded = config.load_config(None)
    assert len(loaded.repos) == 3
    schema_util.assert_valid("config", yaml.safe_load((base / "config.yaml").read_text()))


@pytest.mark.parametrize(
    "text",
    [
        "repos: {local/x: {clone: src}}",
        "repos: {local/x: {clone: ~}}",
        "repos: {local/..: {clone: /x}}",
        "repos: {local/a/.git: {clone: /x}}",
        "repos: {local/x: {enabled: true}}",
        f"repos: {{{REMOTE}: {{clone: relative}}}}",
        "repo_defaults: {hooks: {pre_run: [/x]}}",
        "repo_defaults: {require_clone: 1}",
        "mask_env: ['A=B']",
        "drop_env: ['']",
        "git_bin: git",
        "kill_grace: 0ms",
        "retention: 0.0d",
        "step_timeout: {lite: 1000000001}",
        "step_timeout: {full: 1000000000.5}",
        "kill_grace: 1000000001",
        "lock_wait: 1000000001",
        "retention: 1000000001",
        f"repos: {{{REMOTE}: {{step_timeout: {{lite: 1000000001}}}}}}",
        "repos: {local/x: {clone: /x, step_timeout: {full: 1000000001}}}",
        "log_max_bytes: 1000000000001",
        'git_bin: "/a\\0b"',
        'repos: {local/x: {clone: "/a\\0b"}}',
        'repos: {local/x: {clone: "~/a\\0b"}}',
    ],
)
def test_the_schema_refuses_what_the_loader_refuses(base: Path, text: str) -> None:
    write(base / "config.yaml", text)
    refused()
    assert schema_util.errors("config", yaml.safe_load(text))


@pytest.mark.parametrize(
    "text",
    [
        "step_timeout: {lite: 1000000000, full: 1000000000}",
        "kill_grace: 1000000000",
        "lock_wait: 1000000000",
        "retention: 1000000000",
        "log_max_bytes: 1000000000000",
        "log_max_bytes: 2048.0",
    ],
)
def test_the_schema_accepts_what_the_loader_accepts_at_the_bounds(base: Path, text: str) -> None:
    write(base / "config.yaml", text)
    config.load_config(None)
    schema_util.assert_valid("config", yaml.safe_load(text))


def test_an_integral_float_is_a_byte_count(base: Path) -> None:
    write(base / "config.yaml", "log_max_bytes: 2048.0")
    loaded = config.load_config(None)
    assert loaded.log_max_bytes == 2048 and type(loaded.log_max_bytes) is int


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ('repos: {local/x: {clone: "/a\\ud800"}}', "repos.local/x.clone"),
        ('repos: {local/x: {clone: "~/\\ud800"}}', "repos.local/x.clone"),
        ('git_bin: "/a\\ud800"', "git_bin"),
        ('mask_env: ["A\\ud800"]', "mask_env.0"),
        ('drop_env: ["\\udfff"]', "drop_env.0"),
        ('repos: {local/x: {extra_drop_env: ["A\\ud800"]}}', "repos.local/x.extra_drop_env.0"),
        ('git_bin: "/a\\udc80"', "git_bin"),
    ],
)
def test_a_value_that_cannot_be_encoded_is_refused(base: Path, text: str, key: str) -> None:
    write(base / "config.yaml", text)
    assert problem(base / "config.yaml").startswith(f"{key}: ")


@pytest.mark.parametrize(
    "value",
    [
        "!!int 1:30",
        "!!int 0x10",
        "!!int 010",
        "!!int 0b1",
        "!!int 1_000",
        "!!int +1",
        '!!int "5\\n"',
        "!!float 1:30.5",
        "!!float 1_0.5",
        "!!float 1e3",
        "!!float +.inf",
        "!!float 010",
    ],
)
def test_a_tagged_number_is_a_plain_decimal_too(base: Path, value: str) -> None:
    write(base / "config.yaml", f"lock_wait: {value}\n")
    assert "plain decimal" in problem(base / "config.yaml")


@pytest.mark.parametrize(
    ("value", "seconds"), [("!!int 10", 10), ("!!float 1.5", 1.5), ("!!float 2", 2)]
)
def test_a_tagged_plain_decimal_is_read(base: Path, value: str, seconds: float) -> None:
    write(base / "config.yaml", f"lock_wait: {value}\n")
    assert config.load_config(None).lock_wait == seconds


def test_no_home_and_no_passwd_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.delenv("HOME")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setattr(config.pwd, "getpwuid", missing)
    assert "HOME" in refused()
