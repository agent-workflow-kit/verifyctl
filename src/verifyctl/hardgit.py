"""The hardened git invocation (interface.md, Working tree; awkit architecture 13.2 rule 10).

Only the commands interface.md lists can be run: there is one method per command and no way to
pass another one. Each runs with an environment built from scratch, the recipe's overrides and
explicit ``--git-dir`` and ``--work-tree``. Before a command that reads the repository, its config
is listed and every filter driver and extra header it names is blanked; a listing that fails means
the command is not run.

Git's standard error is repository-influenced and may quote config values, so it is never put in
an error message.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from typing import BinaryIO

from .errors import ErrorCode, VerifyctlError
from .gateway import Completed, Gateway

MIN_GIT_VERSION = (2, 34)
GIT_TIMEOUT = 300.0  # seconds, each ``status`` and ``ls-files`` call
# Every other command reads a few small files; one that blocks (a FIFO that an include names, say)
# is a failure that should show soon.
QUICK_GIT_TIMEOUT = 60.0  # seconds
_LONG_COMMANDS = frozenset({"status", "ls-files"})

_OVERRIDES = (
    "core.fsmonitor=",
    "core.hooksPath=/dev/null",
    "core.sshCommand=ssh -o BatchMode=yes",
    "credential.helper=",
    "core.askPass=",
    "core.pager=cat",
    "diff.external=",
    "core.attributesFile=/dev/null",
    "log.showSignature=false",
    "fetch.recurseSubmodules=false",
    "submodule.recurse=false",
    "gc.auto=0",
    "maintenance.auto=false",
    "core.useReplaceRefs=false",
    "core.commitGraph=false",
    "http.followRedirects=false",
    "core.alternateRefsCommand=true",
    "gpg.program=/bin/false",
    "gpg.openpgp.program=/bin/false",
    "gpg.x509.program=/bin/false",
    "gpg.ssh.program=/bin/false",
    "gpg.ssh.defaultKeyCommand=true",
    "core.editor=true",
    "sequence.editor=true",
    "commit.gpgsign=false",
    "tag.gpgsign=false",
    "push.gpgsign=false",
    "interactive.diffFilter=",
    "diff.submodule=short",
)

_OBJECT_NAME = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_HEAD_LIMIT = 64 * 1024  # bytes
# What the ``HEAD`` file of a reftable repository holds: a stub that never names the branch (the
# table does), and no files-backend ref can have this name (a component may not start with a dot).
_REFTABLE_HEAD = b"refs/heads/.invalid"


_REF_NAME_FORBIDDEN = re.compile(rb"[\x00-\x20\x7f ~^:?*\[\\]")


def _is_ref_name(name: bytes) -> bool:
    """Whether ``name`` is a legal git ref name under ``refs/`` (``git check-ref-format``).

    A damaged reftable can make git print a garbled name and exit 0, so the name is checked.
    """
    try:
        name.decode("utf-8")
    except UnicodeDecodeError:
        return False
    parts = name.split(b"/")
    return (
        parts[0] == b"refs"
        and len(parts) > 1
        and not _REF_NAME_FORBIDDEN.search(name)
        and b".." not in name
        and b"@{" not in name
        and not name.endswith(b".")
        and all(p and not p.startswith(b".") and not p.endswith(b".lock") for p in parts)
    )


def _internal(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.INTERNAL, message)


def _unavailable(message: str) -> VerifyctlError:
    return VerifyctlError(ErrorCode.GIT_UNAVAILABLE, message)


def _find_on_path(path_env: str) -> str | None:
    """The first ``git`` on an absolute ``PATH`` entry (others would depend on the cwd)."""
    for entry in path_env.split(os.pathsep):
        if os.path.isabs(entry):
            candidate = os.path.join(entry, "git")
            if _is_executable(candidate):
                return candidate
    return None


def _is_executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


class HardGit:
    """A git binary that was found and is new enough."""

    def __init__(
        self,
        gateway: Gateway,
        git_bin: str,
        home: str,
        *,
        timeout: float = GIT_TIMEOUT,
        quick_timeout: float = QUICK_GIT_TIMEOUT,
    ) -> None:
        if not os.path.isabs(git_bin) or not _is_executable(git_bin):
            raise _unavailable(f"git is not an executable file at an absolute path: {git_bin!r}")
        if not os.path.isabs(home):
            home = "/"  # git would resolve a relative one from the tree: the repository's files
        self._gateway = gateway
        self._git_bin = git_bin
        self._timeout = timeout
        self._quick_timeout = min(quick_timeout, timeout)
        self._env = {
            "PATH": os.pathsep.join((os.path.dirname(git_bin), "/usr/bin", "/bin")),
            "HOME": home,
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_EDITOR": ":",
            "GIT_ALLOW_PROTOCOL": "none",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_GRAFT_FILE": "/dev/null/none",
            "GIT_SHALLOW_FILE": "/dev/null",
            "GIT_SSH_VARIANT": "ssh",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        # What git reads when the setting is absent. Set here, the repository's own
        # ``core.excludesFile`` cannot name a FIFO or a device that would block the command.
        ignore = os.path.join(home, ".config", "git", "ignore")
        self._excludes_override = f"core.excludesFile={ignore}"
        self._check_version()

    @classmethod
    def find(
        cls,
        gateway: Gateway,
        environ: Mapping[str, str],
        git_bin: str | None = None,
        *,
        timeout: float = GIT_TIMEOUT,
        quick_timeout: float = QUICK_GIT_TIMEOUT,
    ) -> HardGit:
        """``git_bin`` (the config key), else the first git on the caller's ``PATH``."""
        found = git_bin if git_bin is not None else _find_on_path(environ.get("PATH", ""))
        if found is None:
            raise _unavailable("no git found on an absolute PATH entry")
        home = environ.get("HOME") or os.path.expanduser("~")
        return cls(gateway, found, home, timeout=timeout, quick_timeout=quick_timeout)

    def at(self, git_dir: str, work_tree: str, common_dir: str) -> RepoGit:
        """The commands for one working tree. Nothing is discovered by git."""
        return RepoGit(self, git_dir, work_tree, common_dir)

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: str,
        blank: Sequence[tuple[str, str]] = (),
    ) -> Completed:
        """One hardened git call. Only this module uses it."""
        argv = [self._git_bin, "--no-pager"]
        for override in (*_OVERRIDES, self._excludes_override):
            argv += ("-c", override)
        env = dict(self._env)
        if blank:
            env["GIT_CONFIG_COUNT"] = str(len(blank))
            for i, (key, value) in enumerate(blank):
                env[f"GIT_CONFIG_KEY_{i}"] = key
                env[f"GIT_CONFIG_VALUE_{i}"] = value
        command = next(a for a in args if not a.startswith("--"))
        limit = self._timeout if command in _LONG_COMMANDS else self._quick_timeout
        try:
            # A session of its own: git has no controlling terminal to open (``/dev/tty``).
            return self._gateway.run(
                [*argv, *args], env=env, cwd=cwd, timeout=limit, new_session=True
            )
        except TimeoutError:  # an OSError: caught first
            raise _internal(f"git {command} did not finish in {limit:g} s") from None
        except OSError as e:
            if e.errno == errno.E2BIG:  # too many or too long filter names to blank
                raise _internal(f"git {command}: the repository config is too large") from None
            raise _unavailable(f"git could not be started: {e.strerror or e}") from None

    def _check_version(self) -> None:
        done = self.run(["version"], cwd="/")
        match = re.match(rb"git version (\d+)\.(\d+)", done.stdout)
        if done.returncode != 0 or match is None:
            raise _unavailable("git did not report its version")
        version = (int(match[1]), int(match[2]))
        if version < MIN_GIT_VERSION:
            raise _unavailable(f"git {version[0]}.{version[1]} is older than 2.34")


def _open_regular(file: str) -> BinaryIO:
    """``file`` for reading; never blocks, and anything but a regular file is an ``OSError``."""
    fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a regular file")
    return os.fdopen(fd, "rb")


def _symbolic_target(head_file: str) -> bytes | None:
    """The ref a ``HEAD`` file or symlink names, if it is a plain ``refs/...`` path."""
    if os.path.islink(head_file):
        target = os.fsencode(os.readlink(head_file))
    else:
        with _open_regular(head_file) as handle:
            data = handle.read(_HEAD_LIMIT)
        if not data.startswith(b"ref:"):
            return None
        target = data.removeprefix(b"ref:").strip()
    parts = target.split(b"/")
    plain = parts[0] == b"refs" and not {b"", b".", b".."} & set(parts)
    return target if plain and b"\n" not in target and b"\0" not in target else None


def _has_loose_file(directory: str, ref: bytes) -> bool:
    """A directory is not one: it only holds other refs."""
    try:
        mode = os.lstat(os.path.join(os.fsencode(directory), ref)).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    return not stat.S_ISDIR(mode)


def _is_packed(packed_refs: str, ref: bytes) -> bool:
    try:
        with _open_regular(packed_refs) as handle:
            return any(line.rstrip(b"\n").partition(b" ")[2] == ref for line in handle)
    except FileNotFoundError:
        return False


def parse_config_list(data: bytes) -> list[tuple[str, str | None]]:
    """``config --list -z``: ``key\\nvalue\\0``; a key without a value has no newline."""
    entries: list[tuple[str, str | None]] = []
    for record in data.split(b"\0"):
        if record:
            # surrogateescape: a name that is not UTF-8 must be blanked byte for byte
            key, sep, value = os.fsdecode(record).partition("\n")
            entries.append((key, value if sep else None))
    return entries


def filter_names(entries: Iterable[tuple[str, str | None]]) -> list[str]:
    """Every driver a ``filter.<name>.<var>`` key names (case kept; may hold dots)."""
    names = dict.fromkeys(
        key[len("filter.") : key.rindex(".")]
        for key, _ in entries
        if key.startswith("filter.") and key.count(".") >= 2
    )
    return list(names)


def _blanking(entries: Sequence[tuple[str, str | None]]) -> list[tuple[str, str]]:
    blank: list[tuple[str, str]] = []
    for name in filter_names(entries):
        blank += ((f"filter.{name}.{var}", "") for var in ("clean", "smudge", "process"))
        blank.append((f"filter.{name}.required", "false"))
    headers = dict.fromkeys(
        key
        for key, _ in entries
        if key.startswith("http.") and key.rsplit(".", 1)[-1] == "extraheader"
    )
    blank += ((key, "") for key in headers)
    return blank


# What git opens by name. ``HEAD``, ``index`` and ``config.worktree`` belong to the git dir; the
# shared files are in the common dir; ``info/*`` is looked up in both. A repository that makes
# one a FIFO or a device would block git. ``/dev/null`` is what git reads as an empty file.
_GIT_DIR_FILES = ("HEAD", "index", "config.worktree")
_SHARED_FILES = ("packed-refs", "config", "objects/info/alternates")
_INFO_FILES = ("info/attributes", "info/sparse-checkout", "info/exclude")
_TREE_FILES = (".gitignore", ".gitattributes")


def _files_git_reads(git_dir: str, common_dir: str, root: str) -> list[tuple[str, str, bool, bool]]:
    """``(name for a message, path, whether /dev/null is fine, whether git opens it without
    following a link)``."""
    dirs = list(dict.fromkeys((git_dir, common_dir)))
    found = [(name, os.path.join(git_dir, name), False, False) for name in _GIT_DIR_FILES]
    found += [(n, os.path.join(d, n), False, False) for d in dirs for n in _SHARED_FILES]
    found += [(n, os.path.join(d, n), True, False) for d in dirs for n in _INFO_FILES]
    # Git (2.32 and later) opens the tree-root ignore and attributes files with O_NOFOLLOW: a
    # link is never followed and a directory does not block, so only the entry itself matters.
    found += [(f"{n} in the working tree", os.path.join(root, n), True, True) for n in _TREE_FILES]
    return found


def _require_plain(file: str, label: str, allow_null: bool, nofollow: bool = False) -> None:
    """``internal`` if ``file`` exists and is not a regular file. ``/dev/null`` itself, which git
    reads as an empty file, passes where ``allow_null`` says so. With ``nofollow``, a link (to
    anything) and a directory pass, as git does not follow or block on them."""
    try:
        status = os.lstat(file) if nofollow else os.stat(file)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as error:
        raise _internal(f"{label} cannot be checked: {error.strerror}") from None
    if stat.S_ISREG(status.st_mode):
        return
    if nofollow and (stat.S_ISLNK(status.st_mode) or stat.S_ISDIR(status.st_mode)):
        return
    if allow_null and stat.S_ISCHR(status.st_mode) and status.st_rdev == _null_device():
        return
    raise _internal(f"{label} is not a regular file")


def _null_device() -> int:
    return os.stat(os.devnull).st_rdev


class RepoGit:
    """The listed commands for one working tree, run at its root."""

    def __init__(self, git: HardGit, git_dir: str, work_tree: str, common_dir: str) -> None:
        self._git = git
        self.root = work_tree
        self._git_dir = git_dir
        self._common_dir = common_dir
        self._common_dir_confirmed = False
        self._location = (f"--git-dir={git_dir}", f"--work-tree={work_tree}")

    def _run(self, *args: str, blank: Sequence[tuple[str, str]] = ()) -> Completed:
        self._check_files()
        return self._git.run([*self._location, *args], cwd=self.root, blank=blank)

    def _read(self, *args: str) -> Completed:
        """A command that reads the repository: blank what its config names, then run."""
        blank = _blanking(self.config_entries())
        if not self._common_dir_confirmed:
            self._confirm_common_dir(blank)
        return self._run(*args, blank=blank)

    def _confirm_common_dir(self, blank: Sequence[tuple[str, str]]) -> None:
        """git must see the common dir ``tree.py`` found (13.2 rule 10), before anything else."""
        done = self._run("rev-parse", "--git-common-dir", blank=blank)
        seen = os.fsdecode(done.stdout.removesuffix(b"\n"))  # may be relative to the root
        if done.returncode != 0 or os.path.realpath(
            os.path.join(self.root, seen)
        ) != os.path.realpath(self._common_dir):
            raise _internal("git does not see the expected common dir")
        self._common_dir_confirmed = True

    def _output(self, *args: str) -> bytes:
        done = self._read(*args)
        if done.returncode != 0:
            raise _internal(f"git {args[0]} failed (exit {done.returncode})")
        return done.stdout

    # config

    def config_entries(self) -> list[tuple[str, str | None]]:
        """Every setting git sees here (includes and worktree config followed)."""
        done = self._run("config", "--list", "-z")
        if done.returncode != 0:
            raise _internal(f"the repository config cannot be listed (exit {done.returncode})")
        return parse_config_list(done.stdout)

    def _config_get(
        self, file: str, *args: str, location: tuple[str, ...] | None = None
    ) -> bytes | None:
        """The output of ``config --file``; ``None`` when the key is not set."""
        # ``git config --file`` exits 1, "not set", for a file it cannot read: an unreadable
        # config would then give no origin and no ``core.worktree``.
        try:
            _open_regular(file).close()
        except FileNotFoundError:
            pass  # no such file has no keys
        except OSError as error:
            raise _internal(f"git config cannot read {file!r}: {error.strerror}") from None
        command = ("config", "--file", file, *args)
        done = self._git.run([*(location or self._location), *command], cwd=self.root)
        if done.returncode == 1:
            return None
        if done.returncode != 0:
            raise _internal(f"git config cannot read {file!r} (exit {done.returncode})")
        return done.stdout

    def origin_urls(self, common_dir: str) -> list[tuple[str, str]]:
        """Every ``remote.origin.url`` of the shared config file, without ``insteadOf``, in
        git's order, each as ``(origin, value)``; ``origin`` is ``file:<path>``.

        The common dir stands for the git dir, so that a conditional include decides the same
        in every worktree.
        """
        return self._shared_config(common_dir, "--get-all", "remote.origin.url")

    def include_origins(self, common_dir: str) -> list[str]:
        """The origin of every include directive met while reading the shared config file."""
        pattern = r"^include\.path$|^includeif\..*\.path$"
        return [origin for origin, _ in self._shared_config(common_dir, "--get-regexp", pattern)]

    def _shared_config(self, common_dir: str, *query: str) -> list[tuple[str, str]]:
        """``(origin, record)`` of what ``query`` finds from ``<common dir>/config``."""
        output = self._config_get(
            os.path.join(common_dir, "config"),
            "--includes",
            "--show-origin",
            "-z",
            *query,
            location=(f"--git-dir={common_dir}", f"--work-tree={self.root}"),
        )
        fields = [os.fsdecode(f) for f in (output or b"").split(b"\0")[:-1]]
        return list(zip(fields[::2], fields[1::2], strict=True))

    def worktree_setting(self, git_dir: str) -> str | None:
        """``core.worktree`` of the git dir's own ``config``."""
        output = self._config_get(os.path.join(git_dir, "config"), "--get", "core.worktree")
        return None if output is None else os.fsdecode(output.removesuffix(b"\n"))

    # commits

    def _rev_parse(self, ref: str) -> tuple[Completed, str]:
        done = self._read(
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"
        )
        sha = done.stdout.strip()
        if done.returncode == 0 and not _OBJECT_NAME.fullmatch(sha):
            raise _internal("git rev-parse printed no object name")
        return done, sha.decode("ascii", "replace")

    def resolve_commit(self, ref: str) -> str | None:
        """The commit ``ref`` names, or ``None`` when it names none."""
        done, sha = self._rev_parse(ref)
        if done.returncode not in (0, 1, 128):
            raise _internal(f"git rev-parse failed (exit {done.returncode})")
        return sha if done.returncode == 0 else None

    def head(self) -> str | None:
        """The ``HEAD`` commit; ``None`` on an unborn branch.

        git is silent for an unborn branch and for some broken refs, so a silent answer is
        checked against the ref files.
        """
        done, sha = self._rev_parse("HEAD")
        status = done.returncode
        if status != 0 and (status != 1 or done.stderr):
            raise _internal(f"HEAD cannot be resolved (git rev-parse exit {status})")
        if status == 0:
            return sha
        self._require_unborn()
        return None

    def _require_unborn(self) -> None:
        """Raise unless ``HEAD`` names a ref that is neither loose nor packed."""
        try:
            ref = _symbolic_target(os.path.join(self._git_dir, "HEAD"))
            unborn = ref is not None and not (
                _has_loose_file(self._common_dir, ref)
                or _has_loose_file(self._git_dir, ref)
                or _is_packed(os.path.join(self._common_dir, "packed-refs"), ref)
            )
        except OSError as e:
            raise _internal(f"HEAD cannot be checked: {e.strerror or e}") from None
        if not unborn:
            raise _internal("HEAD cannot be resolved, and it is not an unborn branch")
        if ref == _REFTABLE_HEAD:
            self._require_reftable_head()

    def _require_reftable_head(self) -> None:
        """A reftable ``HEAD`` stub proves nothing, and git is as silent about an unreadable
        table as about an unborn branch, so git must still name the branch ``HEAD`` points at."""
        done = self._read("symbolic-ref", "--quiet", "HEAD")
        target = done.stdout.removesuffix(b"\n")
        if done.returncode != 0 or target == _REFTABLE_HEAD or not _is_ref_name(target):
            raise _internal("HEAD cannot be resolved, and the ref table cannot name its branch")

    def merge_base(self, base: str, head: str) -> str | None:
        """The first merge base git prints; ``None`` when there is none."""
        done = self._read("merge-base", base, head)
        if done.returncode == 1 and not done.stderr:
            return None
        sha = done.stdout.split(b"\n", 1)[0]
        if done.returncode != 0 or not _OBJECT_NAME.fullmatch(sha):
            raise _internal(f"git merge-base failed (exit {done.returncode})")
        return sha.decode("ascii")

    def is_ancestor(self, commit: str, head: str) -> bool:
        """False also for a commit that is not in this clone."""
        return self._read("merge-base", "--is-ancestor", commit, head).returncode == 0

    def reaches(self, head: str, target: str, limit: int) -> bool:
        """Whether ``target`` is ``head`` or lies below it, looking at ``limit`` commits at most.

        Reads each commit itself and never the history below ``target``, so it also works
        where that history is cut (a shallow clone: ``is_ancestor`` would walk into the cut).
        A commit that cannot be read, or the limit, answers False.
        """
        queue = [head]
        seen: set[str] = set()
        while queue and len(seen) < limit:
            name = queue.pop()
            if name == target:
                return True
            if name in seen:
                continue
            seen.add(name)
            done = self._read("cat-file", "commit", name)
            if done.returncode != 0:
                continue
            for line in done.stdout.split(b"\n\n", 1)[0].split(b"\n"):
                parent = line.removeprefix(b"parent ")
                if line.startswith(b"parent ") and _OBJECT_NAME.fullmatch(parent):
                    queue.append(parent.decode("ascii"))
        return False

    # listings (all NUL-terminated records)

    def ls_tree(self, commit: str) -> bytes:
        return self._output("ls-tree", "-r", "-z", "--full-tree", commit)

    def ls_tree_entry(self, commit: str, path: str) -> bytes:
        return self._output("ls-tree", "-z", commit, "--", path)

    def ls_files(self) -> bytes:
        return self._output("ls-files", "-s", "-z")

    def _check_files(self) -> None:
        """Files git reads that a repository can make a FIFO or a device, which would block it.

        Checked before every git call: such an entry is ``internal``, naming the file. What
        lies deeper in the tree (a nested ``.gitignore``) is not looked for.
        """
        files = _files_git_reads(self._git_dir, self._common_dir, self.root)
        for name, path, allow_null, nofollow in files:
            _require_plain(path, name, allow_null, nofollow)

    def status(self) -> bytes:
        done = self._read(
            "status",
            "--porcelain=v2",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=all",
        )
        if done.returncode != 0:
            raise _internal(f"git status failed (exit {done.returncode})")
        # exit 0 in both cases, with changes left out of the listing
        if b"could not open directory" in done.stderr or b"Permission denied" in done.stderr:
            raise _internal("git status could not read part of the working tree")
        return done.stdout

    # objects; None when git cannot read it (a partial clone lacks it, say)

    def blob_size(self, name: str) -> int | None:
        done = self._read("cat-file", "-s", name)
        return int(done.stdout) if done.returncode == 0 else None

    def blob(self, name: str) -> bytes | None:
        done = self._read("cat-file", "blob", name)
        return done.stdout if done.returncode == 0 else None
