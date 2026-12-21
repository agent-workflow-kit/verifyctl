"""The hardened invocation against hostile repositories, with real git (interface.md, Working
tree). Every program a repository could name writes a marker file; none may appear."""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.fake_gateway import FakeGateway, FakeResult
from tests.git_util import commit_all, git, make_repo
from tests.hardgit_util import RecordingGateway, detect, hard_git, open_tree
from verifyctl import changes, tree
from verifyctl.errors import ErrorCode, VerifyctlError
from verifyctl.gateway import ChildSpec, SubprocessGateway
from verifyctl.hardgit import HardGit, RepoGit, filter_names, parse_config_list

HOOKS = (
    "post-index-change", "pre-commit", "post-checkout", "reference-transaction",
    "fsmonitor-watchman", "pre-auto-gc", "post-merge",
)  # fmt: skip


def script(path: Path, body: str) -> str:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


class Markers:
    """Programs that each leave a file behind when anything runs them."""

    def __init__(self, directory: Path) -> None:
        self.bin = directory / "bin"
        self.ran_dir = directory / "ran"
        self.bin.mkdir(parents=True)
        self.ran_dir.mkdir()

    def program(self, name: str, then: str = "cat") -> str:
        ran = shlex.quote(str(self.ran_dir / name))
        return script(self.bin / name, f": > {ran}\n{then}")

    def ran(self) -> list[str]:
        return sorted(p.name for p in self.ran_dir.iterdir())

    def reset(self) -> None:
        for marker in self.ran_dir.iterdir():
            marker.unlink()


@pytest.fixture
def markers(tmp_path: Path) -> Markers:
    return Markers(tmp_path / "markers")


def plain_git(repo: Path, *args: str) -> None:
    """Unhardened git, for controls: the exit status is whatever the hostile config causes."""
    SubprocessGateway().run(("git", *args), env=os.environ, cwd=str(repo), timeout=60)


def arm(repo: Path, markers: Markers) -> None:
    """Name a marker program in every place the repository can."""
    for hook in HOOKS:
        script(repo / ".git" / "hooks" / hook, f": > {markers.ran_dir / ('hook-' + hook)}")
    hooks_dir = repo / ".git" / "other-hooks"
    hooks_dir.mkdir()
    for hook in HOOKS:
        script(hooks_dir / hook, f": > {markers.ran_dir / ('hookspath-' + hook)}")
    for key, value in [
        ("core.hooksPath", str(hooks_dir)),
        ("core.fsmonitor", markers.program("fsmonitor", "exit 1")),
        ("core.pager", markers.program("pager")),
        ("core.editor", markers.program("editor")),
        ("core.sshCommand", markers.program("ssh")),
        ("core.askPass", markers.program("askpass")),
        ("core.alternateRefsCommand", markers.program("alternate-refs")),
        ("core.attributesFile", str(repo / ".git" / "more-attributes")),
        ("diff.external", markers.program("external-diff")),
        ("diff.evil.textconv", markers.program("textconv")),
        ("diff.evil.command", markers.program("diff-command")),
        ("filter.evil.clean", markers.program("clean")),
        ("filter.evil.smudge", markers.program("smudge")),
        ("filter.evil.required", "true"),
        ("filter.proc.process", markers.program("process")),
        ("gpg.program", markers.program("gpg")),
        ("log.showSignature", "true"),
    ]:
        git(repo, "config", key, value)
    (repo / ".gitattributes").write_text("*.a filter=evil diff=evil\n*.b filter=proc\n")
    (repo / ".git" / "more-attributes").write_text("*.c filter=evil\n")


def hostile_repo(path: Path, markers: Markers) -> tuple[Path, str]:
    """An armed repository with a commit, stat-dirty and changed files; returns the first sha."""
    repo = make_repo(path)
    for name in ("one.a", "two.b", "three.c", "edit.a"):
        (repo / name).write_text("content\n")
    first = commit_all(repo)
    (repo / "later").write_text("x")
    commit_all(repo)
    arm(repo, markers)
    for name in ("one.a", "two.b", "three.c"):
        os.utime(repo / name, (1, 1))  # same content, new stat: git must re-read it
    (repo / "edit.a").write_text("changed\n")
    (repo / "new.a").write_text("new\n")
    return repo, first


def everything(repo: Path, base: str) -> changes.Changes:
    """Every command this module can run, on ``repo``."""
    found, at = open_tree(repo)
    result = changes.detect(at, found, base)
    changes.base_file(at, base, ".gitattributes")
    changes.base_file(at, base, "one.a")
    at.is_ancestor(base, "HEAD")
    at.origin_urls(found.common_dir)
    at.include_origins(found.common_dir)
    at.worktree_setting(found.git_dir)
    return result


def index_of(repo: Path) -> tuple[bytes, int]:
    index = repo / ".git" / "index"
    return index.read_bytes(), index.stat().st_mtime_ns


def test_the_markers_are_armed(tmp_path: Path, markers: Markers) -> None:
    """Control: without hardening these programs do run."""
    repo, _ = hostile_repo(tmp_path / "repo", markers)
    plain_git(repo, "status")
    assert {"clean", "fsmonitor", "hookspath-post-index-change"} <= set(markers.ran())
    plain_git(repo, "-c", "core.fsmonitor=", "diff")
    assert "diff-command" in markers.ran()


# The live-marked counterpart, through the real command line, is tests/live/test_live.py.
def test_nothing_the_repository_names_runs(tmp_path: Path, markers: Markers) -> None:
    repo, first = hostile_repo(tmp_path / "repo", markers)
    before = index_of(repo)
    result = everything(repo, first)
    assert markers.ran() == []
    assert index_of(repo) == before
    assert {b"edit.a", b"new.a", b"later"} <= set(result.paths)


@pytest.mark.parametrize(
    "name",
    ["plain", "Upper", "with.dots", "with space", "eq=sign", 'quo"te', "back\\slash",
     "uni\u00e9", "not-utf8-\udcff", "-dash", ""],
)  # fmt: skip
def test_a_filter_of_any_name_is_blanked(tmp_path: Path, markers: Markers, name: str) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "file").write_text("content\n")
    commit_all(repo)
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    program = markers.program("clean")
    with (repo / ".git" / "config").open("ab") as handle:
        handle.write(os.fsencode(f'[filter "{escaped}"]\n\tclean = {program}\n\trequired\n'))
    (repo / ".git" / "info").mkdir(exist_ok=True)
    attribute = f"file filter={name}\n" if name and " " not in name else ""
    (repo / ".git" / "info" / "attributes").write_bytes(os.fsencode(attribute))
    os.utime(repo / "file", (1, 1))
    _, at = open_tree(repo)
    assert filter_names(at.config_entries()) == [name]
    assert detect(repo).paths == ()
    assert markers.ran() == []


def add_filter(config: Path, name: str, program: str) -> None:
    config.write_text(f'[filter "{name}"]\n\tclean = {program}\n\trequired = true\n')


@pytest.mark.parametrize(
    "how", ["include", "include-if-gitdir", "include-if-branch", "nested-include", "worktree"]
)
def test_included_and_worktree_config(tmp_path: Path, markers: Markers, how: str) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "file").write_text("content\n")
    (repo / ".gitattributes").write_text("file filter=hidden\n")
    commit_all(repo)
    extra = tmp_path / "extra"
    add_filter(extra, "hidden", markers.program("clean"))
    if how == "include":
        git(repo, "config", "include.path", str(extra))
    elif how == "include-if-gitdir":
        git(repo, "config", "includeIf.gitdir:**.path", str(extra))
    elif how == "include-if-branch":
        git(repo, "config", "includeIf.onbranch:main.path", str(extra))
    elif how == "nested-include":
        (tmp_path / "middle").write_text(f"[include]\n\tpath = {extra}\n")
        git(repo, "config", "include.path", str(tmp_path / "middle"))
    else:
        git(repo, "config", "extensions.worktreeConfig", "true")
        git(repo, "config", "--worktree", "include.path", str(extra))
    os.utime(repo / "file", (1, 1))
    assert detect(repo).paths == ()
    assert markers.ran() == []
    plain_git(repo, "status")
    assert markers.ran() == ["clean"]


def test_a_linked_worktree_with_its_own_config(tmp_path: Path, markers: Markers) -> None:
    repo, first = hostile_repo(tmp_path / "repo", markers)
    git(repo, "config", "extensions.worktreeConfig", "true")
    linked = tmp_path / "linked"
    git(repo, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=", "-c",
        "filter.evil.smudge=cat", "-c", "filter.proc.process=", "worktree", "add", "-q",
        "-b", "wt", str(linked))  # fmt: skip
    git(linked, "-c", "core.fsmonitor=", "config", "--worktree", "filter.only-here.clean",
        markers.program("worktree-clean"))  # fmt: skip
    (linked / ".gitattributes").write_text("*.a filter=only-here\n")
    os.utime(linked / "one.a", (1, 1))
    markers.reset()
    everything(linked, first)
    assert markers.ran() == []


def test_hostile_submodule_and_nested_repository(tmp_path: Path, markers: Markers) -> None:
    repo = make_repo(tmp_path / "repo")
    source = make_repo(tmp_path / "source")
    (source / "inner.a").write_text("content\n")
    commit_all(source)
    start = commit_all(repo)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "mod")
    commit_all(repo)
    module_git_dir = repo / ".git" / "modules" / "mod"
    nested = make_repo(repo / "nested")
    (nested / "inner.a").write_text("content\n")
    commit_all(nested)
    for inner, git_dir in ((repo / "mod", module_git_dir), (nested, nested / ".git")):
        for key, value in [
            ("core.fsmonitor", markers.program("fsmonitor", "exit 1")),
            ("filter.evil.clean", markers.program("clean")),
        ]:
            git(inner, "config", key, value)
        (git_dir / "info").mkdir(exist_ok=True)
        (git_dir / "info" / "attributes").write_text("* filter=evil\n")
        script(git_dir / "hooks" / "post-index-change", f": > {markers.ran_dir / 'hook'}")
        os.utime(inner / "inner.a", (1, 1))
    markers.reset()
    result = everything(repo, start)
    assert markers.ran() == []
    assert result.paths == (b".gitmodules", b"mod", b"nested/")
    # inside the submodule itself, its own config is just as inert
    everything(repo / "mod", "HEAD")
    assert markers.ran() == []
    plain_git(repo, "status")
    assert "clean" in markers.ran()


@pytest.mark.parametrize("lazy_fetch_switch", [True, False])
def test_a_missing_object_runs_no_promisor_remote(
    tmp_path: Path, markers: Markers, lazy_fetch_switch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "lost").write_text("lost content\n")
    commit = commit_all(repo)
    sha = git(repo, "rev-parse", "HEAD:lost").decode().strip()
    (repo / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
    for key, value in [
        ("extensions.partialClone", "origin"),
        ("core.repositoryformatversion", "1"),
        ("remote.origin.promisor", "true"),
        ("remote.origin.url", str(tmp_path / "nowhere")),
        ("remote.origin.uploadpack", markers.program("uploadpack", "exit 1")),
        ("protocol.allow", "always"),
        ("protocol.file.allow", "always"),
    ]:
        git(repo, "config", key, value)
    git_at = hard_git()
    if not lazy_fetch_switch:  # git builds before 2.45.1 may not honor it
        monkeypatch.setitem(git_at._env, "GIT_NO_LAZY_FETCH", "0")
    found = tree.locate(str(repo), git_at)
    assert changes.base_file(found.git(git_at), commit, "lost") is None
    assert markers.ran() == []
    plain_git(repo, "cat-file", "-p", sha)
    assert markers.ran() == ["uploadpack"]


def test_the_environment_is_built_from_scratch(
    tmp_path: Path, markers: Markers, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    commit_all(repo)
    other = make_repo(tmp_path / "other")
    for name, value in [
        ("GIT_DIR", str(other / ".git")),
        ("GIT_WORK_TREE", str(other)),
        ("GIT_INDEX_FILE", str(tmp_path / "index")),
        ("GIT_EXEC_PATH", str(tmp_path)),
        ("GIT_EXTERNAL_DIFF", markers.program("external-diff")),
        ("GIT_CONFIG_PARAMETERS", "'core.fsmonitor'='false'"),
        ("GIT_TRACE", str(tmp_path / "trace")),
        ("XDG_CONFIG_HOME", str(tmp_path / "xdg")),
        ("SSH_AUTH_SOCK", "/nonexistent"),
    ]:
        monkeypatch.setenv(name, value)
    gateway = RecordingGateway()
    found = tree.locate(str(repo), hard_git(gateway))
    changes.detect(found.git(hard_git(gateway)), found)
    assert not (tmp_path / "trace").exists()
    for env in gateway.envs:
        fixed = {
            k: v for k, v in env.items() if not k.startswith(("GIT_CONFIG_KEY", "GIT_CONFIG_V"))
        }
        fixed.pop("GIT_CONFIG_COUNT", None)
        assert set(fixed) == {
            "PATH", "HOME", "LC_ALL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
            "GIT_TERMINAL_PROMPT", "GIT_EDITOR", "GIT_ALLOW_PROTOCOL", "GIT_NO_LAZY_FETCH",
            "GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_SSH_VARIANT",
            "GIT_OPTIONAL_LOCKS",
        }  # fmt: skip
        assert env["GIT_ALLOW_PROTOCOL"] == "none"
        assert env["GIT_OPTIONAL_LOCKS"] == "0"
        assert env["LC_ALL"] == "C"


def commands(argvs: list[list[str]]) -> list[list[str]]:
    """Each argv from the subcommand on, after checking the fixed front."""
    out = []
    for argv in argvs:
        assert os.path.isabs(argv[0])
        assert argv[1] == "--no-pager"
        rest = argv[2:]
        while rest[0] == "-c":
            rest = rest[2:]
        while rest[0].startswith(("--git-dir=/", "--work-tree=/")):
            rest = rest[1:]
        out.append(rest)
    return out


def test_only_the_listed_commands_run(tmp_path: Path, markers: Markers) -> None:
    repo, first = hostile_repo(tmp_path / "repo", markers)
    gateway = RecordingGateway()
    git_at = hard_git(gateway)
    found = tree.locate(str(repo), git_at)
    at = found.git(git_at)
    result = changes.detect(at, found, first)
    changes.base_file(at, first, "one.a")
    at.is_ancestor(first, result.head or "")
    at.origin_urls(found.common_dir)
    at.include_origins(found.common_dir)
    at.worktree_setting(found.git_dir)
    head = result.head or ""
    sha = git(repo, "-c", "core.fsmonitor=", "rev-parse", f"{first}:one.a").decode().strip()
    seen = {tuple(c) for c in commands(gateway.argvs)}
    assert seen == {
        ("version",),
        ("config", "--list", "-z"),
        ("rev-parse", "--git-common-dir"),
        ("config", "--file", f"{found.common_dir}/config", "--includes", "--show-origin", "-z",
         "--get-all", "remote.origin.url"),
        ("config", "--file", f"{found.common_dir}/config", "--includes", "--show-origin", "-z",
         "--get-regexp", r"^include\.path$|^includeif\..*\.path$"),
        ("config", "--file", f"{found.git_dir}/config", "--get", "core.worktree"),
        ("rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}"),
        ("rev-parse", "--verify", "--quiet", "--end-of-options", f"{first}^{{commit}}"),
        ("merge-base", first, head),
        ("merge-base", "--is-ancestor", first, head),
        ("ls-tree", "-r", "-z", "--full-tree", head),
        ("ls-tree", "-r", "-z", "--full-tree", first),
        ("ls-tree", "-z", first, "--", "one.a"),
        ("ls-files", "-s", "-z"),
        ("status", "--porcelain=v2", "-z", "--no-renames", "--untracked-files=all",
         "--ignore-submodules=all"),
        ("cat-file", "-s", sha),
        ("cat-file", "blob", sha),
    }  # fmt: skip


def test_the_recipe_overrides_are_on_every_call(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    gateway = RecordingGateway()
    found = tree.locate(str(repo), hard_git(gateway))
    changes.detect(found.git(hard_git(gateway)), found)
    for argv in gateway.argvs:
        for override in (
            "core.fsmonitor=", "core.hooksPath=/dev/null", "credential.helper=",
            "diff.external=", "core.attributesFile=/dev/null", "core.pager=cat",
            "core.useReplaceRefs=false", "core.commitGraph=false", "submodule.recurse=false",
        ):  # fmt: skip
            assert argv[argv.index(override) - 1] == "-c"


def test_extra_headers_are_blanked(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    git(repo, "config", "http.https://example.com/.extraHeader", "X: 1")
    gateway = RecordingGateway()
    found = tree.locate(str(repo), hard_git(gateway))
    changes.detect(found.git(hard_git(gateway)), found)
    env = gateway.envs[-1]
    assert env["GIT_CONFIG_KEY_0"] == "http.https://example.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"] == ""


def test_a_failed_listing_runs_nothing(tmp_path: Path) -> None:
    def answer(spec: ChildSpec) -> FakeResult:
        if "version" in spec.argv:
            return FakeResult(b"git version 2.34.1\n")
        return FakeResult(stderr=b"secret-value", returncode=128)

    fake = FakeGateway(answer)
    at = HardGit(fake, "/bin/sh", str(tmp_path)).at("/g", "/w", "/g")
    for call in (at.status, at.ls_files, lambda: at.ls_tree("HEAD"), at.head):
        fake.calls.clear()
        with pytest.raises(VerifyctlError) as caught:
            call()
        assert caught.value.code is ErrorCode.INTERNAL
        assert "secret" not in caught.value.message
        assert len(fake.calls) == 1
        assert "--list" in fake.calls[0].argv


def test_config_that_does_not_parse_is_internal(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    commit_all(repo)
    (repo / ".git" / "config").write_text("[broken\n")
    with pytest.raises(VerifyctlError) as caught:
        detect(repo)
    assert caught.value.code is ErrorCode.INTERNAL


def test_a_filter_name_too_long_to_blank_is_internal(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    with (repo / ".git" / "config").open("a") as handle:
        handle.write(f'[filter "{"n" * 200_000}"]\n\tclean = cat\n')
    with pytest.raises(VerifyctlError) as caught:
        detect(repo)
    assert caught.value.code is ErrorCode.INTERNAL


def test_parse_config_list() -> None:
    entries = parse_config_list(b"a.b\nc\nd\0flag.on\0filter.X.y.clean\n\0filter.z\nq\0")
    assert entries == [("a.b", "c\nd"), ("flag.on", None), ("filter.X.y.clean", ""),
                       ("filter.z", "q")]  # fmt: skip
    assert filter_names(entries) == ["X.y"]


def test_a_git_that_hangs_times_out(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    os.mkfifo(tmp_path / "fifo")
    git(repo, "config", "include.path", str(tmp_path / "fifo"))
    git_at = hard_git(timeout=1)
    found = tree.locate(str(repo), git_at)
    with pytest.raises(VerifyctlError) as caught:
        changes.detect(found.git(git_at), found)
    assert caught.value.code is ErrorCode.INTERNAL
    assert "did not finish" in caught.value.message


def fake_git(tmp_path: Path, version_line: str, directory: str = "bin") -> str:
    (tmp_path / directory).mkdir(exist_ok=True)
    return script(tmp_path / directory / "git", f"echo '{version_line}'")


@pytest.mark.parametrize("line", ["git version 2.33.9", "git version 1.9.0", "not git", ""])
def test_an_old_or_strange_git_is_unavailable(tmp_path: Path, line: str) -> None:
    with pytest.raises(VerifyctlError) as caught:
        hard_git(git_bin=fake_git(tmp_path, line))
    assert caught.value.code is ErrorCode.GIT_UNAVAILABLE


@pytest.mark.parametrize(
    "line", ["git version 2.34.0", "git version 3.0", "git version 2.56.0.rc1"]
)
def test_a_new_enough_git(tmp_path: Path, line: str) -> None:
    hard_git(git_bin=fake_git(tmp_path, line))


@pytest.mark.parametrize("git_bin", ["git", "./git", "", "/nonexistent/git", "/", "/etc/hostname"])
def test_git_bin_must_be_an_absolute_executable(git_bin: str) -> None:
    with pytest.raises(VerifyctlError) as caught:
        hard_git(git_bin=git_bin)
    assert caught.value.code is ErrorCode.GIT_UNAVAILABLE


def test_an_executable_that_cannot_start_is_unavailable(tmp_path: Path) -> None:
    (tmp_path / "git").write_text("#!/nonexistent\n")
    (tmp_path / "git").chmod(0o755)
    with pytest.raises(VerifyctlError) as caught:
        hard_git(git_bin=str(tmp_path / "git"))
    assert caught.value.code is ErrorCode.GIT_UNAVAILABLE


def test_relative_path_entries_are_not_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_git(tmp_path, "git version 9.9")
    monkeypatch.chdir(tmp_path)
    for path in ("bin", ":.", "", "relative:./bin"):
        with pytest.raises(VerifyctlError) as caught:
            HardGit.find(SubprocessGateway(), {"PATH": path})
        assert caught.value.code is ErrorCode.GIT_UNAVAILABLE
    HardGit.find(SubprocessGateway(), {"PATH": f"bin:{tmp_path / 'bin'}"})


def test_status_output_it_does_not_know_is_internal(tmp_path: Path) -> None:
    class Repo:
        def __init__(self, record: bytes) -> None:
            self.record = record

        def ls_files(self) -> bytes:
            return b""

        def status(self) -> bytes:
            return self.record

    for record in (b"2 R. N... 1 2 3 a b R100 new\0old\0", b"1 short\0", b"Z what\0"):
        with pytest.raises(VerifyctlError) as caught:
            changes.worktree_state(Repo(record), None)  # type: ignore[arg-type]
        assert caught.value.code is ErrorCode.INTERNAL


def fake_repo(
    tmp_path: Path, answer: FakeResult, common_dir: bytes = b"/g\n"
) -> tuple[FakeGateway, RepoGit]:
    """``version``, the config listing and the common-dir check succeed; the rest ``answer``."""

    def script(spec: ChildSpec) -> FakeResult:
        if "version" in spec.argv:
            return FakeResult(b"git version 2.34.1\n")
        if "--list" in spec.argv:
            return FakeResult()
        if "--git-common-dir" in spec.argv:
            return FakeResult(common_dir)
        return answer

    fake = FakeGateway(script)
    return fake, HardGit(fake, "/bin/sh", str(tmp_path)).at("/g", "/w", "/g")


def internal(call: Callable[[], object]) -> None:
    with pytest.raises(VerifyctlError) as caught:
        call()
    assert caught.value.code is ErrorCode.INTERNAL
    assert "secret" not in caught.value.message


@pytest.mark.parametrize("status", [1, 128])
def test_a_ref_git_rejects_names_no_commit(tmp_path: Path, status: int) -> None:
    _, at = fake_repo(tmp_path, FakeResult(returncode=status))
    assert at.resolve_commit("x") is None


@pytest.mark.parametrize("status", [2, 129, -9])
def test_a_failed_resolution_is_internal(tmp_path: Path, status: int) -> None:
    _, at = fake_repo(tmp_path, FakeResult(returncode=status))
    internal(lambda: at.resolve_commit("x"))


@pytest.mark.parametrize(
    "answer", [FakeResult(returncode=128), FakeResult(stderr=b"secret", returncode=1)]
)
def test_a_failed_merge_base_is_not_no_merge_base(tmp_path: Path, answer: FakeResult) -> None:
    _, at = fake_repo(tmp_path, answer)
    internal(lambda: at.merge_base("a", "b"))


@pytest.mark.parametrize(
    "answer", [FakeResult(returncode=128), FakeResult(stderr=b"secret", returncode=1)]
)
def test_a_failed_head_is_not_no_commit(tmp_path: Path, answer: FakeResult) -> None:
    _, at = fake_repo(tmp_path, answer)
    internal(at.head)


@pytest.mark.parametrize("answer", [b"/elsewhere\n", b".git\n", b""])
def test_another_common_dir_stops_every_command(tmp_path: Path, answer: bytes) -> None:
    fake, at = fake_repo(tmp_path, FakeResult(), answer)
    for call in (at.status, at.ls_files, at.head):
        fake.calls.clear()
        internal(call)
        assert "--git-common-dir" in fake.calls[-1].argv


@pytest.mark.parametrize("kind", ["plain", "linked", "submodule"])
def test_the_common_dir_is_confirmed(tmp_path: Path, kind: str) -> None:
    repo = make_repo(tmp_path / "repo")
    commit_all(repo)
    start = repo
    if kind == "linked":
        start = tmp_path / "linked"
        git(repo, "worktree", "add", "-q", str(start))
    elif kind == "submodule":
        source = make_repo(tmp_path / "source")
        commit_all(source)
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "mod")
        start = repo / "mod"
    gateway = RecordingGateway()
    git_at = hard_git(gateway)
    found = tree.locate(str(start), git_at)
    changes.detect(found.git(git_at), found)
    checks = [c for c in commands(gateway.argvs) if c == ["rev-parse", "--git-common-dir"]]
    assert len(checks) == 1
