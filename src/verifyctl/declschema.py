"""The shape of a declaration (interface.md, Steps and Packages; schemas/declaration.json).

``parse_declaration`` takes a parsed mapping, from the committed file or from user config, and
returns the plain model. The input is hostile: nothing is coerced, no unknown key is accepted and
a refusal names keys, never values. Whether a ``dir`` exists is checked where the tree is known
(``declaration.py``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from verifyctl import globs as glob_dialect
from verifyctl.duration import parse_duration

FILE_NAME = ".verifyctl.yaml"  # at the root of the working tree

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_RESERVED = ("auto", "all")
_MAX_ERRORS_SHOWN = 5
_MAX_KEY_SHOWN = 100


class DeclarationError(ValueError):
    """``key: problem``, joined by ``; ``. Holds no value of the declaration."""


@dataclass(frozen=True)
class Step:
    name: str
    run: tuple[str, ...]
    dir: str = "."  # relative to the tree root, as declared
    timeout_s: float | None = None  # None: ``Config.step_timeout_s``


@dataclass(frozen=True)
class Package:
    """A tier is ``None`` when missing and ``()`` when declared as empty."""

    paths: tuple[str, ...]  # without a trailing "/"; empty for a package of ``globs`` only
    depends_on: tuple[str, ...] = ()
    lite: tuple[Step, ...] | None = None
    full: tuple[Step, ...] | None = None
    globs: tuple[str, ...] = ()  # checked patterns (``verifyctl.globs``), as declared


@dataclass(frozen=True)
class Declaration:
    lite: tuple[Step, ...] | None = None  # repo-wide
    full: tuple[Step, ...] | None = None
    packages: Mapping[str, Package] = field(default_factory=dict)  # in declared order
    # The repository's statement that its packages are independent (#76): they may run at the
    # same time if the user's ``max_parallel`` allows it.
    parallel_packages: bool = False


def _text(value: str) -> str:
    """A string that can be an argument or a file name: no NUL and no lone surrogate."""
    if "\0" in value or any("\ud800" <= c <= "\udfff" for c in value):
        raise ValueError("must not hold NUL or a surrogate")
    return value


def _argv(value: list[str]) -> list[str]:
    if not value or not value[0]:
        raise ValueError("must be a list of strings that starts with a command")
    return value


def _name(value: str) -> str:
    if not _NAME.fullmatch(value):
        raise ValueError("is not a name ([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
    return value


def _package_name(value: str) -> str:
    if _name(value) in _RESERVED:
        raise ValueError("auto and all are reserved")
    return value


def _dir(value: str) -> str:
    parts = value.split("/")
    # .git in any case: on a case-insensitive file system it is the same directory.
    if not value or value.startswith("/") or ".." in parts:
        raise ValueError("must be a relative path without ..")
    if ".git" in (part.lower() for part in parts):
        raise ValueError("must not name .git")
    return value


def _path(value: str) -> str:
    value = value.removesuffix("/")
    if {"", ".", "..", ".git"} & set(value.split("/")):
        raise ValueError("must be a relative path without empty, ., .. or .git components")
    return value


Text = Annotated[str, AfterValidator(_text)]
Name = Annotated[str, AfterValidator(_name)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _no_null(cls, data: Any) -> Any:
        """A key with no value is a mistake: a tier left empty is not a missing one."""
        if isinstance(data, dict):
            for key, value in data.items():
                if value is None and key in cls.model_fields:
                    raise ValueError(f"{key} must not be null")
        return data


class _Step(_Model):
    run: Annotated[list[Text], AfterValidator(_argv)]
    name: Name | None = None
    dir: Annotated[Text, AfterValidator(_dir)] = "."
    timeout: Annotated[float, BeforeValidator(parse_duration)] | None = None


def _unique_names(steps: list[_Step]) -> list[_Step]:
    for number, step in enumerate(steps, start=1):
        step.name = step.name or f"step-{number}"
    if len({step.name for step in steps}) != len(steps):
        raise ValueError("two steps have the same name")
    return steps


Steps = Annotated[list[_Step], AfterValidator(_unique_names)]


class _Package(_Model):
    paths: Annotated[list[Annotated[Text, AfterValidator(_path)]], Field(min_length=1)] | None = (
        None
    )
    globs: (
        Annotated[
            list[Annotated[Text, AfterValidator(glob_dialect.check)]],
            Field(min_length=1, max_length=glob_dialect.MAX_PER_PACKAGE),
        ]
        | None
    ) = None
    depends_on: list[Name] = Field(default_factory=list)
    lite: Steps | None = None
    full: Steps | None = None

    @model_validator(mode="after")
    def _selects_something(self) -> _Package:
        if self.paths is None and self.globs is None:
            raise ValueError("paths or globs: at least one is required")
        return self


def _version(value: object) -> object:
    if type(value) is not int or value != 1:  # True and 1.0 equal 1
        raise ValueError("must be the integer 1")
    return value


class _Declaration(_Model):
    version: Annotated[int, BeforeValidator(_version)]
    lite: Steps | None = None
    full: Steps | None = None
    packages: dict[Annotated[str, AfterValidator(_package_name)], _Package] | None = None
    parallel_packages: bool = False


def _shown(key: object) -> str:
    """A key of a hostile file, safe to print."""
    text = str(key)[:_MAX_KEY_SHOWN]
    return text if text.isascii() and text.isprintable() else ascii(text)


def _steps(steps: list[_Step] | None) -> tuple[Step, ...] | None:
    if steps is None:
        return None
    return tuple(Step(s.name or "", tuple(s.run), s.dir, s.timeout) for s in steps)


def parse_declaration(data: Mapping[str, Any]) -> Declaration:
    try:
        model = _Declaration.model_validate(data)
    except ValidationError as error:
        problems = []
        for found in error.errors()[:_MAX_ERRORS_SHOWN]:
            key = ".".join(_shown(part) for part in found["loc"] if part != "[key]")
            message = found["msg"].removeprefix("Value error, ")
            problems.append(f"{key}: {message}" if key else message)
        raise DeclarationError("; ".join(problems)) from None

    if model.lite is None and model.full is None and model.packages is None:
        raise DeclarationError("lite, full or packages: at least one is required")
    packages = model.packages or {}
    for name, package in packages.items():
        needs = package.depends_on
        if len(set(needs)) != len(needs) or not set(needs) <= packages.keys():
            raise DeclarationError(
                f"packages.{name}.depends_on: must name declared packages, each once"
            )
    if sum(len(p.globs or ()) for p in packages.values()) > glob_dialect.MAX_PER_DECLARATION:
        raise DeclarationError(
            f"packages: at most {glob_dialect.MAX_PER_DECLARATION} globs in one declaration"
        )
    return Declaration(
        _steps(model.lite),
        _steps(model.full),
        {
            name: Package(
                tuple(p.paths or ()),
                tuple(p.depends_on),
                _steps(p.lite),
                _steps(p.full),
                tuple(p.globs or ()),
            )
            for name, p in packages.items()
        },
        parallel_packages=model.parallel_packages,
    )
