"""The shape of a run result as it is stored (schemas/cli/run.json), checked before a record
is written and after one is read."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from .logs import PATH_UNSAFE

RUN_ID_PATTERN = r"[0-9]{8}T[0-9]{6}Z-[a-z2-7]{6}"
_TIME = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-]00:00)$"
_REPO_ID = r"^[a-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._-]+)+$"


def _real_time(value: str) -> str:
    datetime.fromisoformat(value)  # ValueError for month 13 and the like
    return value


Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Sha = Annotated[str, Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")]
Time = Annotated[str, Field(pattern=_TIME), AfterValidator(_real_time)]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


_LabelKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{0,31}$")]
_LabelValue = Annotated[str, Field(pattern=r"^[\x20-\x7e]{1,1024}$")]
_Labels = Annotated[dict[_LabelKey, _LabelValue], Field(max_length=8)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Base(_Model):
    ref: str
    commit: Sha | None
    merge_base: Sha | None


class _Scope(_Model):
    requested: Annotated[list[str], Field(min_length=1)]
    coverage: Literal["all", "partial"]
    uncovered: list[Name]
    uncovered_repo_wide: bool


class _Declaration(_Model):
    source: Literal["user_config", "committed", "none"]
    differs_from_base: bool | None
    # Absent in records written before the digest existed (they never count in a tree).
    digest: Digest | None = None
    # Absent in records written before it existed.
    read_from: Literal["working_tree", "base"] | None = None
    # Absent in records written before it existed.
    wrapped: bool | None = None


class _Step(_Model):
    package: Name | None
    name: Name
    argv: Annotated[list[str], Field(min_length=1)]
    status: Literal["pass", "fail", "timeout", "error", "interrupted", "not_run"]
    exit_code: int | None
    signal: int | None
    duration_s: Seconds | None
    log: str | None
    truncated: bool
    # Absent in records written before it existed.
    cause: Literal["not_started", "not_stopped"] | None = None


class _Hook(_Model):
    """A hook: a step's fields without package, name and argv (interface.md, Hooks)."""

    status: Literal["pass", "fail", "timeout", "error", "interrupted", "not_run"]
    exit_code: int | None
    signal: int | None
    duration_s: Seconds | None
    log: str | None
    truncated: bool
    cause: Literal["not_started", "not_stopped"] | None


class _Hooks(_Model):
    pre_run: _Hook | None = None
    post_run: _Hook | None = None


_FAIL = ("step_failed", "interrupted", "deadline", "incomplete", "hook_failed")
_NOTHING = ("no_declaration", "not_enabled")


def _check_listed(files: list[str], count: int | None, truncated: bool, altered: int) -> None:
    if count is not None and len(files) > count:
        raise ValueError("changed_files lists more than changed_count")
    if count is not None and truncated != (len(files) < count):
        raise ValueError("changed_files_truncated does not match the listed and counted files")
    if altered > len(files):
        raise ValueError("changed_files_altered is more than the listed files")
    if any(PATH_UNSAFE.search(name) for name in files):
        raise ValueError("a changed file holds a control or invisible character")
    if any(len(name.encode("utf-8", errors="strict")) > 512 for name in files):
        raise ValueError("a changed file is over 512 bytes")
    if sum(len(name.encode("utf-8")) for name in files) > 16384:
        raise ValueError("changed_files is over 16384 bytes")


class RunResult(_Model):
    schema_version: Literal[1]
    run_id: Annotated[str, Field(pattern=rf"^{RUN_ID_PATTERN}$")]
    result: Literal["pass", "fail", "not_declared"]
    reason: (
        Literal[
            "step_failed",
            "interrupted",
            "deadline",
            "incomplete",
            "hook_failed",
            "no_declaration",
            "not_enabled",
            "no_changes",
            "tier_missing",
            "no_steps",
        ]
        | None
    )
    tier: Literal["lite", "full"]
    repo: Annotated[str, Field(pattern=_REPO_ID)] | None
    tree: str
    commit: Sha | None
    base: _Base | None
    dirty: bool | None
    changed_during_run: bool
    changed_count: Annotated[int, Field(ge=0)] | None
    # The three below are absent in records written before they existed (None, then).
    changed_files: Annotated[list[str], Field(max_length=200)] | None = None
    changed_files_truncated: bool | None = None
    changed_files_altered: Annotated[int, Field(ge=0, le=200)] | None = None
    scope: _Scope | None
    packages: list[Name]
    missing: list[Name]
    declaration: _Declaration
    started: Time
    finished: Time | None
    duration_s: Seconds | None
    steps: list[_Step]
    # Written only when there is at least one; absent reads as none (#73).
    labels: _Labels = Field(default_factory=dict)
    # Written only when a hook is configured; absent reads as both null (#72).
    hooks: _Hooks = Field(default_factory=_Hooks)
    # Written only for a run whose declaration set parallel_packages (#76).
    concurrency: Annotated[int, Field(ge=1, le=16)] | None = None
    # Only in the printed result, never stored: a record holding one is not valid.
    summary: Annotated[dict[str, Any] | None, Field(exclude=True)] = None

    @model_validator(mode="after")
    def _consistent(self) -> RunResult:
        """The conditional rules of the schema."""
        if self.summary is not None:
            raise ValueError("a record holds no summary")
        if self.result == "pass":
            passed = self.steps and all(s.status == "pass" for s in self.steps)
            if self.reason is not None or self.missing or not passed:
                raise ValueError("not a pass")
        elif (self.reason in _FAIL) != (self.result == "fail") or self.reason is None:
            raise ValueError("reason does not go with result")
        if self.reason in _NOTHING:
            empty = (self.base, self.dirty, self.changed_count, self.scope)
            if any(v is not None for v in empty) or self.packages or self.missing or self.steps:
                raise ValueError("nothing is declared")
            if self.declaration.source != "none":
                raise ValueError("nothing is declared")
        elif self.dirty is None or self.changed_count is None or self.scope is None:
            raise ValueError("dirty, changed_count and scope are required")
        fields = {"changed_files", "changed_files_truncated", "changed_files_altered"}
        if self.model_fields_set & fields and not fields <= self.model_fields_set:
            raise ValueError("the changed_files fields come all three or none")
        if "changed_files" in self.model_fields_set:
            if (self.changed_files is None) != (self.changed_count is None):
                raise ValueError("changed_files is null exactly when changed_count is")
            if self.changed_files_truncated is None or self.changed_files_altered is None:
                raise ValueError("changed_files needs changed_files_truncated and _altered")
            if self.changed_files is not None:
                _check_listed(
                    self.changed_files,
                    self.changed_count,
                    self.changed_files_truncated,
                    self.changed_files_altered,
                )
        if self.reason in ("no_changes", "no_steps") and self.steps:
            raise ValueError("no step can have run")
        if self.reason == "hook_failed":
            pre = self.hooks.pre_run
            if pre is None or pre.status in ("pass", "not_run"):
                raise ValueError("hook_failed needs a pre_run hook that did not pass")
            if any(s.status != "not_run" for s in self.steps):
                raise ValueError("no step can have run after a failed pre_run")
        return self
