"""Strict reading of the YAML files that select what runs (config and declarations).

Size, depth and event limits; no anchors, aliases, duplicate or non-string keys, or second
document; only plain decimal numbers (YAML 1.1 reads ``1:30`` as 90). Every refusal is a
``YamlError`` whose message quotes no value.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from typing import Any

import yaml

MAX_FILE_BYTES = 1024 * 1024
MAX_DEPTH = 64
MAX_EVENTS = 10_000

_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_DECIMAL_INT = re.compile(r"-?(?:0|[1-9][0-9]*)$")
_DECIMAL_FLOAT = re.compile(
    r"(?:-?(?:0|[1-9][0-9]*)\.[0-9]+|-?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
)


class YamlError(ValueError):
    """The file cannot be read or is refused."""


def read_regular(path: str, *, follow: bool, limit: int = MAX_FILE_BYTES) -> bytes:
    """The bytes of a regular file. Never blocks on a FIFO."""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | (0 if follow else os.O_NOFOLLOW)
    try:
        with open(os.open(path, flags), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise YamlError("not a regular file")
            data = file.read(limit + 1)
    except OSError as error:
        reason = error.strerror
        if not follow and error.errno == errno.ELOOP:
            reason = "is a symlink, which is not followed"
        raise YamlError(f"cannot read: {reason}") from None
    if len(data) > limit:
        raise YamlError(f"file too large (limit {limit} bytes)")
    return data


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            line = key_node.start_mark.line + 1
            if not isinstance(key, str):
                raise YamlError(f"a key at line {line} is not a string; quote it")
            if key in seen:
                raise YamlError(f"duplicate key {key[:50]!r} at line {line}")
            seen.add(key)
        return super().construct_mapping(node, deep)

    # An explicit ``!!int`` or ``!!float`` skips the implicit resolvers, so check again here.
    def _plain_decimal(self, node: yaml.ScalarNode, *forms: re.Pattern[str]) -> None:
        text = self.construct_scalar(node)
        if not any(form.fullmatch(text) for form in forms):
            line = node.start_mark.line + 1
            raise YamlError(f"invalid YAML: a number at line {line} is not a plain decimal")

    def construct_decimal_int(self, node: yaml.ScalarNode) -> int:
        self._plain_decimal(node, _DECIMAL_INT)
        return self.construct_yaml_int(node)

    def construct_decimal_float(self, node: yaml.ScalarNode) -> float:
        self._plain_decimal(node, _DECIMAL_FLOAT, _DECIMAL_INT)
        return self.construct_yaml_float(node)


_Loader.add_constructor(_INT_TAG, _Loader.construct_decimal_int)
_Loader.add_constructor(_FLOAT_TAG, _Loader.construct_decimal_float)

_Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag not in (_INT_TAG, _FLOAT_TAG)]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(_INT_TAG, _DECIMAL_INT, list("-0123456789"))
_Loader.add_implicit_resolver(_FLOAT_TAG, _DECIMAL_FLOAT, list("-0123456789."))


def _check_shape(text: str) -> None:
    """Refused from the event stream, before anything is built."""
    depth = documents = 0
    for count, event in enumerate(yaml.parse(text, Loader=yaml.SafeLoader), start=1):
        if count > MAX_EVENTS:
            raise YamlError(f"too complex (more than {MAX_EVENTS} YAML events)")
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise YamlError("YAML anchors and aliases are not allowed")
        if isinstance(event, yaml.DocumentStartEvent):
            documents += 1
            if documents > 1:
                raise YamlError("more than one YAML document")
        elif isinstance(event, yaml.CollectionStartEvent):
            depth += 1
            if depth > MAX_DEPTH:
                raise YamlError(f"nested deeper than {MAX_DEPTH} levels")
        elif isinstance(event, yaml.CollectionEndEvent):
            depth -= 1


def parse_mapping(data: bytes) -> dict[str, Any]:
    """The top-level mapping of one YAML document; ``{}`` for an empty one."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise YamlError("not valid UTF-8") from None
    try:
        _check_shape(text)
        document = yaml.load(text, Loader=_Loader)  # noqa: S506 (a SafeLoader)
    except YamlError:
        raise
    except yaml.YAMLError as error:
        # PyYAML's own text can quote the source, so only the position is taken from it.
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise YamlError(f"invalid YAML{where}") from None
    # What PyYAML's constructors raise for a bad explicitly tagged value, such as `!!int ''`.
    except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
        raise YamlError("invalid YAML: a value could not be constructed") from None
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise YamlError("the top level must be a mapping")
    return document
