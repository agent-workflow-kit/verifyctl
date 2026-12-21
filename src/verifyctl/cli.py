"""Command line entry point: parsing, global flags, dispatch and error output (interface.md)."""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn, TextIO

from verifyctl import __version__
from verifyctl.errors import ErrorCode, ExitCode, VerifyctlError
from verifyctl.output import printable, render_json

PROG = "verifyctl"
# argparse messages repeat what was typed, which can be of any size.
MAX_USAGE_MESSAGE = 1000


@dataclass(frozen=True)
class Result:
    """What a command that has a result gives back. There is no default exit code."""

    payload: Mapping[str, Any]  # the --json document
    human: str  # without --json; may hold untrusted text
    exit_code: ExitCode


# The namespace has every global flag (json, config, tree, verbose, quiet) and the command's own.
Handler = Callable[[argparse.Namespace], Result]


def _not_implemented(command: str) -> Handler:
    def handler(args: argparse.Namespace) -> Result:
        raise VerifyctlError(ErrorCode.INTERNAL, f"`{command}` is not implemented yet")

    return handler


HANDLERS: dict[str, Handler] = {
    # TODO(#13): run. It also owns --output and the rules that need the declaration.
    "run": _not_implemented("run"),
    # TODO(#8): validate and show-declaration.
    "validate": _not_implemented("validate"),
    "show-declaration": _not_implemented("show-declaration"),
    # TODO(#15): last.
    "last": _not_implemented("last"),
    # TODO(#12): prune.
    "prune": _not_implemented("prune"),
}


class _UsageError(VerifyctlError):
    def __init__(self, message: str, usage: str = "") -> None:
        super().__init__(ErrorCode.USAGE, message)
        self.usage = usage


class _Parser(argparse.ArgumentParser):
    """Raises instead of printing and exiting, so that ``--json`` can report it."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message: str) -> NoReturn:
        if len(message) > MAX_USAGE_MESSAGE:
            message = message[:MAX_USAGE_MESSAGE] + "..."
        raise _UsageError(message, self.format_usage())


class _Once(argparse.Action):
    """A value that may be given once: argparse would silently keep the last one."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(self, "given more than once")
        setattr(namespace, self.dest, values)


def _text(value: str) -> str:
    if not value:
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def _value(parser: argparse._ActionsContainer, flag: str, **kwargs: Any) -> None:
    parser.add_argument(flag, action=_Once, type=_text, **kwargs)


_GLOBAL_BOOLEANS = ("json", "verbose", "quiet")
_GLOBAL_VALUES = ("config", "tree")


def _global_flags(suffix: str) -> _Parser:
    """The global flags, accepted on both sides of the command.

    The command's parser stores them under other names (``suffix``) and only when given, so it
    does not overwrite what was given before the command.
    """
    parser = _Parser(add_help=False)
    group = parser.add_argument_group("global flags")
    absent: dict[str, Any] = {"default": argparse.SUPPRESS} if suffix else {}
    helps = {
        "json": "machine output on stdout",
        "verbose": "more output on stderr",
        "quiet": "less output on stderr",
        "config": "config file instead of the default",
        "tree": "a directory in the working tree to operate on",
    }
    for name in _GLOBAL_BOOLEANS:
        group.add_argument(
            f"--{name}", dest=name + suffix, action="store_true", help=helps[name], **absent
        )
    for name in _GLOBAL_VALUES:
        _value(group, f"--{name}", dest=name + suffix, metavar="PATH", help=helps[name], **absent)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=PROG,
        description="Run a repo's declared checks and report the result.",
        parents=[_global_flags("")],
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    commands = parser.add_subparsers(
        dest="command", metavar="<command>", required=True, parser_class=_Parser
    )
    after = _global_flags("_after")

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help_text, description=help_text, parents=[after])

    def tier(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--tier", action=_Once, choices=("lite", "full"), required=True)

    run = command("run", "run a tier")
    tier(run)
    _value(run, "--base", metavar="REF", help="commit the changes are measured from (HEAD)")
    run.add_argument(
        "--scope",
        action="append",
        type=_text,
        metavar="auto|all|PACKAGE",
        help="default auto; repeat to name several packages",
    )
    # TODO(#5): refuse a --wait or --older-than value that is not a duration.
    _value(run, "--wait", metavar="DURATION", help="how long to wait for the lock")
    _value(run, "--output", metavar="FILE", help="also write the JSON result to FILE")
    run.add_argument("--dry-run", action="store_true", help="report what would run")

    command("validate", "check config and declaration")
    command("show-declaration", "print the effective declaration and its source")

    last = command("last", "find the last clean pass of a tier")
    tier(last)
    last.add_argument("--any-branch", action="store_true", help="do not filter by ancestry")
    _value(last, "--repo", metavar="ID", help="repo id; needs no working tree")

    prune = command("prune", "delete old records and logs")
    _value(prune, "--older-than", metavar="DURATION", help="default: the retention")
    prune.add_argument("--dry-run", action="store_true", help="report what would be deleted")
    return parser


def _merge_globals(args: argparse.Namespace) -> None:
    for name in _GLOBAL_BOOLEANS:
        if vars(args).pop(f"{name}_after", False):
            setattr(args, name, True)
    for name in _GLOBAL_VALUES:
        value = vars(args).pop(f"{name}_after", None)
        if value is not None:
            if getattr(args, name) is not None:
                raise _UsageError(f"argument --{name}: given more than once")
            setattr(args, name, value)


def _check(args: argparse.Namespace) -> None:
    """The flag rules that argparse does not express."""
    if args.verbose and args.quiet:
        raise _UsageError("--verbose and --quiet cannot be combined")
    if args.config is not None and (not os.path.exists(args.config) or os.path.isdir(args.config)):
        raise _UsageError(f"--config does not name a file: {args.config}")
    if args.command != "run":
        return
    if args.base is None:
        args.base = "HEAD"
    if args.scope is None:
        args.scope = ["auto"]
    if len(set(args.scope)) > 1 and {"auto", "all"} & set(args.scope):
        raise _UsageError("--scope auto and all cannot be combined with another --scope")
    if args.output is not None and args.dry_run:
        raise _UsageError("--output cannot be combined with --dry-run")


def _write(stream: TextIO | None, text: str) -> None:
    if stream is not None:  # None when the file descriptor was closed
        stream.write(text)


def _report(error: VerifyctlError, *, as_json: bool) -> int:
    if as_json:
        _write(sys.stdout, render_json(error.envelope()))
    if isinstance(error, _UsageError) and not as_json:
        _write(sys.stderr, error.usage)
    reason = f" ({error.reason})" if error.reason else ""
    _write(sys.stderr, f"{PROG}: error: {error.code}{reason}: {printable(error.message)}\n")
    return error.exit_code


def _run(argv: list[str]) -> int:
    # Read ahead of parsing, so that a command line that cannot be parsed is reported in JSON.
    as_json = "--json" in (argv[: argv.index("--")] if "--" in argv else argv)
    verbose = False
    try:
        args = build_parser().parse_args(argv)
        _merge_globals(args)
        as_json, verbose = args.json, args.verbose
        _check(args)
        result = HANDLERS[args.command](args)
    except SystemExit as exit_:  # argparse, for --help and --version
        return int(exit_.code or 0)
    except VerifyctlError as error:
        return _report(error, as_json=as_json)
    except KeyboardInterrupt:
        # TODO(#13): SIGTERM and SIGHUP before the first step report this too.
        return _report(VerifyctlError(ErrorCode.INTERRUPTED, "interrupted"), as_json=as_json)
    except Exception as exc:
        if verbose:
            for line in "".join(traceback.format_exception(exc)).splitlines():
                _write(sys.stderr, printable(line) + "\n")
        # The exception's own text can hold a config value or file content, so it is left out.
        message = f"unexpected {type(exc).__name__}; --verbose shows where"
        return _report(VerifyctlError(ErrorCode.INTERNAL, message), as_json=as_json)
    if args.json:
        _write(sys.stdout, render_json(result.payload))
    else:
        for line in result.human.splitlines():
            _write(sys.stdout, printable(line) + "\n")
    return result.exit_code


def _discard_if_broken(stream: TextIO | None) -> None:
    """Point a stream that cannot be written at /dev/null, so that exit stays quiet."""
    if stream is None:
        return
    try:
        stream.flush()
    except OSError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, stream.fileno())
        os.close(devnull)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    try:
        code = _run(list(sys.argv[1:] if argv is None else argv))
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
    except OSError:
        # Our output was not delivered (closed pipe, full disk): never report success.
        _discard_if_broken(sys.stdout)
        _discard_if_broken(sys.stderr)
        return ExitCode.INTERNAL
    return code
