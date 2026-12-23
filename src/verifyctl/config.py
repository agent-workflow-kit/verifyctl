"""User configuration (interface.md, Config): the only thing that can enable a repository.

``config.yaml`` and ``config.d/*.yaml`` under ``XDG_CONFIG_HOME``, or beside ``--config``.
Nothing is read from the working tree, and no key from the environment; ``XDG_CONFIG_HOME``
and ``HOME`` only say where to look. Every failure is ``invalid_config``, naming the file and
the key and never the value.

Precedence is CLI flag, the step's own ``timeout``, ``repos.<id>``, global, built-in default.
The first two are applied by the callers.
"""

from __future__ import annotations

import os
import pwd
import re
import stat
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    model_validator,
)

from verifyctl.declschema import parse_declaration
from verifyctl.duration import parse_duration
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.yamlio import YamlError, parse_mapping, read_regular

MAX_DROPINS = 100
MAX_LOG_BYTES = 1_000_000_000_000
_MAX_ERRORS_SHOWN = 5
_MAX_KEY_SHOWN = 200

# The two key patterns of schemas/config.json.
_LOCAL_ID = re.compile(r"local(/(?!(\.|\.\.|\.git)(/|\Z))[A-Za-z0-9._-]+)+")
_REMOTE_ID = re.compile(r"(?!local(:[0-9]+)?/)[a-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._-]+)+")


def _invalid(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INVALID_CONFIG, message)


def home_dir() -> str:
    home = os.environ.get("HOME")
    if home is None:
        try:
            home = pwd.getpwuid(os.getuid()).pw_dir
        except KeyError:
            raise _invalid("HOME is not set and the user has no passwd entry") from None
    # A relative one would be resolved from the current directory: inside some repository.
    if not home.startswith("/"):
        raise _invalid("HOME is not an absolute path")
    return home


# --- the shape ---


def _positive(value: object) -> float:
    return parse_duration(value)


def _retention(value: object) -> float:
    return parse_duration(value, days=True)


def _wait(value: object) -> float:
    return parse_duration(value, zero=True)


def _repo_id(value: str) -> str:
    if not (_LOCAL_ID.fullmatch(value) or _REMOTE_ID.fullmatch(value)):
        raise ValueError("not a repo id (host/path or local/name)")
    return value


def _encodable(value: str) -> str:
    """Refuse a lone surrogate, which YAML can spell and which is not UTF-8 text."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("holds a character that cannot be encoded") from None
    return value


def _byte_count(value: object) -> object:
    """An integral float such as 1024.0 is an integer, as in the schema."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _clone(value: str) -> str:
    if "\0" in value or not value.startswith(("/", "~/")):
        raise ValueError("must be an absolute path or start with ~/")
    return home_dir().rstrip("/") + value[1:] if value.startswith("~") else value


def _declaration(value: dict[str, Any]) -> dict[str, Any]:
    parse_declaration(value)  # its ValueError names the key
    return value


def _env_name(value: str) -> str:
    if not value or "=" in value or "\0" in value:
        raise ValueError("must be a variable name")
    return value


def _git_bin(value: str) -> str:
    if not value.startswith("/") or "\0" in value:
        raise ValueError("must be an absolute path")
    return value


def _wrapper_entry(value: str) -> str:
    if "\0" in value:
        raise ValueError("must not hold NUL")
    return value


def _wrapper(value: list[str]) -> list[str]:
    if not value[0].startswith("/"):
        raise ValueError("the first entry must be an absolute path")
    return value


Positive = Annotated[float, BeforeValidator(_positive)]
LogMaxBytes = Annotated[int, BeforeValidator(_byte_count), Field(ge=1024, le=MAX_LOG_BYTES)]
Encodable = AfterValidator(_encodable)
# An absolute-first argv: the step wrapper and each hook (interface.md, Step wrapper, Hooks).
Argv = Annotated[
    list[Annotated[str, AfterValidator(_wrapper_entry), Encodable]],
    Field(min_length=1, max_length=64),
    AfterValidator(_wrapper),
]
EnvName = Annotated[str, AfterValidator(_env_name), Encodable]
MaxParallel = Annotated[int, Field(ge=1, le=16)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _no_null(cls, data: Any) -> Any:
        """A key with no value is a mistake, not a request for the default."""
        if isinstance(data, dict):
            for key, value in data.items():
                if value is None and key in cls.model_fields and key != "git_bin":
                    raise ValueError(f"{key} must not be null")
        return data


class StepTimeouts(_Model):
    lite: Positive = 600.0
    full: Positive = 7200.0


class StepTimeoutOverride(_Model):
    lite: Positive | None = None
    full: Positive | None = None


class Hooks(_Model):
    """User config only (interface.md, Hooks). Per key; a key that is absent is not configured."""

    pre_run: Argv | None = None
    post_run: Argv | None = None


class RepoEntry(_Model):
    enabled: bool = False
    # Which file of a committed declaration runs (interface.md, Declaration policy).
    # None: not set, so ``repo_defaults`` and then the built-in "working_tree" apply (``repo``)
    declaration_policy: Literal["working_tree", "base_only"] | None = None
    declaration: Annotated[dict[str, Any], AfterValidator(_declaration)] | None = None
    # ~/ expanded, not resolved. Binds the entry to a repository (interface.md, Binding an entry
    # to its repository); required for local/ ids.
    clone: Annotated[str, Encodable, AfterValidator(_clone)] | None = None
    # User config only (interface.md, Step wrapper): the argv put in front of every step.
    step_wrapper: Argv | None = None
    step_timeout: StepTimeoutOverride = Field(default_factory=StepTimeoutOverride)
    # User config only (interface.md, Config, per-repo overrides, #79): replace the global value
    # of the same name for this repository, with its validation. Not inherited from
    # ``repo_defaults``.
    log_max_bytes: LogMaxBytes | None = None
    kill_grace: Positive | None = None
    # Names added to the global ``drop_env`` for this repository, never removed from it.
    extra_drop_env: list[EnvName] | None = None
    # How many packages of a ``parallel_packages`` declaration run at once for this repository
    # (#76); replaces the global value.
    max_parallel: MaxParallel | None = None
    # User config only (interface.md, Hooks, #72); the effective value is ``Config.hooks_for``.
    hooks: Hooks | None = None


class RepoDefaults(_Model):
    """Per key defaults of the entries that set none of that key (interface.md, Binding an entry
    to its repository)."""

    declaration_policy: Literal["working_tree", "base_only"] | None = None
    step_wrapper: Argv | None = None
    require_clone: bool = False
    hooks: Hooks | None = None


class Config(_Model):
    """The merged configuration. Durations are in seconds."""

    step_timeout: StepTimeouts = Field(default_factory=StepTimeouts)
    kill_grace: Positive = 10.0
    lock_wait: Annotated[float, BeforeValidator(_wait)] = 60.0
    hook_timeout: Positive = 60.0
    log_max_bytes: LogMaxBytes = 5 * 1024 * 1024
    retention: Annotated[float, BeforeValidator(_retention)] = 30 * 86400.0
    max_attempts: Annotated[int, Field(ge=1, le=20)] = 3
    # Above 1 lets a ``parallel_packages`` declaration run packages at the same time (#76).
    max_parallel: MaxParallel = 1
    git_bin: Annotated[str, AfterValidator(_git_bin), Encodable] | None = None
    mask_env: list[EnvName] = Field(
        default_factory=lambda: [
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GITLAB_TOKEN",
            "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN",
        ]
    )
    drop_env: list[EnvName] = Field(default_factory=list)
    repo_defaults: RepoDefaults = Field(default_factory=RepoDefaults)
    repos: dict[Annotated[str, AfterValidator(_repo_id)], RepoEntry] = Field(default_factory=dict)

    _declaration_files: dict[str, str] = PrivateAttr(default_factory=dict)

    @property
    def require_clone(self) -> bool:
        return self.repo_defaults.require_clone

    def repo(self, repo_id: str | None) -> RepoEntry:
        """The effective entry of a repo id: its own values, then ``repo_defaults``, key by key,
        then the built-ins. An entry without a ``clone`` counts as absent under ``require_clone``
        (the default, not enabled, one): a tree never gets such an id from ``tree.identify``, and
        this keeps a caller that names one from reaching it."""
        found = self.repos.get(repo_id) if repo_id else None
        if found is None or (self.require_clone and found.clone is None):
            found = RepoEntry()
        defaults = self.repo_defaults
        return found.model_copy(
            update={
                "declaration_policy": found.declaration_policy
                or defaults.declaration_policy
                or "working_tree",
                "step_wrapper": found.step_wrapper or defaults.step_wrapper,
            }
        )

    def hooks_for(self, repo_id: str | None) -> Hooks:
        """The hooks that apply: the entry's own per key, else the default's, never disabled."""
        own = self.repo(repo_id).hooks or Hooks()
        default = self.repo_defaults.hooks or Hooks()
        # Built without validation: both parts were validated, and None means "not configured".
        return Hooks.model_construct(
            pre_run=own.pre_run or default.pre_run, post_run=own.post_run or default.post_run
        )

    def log_max_bytes_for(self, repo_id: str | None) -> int:
        own = self.repo(repo_id).log_max_bytes
        return self.log_max_bytes if own is None else own

    def kill_grace_for(self, repo_id: str | None) -> float:
        own = self.repo(repo_id).kill_grace
        return self.kill_grace if own is None else own

    def max_parallel_for(self, repo_id: str | None) -> int:
        own = self.repo(repo_id).max_parallel
        return self.max_parallel if own is None else own

    def drop_env_for(self, repo_id: str | None) -> list[str]:
        """The global ``drop_env`` plus the entry's ``extra_drop_env``, without duplicates."""
        extra = self.repo(repo_id).extra_drop_env or []
        return list(dict.fromkeys([*self.drop_env, *extra]))

    def step_timeout_s(self, repo_id: str | None, tier: Literal["lite", "full"]) -> float:
        """For a step with no ``timeout`` of its own."""
        override = getattr(self.repo(repo_id).step_timeout, tier)
        return getattr(self.step_timeout, tier) if override is None else override

    def declaration_file(self, repo_id: str) -> str | None:
        """The config file a user-config declaration came from, for messages."""
        return self._declaration_files.get(repo_id)


# --- the files ---


def default_config_path() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    # A relative value is ignored, as the XDG specification says.
    base = xdg if xdg.startswith("/") else os.path.join(home_dir(), ".config")
    return os.path.join(base, "verifyctl", "config.yaml")


def _mode(path: str) -> int | None:
    """The ``lstat`` mode, ``None`` if there is nothing of that name."""
    try:
        return os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _invalid(f"{path}: cannot read: {error.strerror}") from None


def _dropins(directory: str) -> list[str]:
    mode = _mode(directory)
    if mode is None:
        return []
    if not stat.S_ISDIR(mode):
        raise _invalid(f"{directory}: not a directory (a symlink is not followed)")
    try:
        names = sorted(os.listdir(directory))
    except OSError as error:
        raise _invalid(f"{directory}: cannot read: {error.strerror}") from None
    found = [n for n in names if n.endswith(".yaml") and not n.startswith(".")]
    if len(found) > MAX_DROPINS:
        raise _invalid(f"{directory}: too many drop-in files (limit {MAX_DROPINS})")
    return [os.path.join(directory, n) for n in found]


def _validate(data: dict[str, Any], source: str) -> Config:
    try:
        return Config.model_validate(data)
    except ValidationError as error:
        problems = []
        for found in error.errors()[:_MAX_ERRORS_SHOWN]:
            key = ".".join(str(part) for part in found["loc"] if part != "[key]")
            message = found["msg"].removeprefix("Value error, ")
            problems.append(f"{key[:_MAX_KEY_SHOWN]}: {message}" if key else message)
        raise _invalid(f"{source}: {'; '.join(problems)}") from None


def _merge(base: dict[str, Any], over: dict[str, Any], path: tuple[str, ...] = ()) -> None:
    """Maps are merged, lists and scalars replaced, a ``declaration`` replaced whole."""
    for key, value in over.items():
        current = base.get(key)
        whole = len(path) == 2 and path[0] == "repos" and key == "declaration"
        if not whole and isinstance(value, dict) and isinstance(current, dict):
            _merge(current, value, (*path, key))
        else:
            base[key] = value


def load_config(config_flag: str | None) -> Config:
    """``config_flag`` is ``--config``; its drop-ins are in ``config.d/`` beside it."""
    main = config_flag if config_flag is not None else default_config_path()
    files: list[tuple[str, bool]] = []
    # Without the flag no file is needed; a dangling symlink is something, and fails to read.
    if config_flag is not None or _mode(main) is not None:
        files.append((main, True))
    directory = os.path.join(os.path.dirname(main) or ".", "config.d")
    files += [(path, False) for path in _dropins(directory)]

    merged: dict[str, Any] = {}
    declared_in: dict[str, str] = {}
    mentioned_in: dict[str, str] = {}
    for path, follow in files:
        try:
            data = parse_mapping(read_regular(path, follow=follow))
        except YamlError as error:
            raise _invalid(f"{path}: {error}") from None
        _validate(data, path)  # each file on its own, so that a problem names its file
        for repo_id, entry in data.get("repos", {}).items():
            mentioned_in.setdefault(repo_id, path)
            if "declaration" in entry:
                declared_in[repo_id] = path
        _merge(merged, data)

    loaded = _validate(merged, main)
    for repo_id, entry in loaded.repos.items():
        # Only now: a drop-in may add to a local entry whose clone is in another file.
        if entry.clone is None and _LOCAL_ID.fullmatch(repo_id):
            raise _invalid(
                f"{mentioned_in[repo_id]}: repos.{repo_id[:_MAX_KEY_SHOWN]}: "
                "a local/ id requires clone"
            )
    loaded._declaration_files.update(declared_in)
    return loaded
