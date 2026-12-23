"""Command line entry point: parsing, global flags, dispatch and error output (interface.md)."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import re
import signal
import sys
import threading
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, NoReturn, TextIO

from verifyctl import (
    __version__,
    counter,
    decide,
    declaration,
    describe,
    labels,
    records,
    run,
    runlist,
    schemadoc,
    showrun,
    tree,
)
from verifyctl.config import load_config
from verifyctl.duration import parse_duration
from verifyctl.errors import ErrorCode, ExitCode, VerifyctlError
from verifyctl.gateway import SubprocessGateway, SystemClock, signal_handlers
from verifyctl.hardgit import HardGit, RepoGit
from verifyctl.output import SCHEMA_VERSION, printable, render_json
from verifyctl.statedir import state_root
from verifyctl.summary import MAX_BYTES, MIN_BYTES

PROG = "verifyctl"
_REPO_ID = re.compile(r"[a-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._-]+)+")
# Usage messages repeat what was typed, which can be of any size.
MAX_USAGE_MESSAGE = 1000


@dataclass(frozen=True)
class Result:
    """What a command that has a result gives back. There is no default exit code."""

    payload: Mapping[str, Any]  # the --json document
    human: str  # without --json; may hold untrusted text
    exit_code: ExitCode
    warnings: tuple[str, ...] = ()  # for stderr; may hold untrusted text
    # Called once the result has been delivered: a command whose result is final before that
    # keeps its signal handlers until then.
    release: Callable[[], None] = lambda: None
    # The ``post_run`` hook of a run (#72): called once, after the result is final and written.
    post: Callable[[], run.PostRun] | None = None


# The namespace has every global flag (json, config, tree, verbose, quiet) and the command's own;
# ``wait`` and ``older_than`` are seconds or None. A handler that needs the user config calls
# ``config.load_config(args.config)``.
Handler = Callable[[argparse.Namespace], Result]


def _prune(args: argparse.Namespace) -> Result:
    config = load_config(args.config)
    root = state_root()
    older_than = config.retention if args.older_than is None else args.older_than
    now = SystemClock().now()
    pruned = records.prune(root, older_than, now, dry_run=args.dry_run)
    warnings = [f"cannot delete {path}: {why}" for path, why in pruned.failed]
    # The counters of ``decide``, under their own lock; none if it is held or there are none.
    removed_counters = counter.prune(root, timedelta(seconds=older_than), now, dry_run=args.dry_run)
    # Not when there is no state: a prune creates none.
    if not args.dry_run and os.path.isdir(root):
        try:
            records.log_prune(root, len(pruned.removed), now)
        except VerifyctlError as error:  # what was removed is still to be reported
            warnings.append(f"{records.LOG} could not be written: {error.message}")
    payload = {
        "schema_version": SCHEMA_VERSION,
        "dry_run": args.dry_run,
        "removed": [{"run_id": run_id, "repo": repo} for run_id, repo in pruned.removed],
        "kept": pruned.kept,
    }
    if removed_counters is not None:
        payload["counters_removed"] = removed_counters
    verb = "would remove" if args.dry_run else "removed"
    lines = [f"{verb} {len(pruned.removed)} runs, {pruned.kept} kept"]
    if removed_counters is not None:
        lines[0] += f"; {verb} {removed_counters} counters"
    lines += [f"{run_id} {repo or '(no record)'}" for run_id, repo in pruned.removed]
    return Result(payload, "\n".join(lines), ExitCode.OK, tuple(warnings))


def _ancestor_of_head(at: RepoGit) -> Callable[[str], bool]:
    head = at.head()

    def on_branch(commit: str) -> bool:
        # HEAD itself needs no git call; a commit this clone lacks is simply not an ancestor.
        return head is not None and (commit == head or at.is_ancestor(commit, head))

    return on_branch


NOT_CHECKED = (
    "declaration not checked: --repo without a tree; this is not a pass of the declaration in force"
)


def _last(args: argparse.Namespace) -> Result:
    config = load_config(args.config)
    on_branch: Callable[[str], bool] | None = None
    current: str | None = None
    warnings: tuple[str, ...] = ()
    if args.repo is not None:
        warnings = (NOT_CHECKED,)
        repo = args.repo  # no working tree needed, and no ancestry filter
    else:
        git = HardGit.find(SubprocessGateway(), os.environ, config.git_bin)
        found = tree.locate(args.tree or ".", git)
        identity = tree.identify(found, git, config)
        repo = identity.repo_id
        if repo is None:
            if identity.note is not None:  # the error follows: it cannot carry a warning
                text = printable(f"no repo id: {identity.note}")
                _write(sys.stderr, f"{PROG}: warning: {text}\n")
            raise VerifyctlError(ErrorCode.NOT_FOUND, "this working tree has no repo id")
        # The declaration in force now, loaded as `run` loads it: a pass recorded under another
        # one (or a repo that declares nothing now) is not a pass.
        loaded = declaration.load_at_head(found.root, config, repo, found.git(git))
        if loaded.declaration is None:
            raise VerifyctlError(
                ErrorCode.NOT_FOUND,
                f"no clean pass of tier {args.tier} for {repo}: not declared"
                f" ({run.UNDECLARED_REASON[loaded.reason] if loaded.reason else 'none'})",
            )
        current = declaration.digest(loaded, config, repo)
        if not args.any_branch:
            on_branch = _ancestor_of_head(found.git(git))
    record = records.find_last(state_root(), repo, args.tier, on_branch=on_branch, digest=current)
    if record is None:
        raise VerifyctlError(ErrorCode.NOT_FOUND, f"no clean pass of tier {args.tier} for {repo}")
    payload = {
        "schema_version": SCHEMA_VERSION,
        **{k: record[k] for k in ("repo", "tier", "run_id", "commit", "started", "finished")},
        "coverage": "all",
        "dirty": False,
        "tree": record["tree"],
        "any_branch": on_branch is None,
        "declaration": {
            "source": record["declaration"]["source"],
            "differs_from_base": record["declaration"]["differs_from_base"],
            "digest": records.recorded_digest(record),
            # absent only in a record written before it existed
            **(
                {"read_from": record["declaration"]["read_from"]}
                if "read_from" in record["declaration"]
                else {}
            ),
            **(
                {"wrapped": record["declaration"]["wrapped"]}
                if "wrapped" in record["declaration"]
                else {}
            ),
        },
        "declaration_checked": current is not None,
    }
    human = f"{record['commit']} {record['tier']} {record['finished']} {record['run_id']}"
    return Result(payload, human, ExitCode.OK, warnings)


def _schema(args: argparse.Namespace) -> Result:
    if args.list:
        found = schemadoc.names()
        payload = {
            "schema_version": SCHEMA_VERSION,
            "verifyctl_version": __version__,
            "schemas": found,
        }
        return Result(payload, "\n".join(found), ExitCode.OK)
    text = schemadoc.read(args.name)
    # The document itself, not an envelope: its `$id` and `$schema` say what it is.
    try:
        document = json.loads(text)
    except ValueError as error:
        raise VerifyctlError(
            ErrorCode.INTERNAL, f"schema {args.name!r} is not valid JSON"
        ) from error
    return Result(document, text.rstrip("\n"), ExitCode.OK)


def _not_implemented(command: str) -> Handler:
    def handler(args: argparse.Namespace) -> Result:
        raise VerifyctlError(ErrorCode.INTERNAL, f"`{command}` is not implemented yet")

    return handler


def _validate(args: argparse.Namespace) -> Result:
    found = describe.validate(args.config, args.tree, args.probe)
    return Result(found.payload, found.human, ExitCode.OK)


def _show_declaration(args: argparse.Namespace) -> Result:
    found = describe.show_declaration(args.config, args.tree)
    code = ExitCode.OK if found.declared else ExitCode.NOT_FOUND
    return Result(found.payload, found.human, code, found.warnings)


def _run_command(args: argparse.Namespace) -> Result:
    outcome = run.execute(args)
    return Result(
        outcome.payload,
        outcome.human,
        outcome.exit_code,
        outcome.warnings,
        outcome.release,
        outcome.post,
    )


def _decide_command(args: argparse.Namespace) -> Result:
    outcome = decide.execute(args)
    return Result(
        outcome.payload,
        outcome.human,
        outcome.exit_code,
        outcome.warnings,
        outcome.release,
        outcome.post,
    )


def _show_run(args: argparse.Namespace) -> Result:
    def warn_now(message: str) -> None:
        _write(sys.stderr, f"{PROG}: warning: {printable(message)}\n")

    shown = showrun.execute(args.run_id, args.log, args.bytes, warn_now)
    return Result(shown.payload, shown.human, ExitCode.OK, shown.warnings)


def _runs(args: argparse.Namespace) -> Result:
    config = load_config(args.config)
    warnings: list[str] = []
    repo: str | None = args.repo
    root_of_tree: str | None = None
    if repo is None:
        git = HardGit.find(SubprocessGateway(), os.environ, config.git_bin)
        found = tree.locate(args.tree or ".", git)
        identity = tree.identify(found, git, config)
        repo, root_of_tree = identity.repo_id, found.root
        if repo is None and identity.note is not None:
            warnings.append(f"no repo id: {identity.note}")
    listed = runlist.execute(
        state_root(),
        repo,
        root_of_tree,
        tier=args.tier,
        result=args.result,
        labels=args.label,
        limit=args.limit,
        warnings=warnings,
    )
    return Result(listed.payload, listed.human, ExitCode.OK, listed.warnings)


HANDLERS: dict[str, Handler] = {
    "run": _run_command,
    "decide": _decide_command,
    "validate": _validate,
    "show-declaration": _show_declaration,
    "last": _last,
    "prune": _prune,
    "show-run": _show_run,
    "runs": _runs,
    "schema": _schema,
}


class _UsageError(VerifyctlError):
    def __init__(self, message: str, usage: str = "") -> None:
        if len(message) > MAX_USAGE_MESSAGE:
            message = message[:MAX_USAGE_MESSAGE] + "..."
        super().__init__(ErrorCode.USAGE, message)
        self.usage = usage


class _LostOutput(OSError):
    """Output owed on stdout could not be written: not a bug of the command."""


class _Parser(argparse.ArgumentParser):
    """Raises instead of printing and exiting, so that ``--json`` can report it."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(allow_abbrev=False, **kwargs)

    def print_help(self, file: Any = None) -> None:
        # argparse's own writer swallows OSError, which would report lost help as success.
        _emit(self.format_help())

    def error(self, message: str) -> NoReturn:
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


def _label_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--label",
        action="append",
        type=_text,
        metavar="KEY=VALUE",
        help="attach a label to the run; repeat for up to 8",
    )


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
    # Not argparse's "version" action, which exits before the rest of the line is checked.
    parser.add_argument("--version", action="store_true", help="print the version")
    # A command is required unless --version is given (_check).
    commands = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    after = _global_flags("_after")

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help_text, description=help_text, parents=[after])

    def tier(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--tier",
            action=_Once,
            choices=("lite", "full"),
            required=True,
            help="the set of steps: lite or full",
        )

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
    _value(run, "--wait", metavar="DURATION", help="how long to wait for the lock")
    _value(run, "--output", metavar="FILE", help="also write the JSON result to FILE")
    _value(run, "--summary", metavar="BYTES", help="add a bounded failure summary to the result")
    _value(run, "--deadline", metavar="DURATION", help="stop the whole command after this long")
    run.add_argument("--dry-run", action="store_true", help="report what would run")
    _label_flag(run)

    decide_parser = command("decide", "run a tier and answer allow or block, with a retry count")
    tier(decide_parser)
    _value(decide_parser, "--base", metavar="REF", help="commit the changes are measured from")
    decide_parser.add_argument(
        "--scope", action="append", type=_text, metavar="auto|all|PACKAGE", help="default auto"
    )
    _value(decide_parser, "--wait", metavar="DURATION", help="how long to wait for the lock")
    _value(decide_parser, "--output", metavar="FILE", help="also write the document to FILE")
    _value(decide_parser, "--summary", metavar="BYTES", help="bound of the failure summary")
    _value(decide_parser, "--deadline", metavar="DURATION", help="stop the command after this long")
    _value(decide_parser, "--max-attempts", metavar="N", help="counted failures that block")
    _label_flag(decide_parser)
    decide_parser.add_argument(
        "--partial",
        action=_Once,
        choices=("allow", "block"),
        help="block (default) or allow a tier that a selected package does not declare",
    )
    counting = decide_parser.add_argument_group("the counter")
    counting.add_argument(
        "--no-count",
        action="store_true",
        help="read the counter, change none (not with --reset)",
    )
    counting.add_argument(
        "--reset", action="store_true", help="clear the counter first (not with --no-count)"
    )

    validate = command("validate", "check config and declaration")
    validate.add_argument(
        "--probe",
        action="store_true",
        help="also check that the commands, wrapper and hooks can work (looks up files only)",
    )
    command("show-declaration", "print the effective declaration and its source")

    last = command("last", "find the last clean pass of a tier")
    tier(last)
    last.add_argument("--any-branch", action="store_true", help="do not filter by ancestry")
    _value(last, "--repo", metavar="ID", help="repo id; needs no working tree")

    prune = command("prune", "delete old records and logs")
    _value(prune, "--older-than", metavar="DURATION", help="default: the retention")
    prune.add_argument("--dry-run", action="store_true", help="report what would be deleted")

    show_run = command("show-run", "print a stored run or a bounded tail of one step's log")
    show_run.add_argument("run_id", type=_text, metavar="RUN_ID", help="the id of the run")
    _value(show_run, "--log", metavar="STEP", help="a step's log: its position or its name")
    _value(show_run, "--bytes", metavar="N", help="size of the tail, 64 to 8192 (1500)")

    runs = command("runs", "list stored runs, newest first")
    _value(runs, "--repo", metavar="ID", help="every run of this repo id; needs no working tree")
    runs.add_argument("--tier", action=_Once, choices=("lite", "full"), help="only this tier")
    runs.add_argument("--result", action=_Once, choices=("pass", "fail"), help="only this result")
    runs.add_argument(
        "--label", action="append", type=_text, metavar="KEY=VALUE", help="only runs with it"
    )
    _value(runs, "--limit", metavar="N", help="at most N runs, 1 to 200 (20)")

    schema = command("schema", "print a JSON Schema of this version")
    schema.add_argument("name", nargs="?", type=_text, help="e.g. cli/run; see --list")
    schema.add_argument("--list", action="store_true", help="list the schema names")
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


def _help_argv(argv: Sequence[str]) -> list[str] | None:
    """The command line that shows the help asked for, or None if ``-h``/``--help`` is not there.

    Help wins over every other error on the line (interface.md, Global flags), so it is looked
    for after a usage error: ahead of parsing, a ``--help`` could be the value of a flag.
    """
    tokens = argv[: argv.index("--")] if "--" in argv else argv
    if "--help" not in tokens and "-h" not in tokens:
        return None
    command: list[str] = []
    skip = False
    for token in tokens:
        if skip:  # the value of a global flag, which may spell a command
            skip = False
        elif token in ("--config", "--tree"):
            skip = True
        elif token in HANDLERS:
            command = [token]
            break
    return [*command, "--help"]


def _command_of(argv: Sequence[str]) -> str | None:
    """The command named on the line, read ahead of parsing (it is not checked)."""
    skip = False
    for token in argv[: argv.index("--")] if "--" in argv else argv:
        if skip:
            skip = False
        elif token in ("--config", "--tree"):
            skip = True
        elif token in HANDLERS:
            return token
    return None


def _duration(
    flag: str, value: str | None, *, zero: bool = False, days: bool = False
) -> float | None:
    if value is None:
        return None
    try:
        return parse_duration(value, zero=zero, days=days)
    except ValueError as error:
        raise _UsageError(f"argument {flag}: {error}") from None


def _summary_bytes(value: str | None, flag: str = "--summary") -> int | None:
    if value is None:
        return None
    # ASCII digits only: int() also takes "٣", " 64 " and "6_4". A longer digit string is
    # rejected before int(), which raises past 4300 digits.
    digits = value.isascii() and value.isdigit()
    if (
        not digits
        or len(value.lstrip("0")) > len(str(MAX_BYTES))
        or not (MIN_BYTES <= int(value) <= MAX_BYTES)
    ):
        raise _UsageError(
            f"argument {flag}: must be a whole number from {MIN_BYTES} to {MAX_BYTES}"
        )
    return int(value)


def _max_attempts(value: str | None) -> int | None:
    if value is None:
        return None
    # ASCII digits only, as ``--summary``; the bound also keeps ``int`` away from huge strings.
    if not (value.isascii() and value.isdigit()) or len(value.lstrip("0")) > 2:
        raise _UsageError("argument --max-attempts: must be a whole number from 1 to 20")
    if not 1 <= int(value) <= 20:
        raise _UsageError("argument --max-attempts: must be a whole number from 1 to 20")
    return int(value)


def _config_from_environment(args: argparse.Namespace) -> None:
    """``VERIFYCTL_CONFIG`` names the config file when ``--config`` does not (#78, D53).

    It is the only variable read as a setting. It is held to ``--config``'s rules and one more:
    an absolute path, because a relative one would be read against the current directory, which
    may be a tree that supplies a config of its own. The message names the variable, not the value.
    """
    value = os.environ.get("VERIFYCTL_CONFIG")
    if value is None:
        return
    if not os.path.isabs(value) or not os.path.exists(value) or os.path.isdir(value):
        raise _UsageError(
            "VERIFYCTL_CONFIG must be the absolute path of an existing config file"
            " (unset it to use the default)"
        )
    args.config = value


def _check(args: argparse.Namespace, usage: str) -> None:
    """The flag rules that argparse does not express."""
    if args.version and args.command is not None:
        raise _UsageError("--version cannot be combined with a command", usage)
    if not args.version and args.command is None:
        raise _UsageError("the following arguments are required: <command>", usage)
    if args.verbose and args.quiet:
        raise _UsageError("--verbose and --quiet cannot be combined")
    if args.config is not None and (not os.path.exists(args.config) or os.path.isdir(args.config)):
        raise _UsageError(f"--config does not name a file: {args.config}")
    if args.config is None:
        _config_from_environment(args)
    if args.command == "schema" and args.list == (args.name is not None):
        raise _UsageError("schema takes a NAME or --list, not both and not neither", usage)
    if args.command == "prune":
        args.older_than = _duration("--older-than", args.older_than, days=True)
    if args.command == "show-run":
        _check_show_run(args)
    if args.command == "runs":
        _check_runs(args)
    if args.command not in ("run", "decide"):
        return
    if args.command == "decide":
        _check_decide(args)
    args.wait = _duration("--wait", args.wait, zero=True)
    if args.base is None:
        args.base = "HEAD"
    if args.scope is None:
        args.scope = ["auto"]
    if len(set(args.scope)) > 1 and {"auto", "all"} & set(args.scope):
        raise _UsageError("--scope auto and all cannot be combined with another --scope")
    if args.output is not None and args.dry_run:
        raise _UsageError("--output cannot be combined with --dry-run")
    args.summary = _summary_bytes(args.summary)
    if args.summary is not None and args.dry_run:
        raise _UsageError("--summary cannot be combined with --dry-run")
    try:
        args.labels = labels.parse(args.label)
    except ValueError as error:
        raise _UsageError(str(error)) from None
    if args.labels and args.dry_run:
        raise _UsageError("--label cannot be combined with --dry-run")
    args.deadline = _duration("--deadline", args.deadline)
    if args.deadline is not None and args.dry_run:
        raise _UsageError("--deadline cannot be combined with --dry-run")
    # The deadline counts from here: the command line is accepted (interface.md, Deadline).
    args.accepted_at = SystemClock().monotonic()
    if args.command == "decide" and args.summary is None:
        args.summary = decide.DEFAULT_SUMMARY


def _check_show_run(args: argparse.Namespace) -> None:
    """The id is checked before anything is looked up, so that no path can be built from it."""
    if not showrun.valid_run_id(args.run_id):
        raise _UsageError("RUN_ID is not a run id (like 20260101T120000Z-abcdef)")
    if args.bytes is not None and args.log is None:
        raise _UsageError("--bytes needs --log")
    args.bytes = _summary_bytes(args.bytes, "--bytes")


def _check_runs(args: argparse.Namespace) -> None:
    if args.repo is not None and not _REPO_ID.fullmatch(args.repo):
        raise _UsageError("--repo is not a repo id (like host/owner/name)")
    digits = args.limit is None or (args.limit.isascii() and args.limit.isdigit())
    if not digits or len((args.limit or "").lstrip("0")) > 3:
        raise _UsageError(f"argument --limit: must be a whole number from 1 to {runlist.MAX_LIMIT}")
    args.limit = runlist.DEFAULT_LIMIT if args.limit is None else int(args.limit)
    if not 1 <= args.limit <= runlist.MAX_LIMIT:
        raise _UsageError(f"argument --limit: must be a whole number from 1 to {runlist.MAX_LIMIT}")
    try:
        args.label = labels.parse(args.label)
    except ValueError as error:
        raise _UsageError(str(error)) from None


def _check_decide(args: argparse.Namespace) -> None:
    """``decide`` prints one JSON document always, has no ``--dry-run`` and its own flags."""
    if args.reset and args.no_count:
        raise _UsageError("--reset cannot be combined with --no-count")
    args.max_attempts = _max_attempts(args.max_attempts)
    if args.partial is None:
        args.partial = "block"
    args.dry_run = False
    args.json = True


def _write(stream: TextIO | None, text: str) -> None:
    if stream is None:  # the file descriptor was closed
        return
    try:
        stream.write(text)
    except UnicodeEncodeError:
        # Nothing was written. JSON is ASCII, so only text for people gets here. The error's
        # own encoding is not used: the codecs of many code pages call themselves "charmap".
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(encoding, "replace").decode(encoding))


def _emit(text: str) -> None:
    """Write to stdout what the caller is owed: losing it is never success."""
    if sys.stdout is None:
        raise _LostOutput("stdout is closed")
    try:
        _write(sys.stdout, text)
    except OSError as error:
        raise _LostOutput(*error.args) from error


def _report(error: VerifyctlError, *, as_json: bool, output: str | None = None) -> int:
    if output is not None:
        # The error envelope goes to --output too; a file that cannot be written changes nothing:
        # the old result was removed, and the exit code says the run has no result.
        with contextlib.suppress(VerifyctlError, OSError):
            records.write_output(output, error.envelope())
    if as_json:
        _write(sys.stdout, render_json(error.envelope()))
    if isinstance(error, _UsageError) and not as_json:
        _write(sys.stderr, error.usage)
    reason = f" ({error.reason})" if error.reason else ""
    _write(sys.stderr, f"{PROG}: error: {error.code}{reason}: {printable(error.message)}\n")
    if as_json and sys.stdout is None:  # the envelope was not delivered
        return ExitCode.INTERNAL
    return error.exit_code


def _traceback_without_messages(exc: BaseException) -> str:
    """Frames and exception types, causes first. An exception's text can hold a secret."""
    chain: list[tuple[BaseException, str]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    link = ""
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append((current, link))
        if current.__cause__ is not None:
            current, link = current.__cause__, "The above exception was the direct cause of"
        elif not current.__suppress_context__:
            current, link = current.__context__, "While handling the above exception came"
        else:
            current = None
    parts: list[str] = []
    for error, following in reversed(chain):
        parts.append("Traceback (most recent call last):\n")
        parts += traceback.format_tb(error.__traceback__)
        parts.append(f"{type(error).__qualname__}\n")
        if following:
            parts.append(f"\n{following} this one:\n\n")
    return "".join(parts)


def _run(argv: list[str], delivered: list[int]) -> int:
    # Read ahead of parsing, so that a command line that cannot be parsed is reported in JSON.
    as_json = "--json" in (argv[: argv.index("--")] if "--" in argv else argv)
    as_json = as_json or _command_of(argv) == "decide"
    verbose = False
    output: str | None = None
    result: Result | None = None
    try:
        try:
            parser = build_parser()
            try:
                args = parser.parse_args(argv)
            except _UsageError:
                help_argv = _help_argv(argv)
                if help_argv is None:
                    raise
                parser.parse_args(help_argv)  # prints the help and exits 0
                raise
            _merge_globals(args)
            as_json, verbose = args.json or args.command == "decide", args.verbose
            _check(args, parser.format_usage())
            if args.version:
                _emit(f"{PROG} {__version__}\n")
                return ExitCode.OK
            if args.command == "run" and args.output is not None:
                # The command line is accepted: an older result must not survive.
                records.clear_output(args.output)
                output = args.output
            result = HANDLERS[args.command](args)
            if args.command == "decide":
                # ``decide`` clears it itself (a failure is a field of its document) and says
                # by ``None`` that there is nothing to write.
                output = args.output
            if output is not None:
                # The result is final (a ``run`` keeps its handlers until ``release``): signals
                # change nothing from here to the end of the output.
                records.write_output(output, result.payload)
            if result.post is not None:
                result = _after_hook(result, output)
        except SystemExit as exit_:  # argparse, for --help
            return int(exit_.code or 0)
        except VerifyctlError as error:
            return _report(error, as_json=as_json, output=output)
        except KeyboardInterrupt:
            # SIGTERM and SIGHUP are raised as this too (``main``).
            interrupted = VerifyctlError(ErrorCode.INTERRUPTED, "interrupted")
            return _report(interrupted, as_json=as_json, output=output)
        except _LostOutput:  # --help or --version: main() handles it like any other lost output
            raise
        except Exception as exc:
            return _internal_error(exc, as_json=as_json, verbose=verbose, output=output)
        # Outside the try: an interrupt while writing the output is not an ``interrupted`` result.
        return _deliver(args, result, delivered)
    finally:
        if result is not None:
            try:
                result.release()
            except KeyboardInterrupt:
                # A signal after delivery changes nothing (``main`` returns the delivered code).
                if not delivered:
                    raise


def _after_hook(result: Result, output: str | None) -> Result:
    """The ``post_run`` hook, once everything is written: its outcome is added to the printed
    result and to ``--output``, and nothing else changes. A failure to write it again is a
    warning: the first file is the complete result."""
    assert result.post is not None
    found = result.post()
    payload = result.payload
    warnings = (*result.warnings, *found.warnings)
    if "hooks" in payload:  # a run's result; the document of ``decide`` has no such field
        payload = {**payload, "hooks": found.hooks}
        if output is not None:
            try:
                records.write_output(output, payload)
            except VerifyctlError as error:
                warnings = (*warnings, f"--output could not be updated: {error.message}")
    return dataclasses.replace(result, payload=payload, warnings=warnings, post=None)


def _internal_error(exc: Exception, *, as_json: bool, verbose: bool, output: str | None) -> int:
    if verbose:
        for line in _traceback_without_messages(exc).splitlines():
            _write(sys.stderr, printable(line) + "\n")
    # The exception's own text can hold a config value or file content, so it is left out,
    # here and from the traceback.
    message = f"unexpected {type(exc).__name__}; --verbose shows where"
    return _report(VerifyctlError(ErrorCode.INTERNAL, message), as_json=as_json, output=output)


def _deliver(args: argparse.Namespace, result: Any, delivered: list[int]) -> int:
    if args.json:
        _emit(render_json(result.payload))
    else:
        for line in result.human.splitlines():
            _emit(printable(line) + "\n")
    for warning in result.warnings:
        _write(sys.stderr, f"{PROG}: warning: {printable(warning)}\n")
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()
    delivered.append(int(result.exit_code))  # from here on the result is final
    return result.exit_code


def _discard(stream: TextIO | None) -> None:
    """Point a stream at /dev/null, so that the flush at exit cannot fail or block."""
    if stream is None:
        return
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, stream.fileno())
    os.close(devnull)


def _discard_if_broken(stream: TextIO | None) -> None:
    """Discard a stream that cannot be written, so that exit stays quiet."""
    if stream is None:
        return
    try:
        stream.flush()
    except OSError:
        _discard(stream)


def _raise_interrupt(_signum: int) -> None:
    raise KeyboardInterrupt


@contextlib.contextmanager
def _terminate_like_interrupt() -> Iterator[None]:
    """SIGTERM and SIGHUP end a command as SIGINT does. A SIGHUP that was ignored on entry (as
    under ``nohup``) stays ignored. A step in progress is handled by ``run`` itself."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signums = [signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signums.append(signal.SIGHUP)
    with signal_handlers(signums, _raise_interrupt):
        yield


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    delivered: list[int] = []  # the exit code, once the result is written and flushed
    try:
        with _terminate_like_interrupt():
            code = _run(list(sys.argv[1:] if argv is None else argv), delivered)
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.flush()
    except OSError:
        # Our output was not delivered (closed pipe, full disk): never report success.
        _discard_if_broken(sys.stdout)
        _discard_if_broken(sys.stderr)
        return ExitCode.INTERNAL
    except KeyboardInterrupt:
        if delivered:
            return delivered[0]  # the result is final once written: a late signal changes nothing
        # Interrupted while writing: the output is incomplete, and its reader may be stuck.
        _discard(sys.stdout)
        _discard(sys.stderr)
        return ExitCode.INTERNAL
    return code
