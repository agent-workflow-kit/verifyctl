"""``validate --probe`` (issue #75): file-system lookups only, on real repositories.

Nothing a declaration names is ever executed: the executables here would write a marker or hang
if they were, and the tests look for the marker and for every child the gateway started.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from tests import schema_util
from tests.git_util import commit_all, git, make_repo
from verifyctl import cli, globs
from verifyctl import probe as probe_module
from verifyctl.gateway import ChildSpec, SubprocessGateway

ID = "github.com/example/shop"
PROBE_CODES = {
    "executable_not_found",
    "executable_not_executable",
    "executable_outside_tree",
    "wrapper_not_found",
    "wrapper_not_executable",
    "hook_not_found",
    "hook_not_executable",
    "glob_unmatched",
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = make_repo(tmp_path / "shop")
    git(path, "remote", "add", "origin", f"https://{ID}.git")
    monkeypatch.chdir(path)
    return path


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The argv of every child the gateway starts."""
    argvs: list[tuple[str, ...]] = []
    real = SubprocessGateway.start

    def start(gateway: SubprocessGateway, spec: ChildSpec):
        argvs.append(tuple(spec.argv))
        return real(gateway, spec)

    monkeypatch.setattr(SubprocessGateway, "start", start)
    return argvs


def configure(entry: dict[str, Any] | None = None, **other: Any) -> None:
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    repos = {ID: {"enabled": True, **(entry or {})}}
    path.write_text(json.dumps({"repos": repos, **other}), encoding="utf-8")


def declare(root: Path, declaration: dict[str, Any]) -> None:
    (root / ".verifyctl.yaml").write_text(json.dumps(declaration), encoding="utf-8")


def lite(*runs: list[str], dir: str = ".") -> dict[str, Any]:
    steps = [{"name": f"s{i}", "run": run, "dir": dir} for i, run in enumerate(runs)]
    return {"version": 1, "lite": steps, "full": []}


def script(path: Path, body: str = "", mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(mode)
    return path


def with_path(monkeypatch: pytest.MonkeyPatch, *entries: str) -> None:
    """PATH of the command: the entries, then the real one (git must be found)."""
    monkeypatch.setenv("PATH", os.pathsep.join([*entries, os.environ["PATH"]]))


def probe(capsys: pytest.CaptureFixture[str], *argv: str, code: int = 0) -> dict[str, Any]:
    capsys.readouterr()
    assert cli.main(["validate", "--probe", *argv, "--json"]) == code
    out = capsys.readouterr().out
    assert out.endswith("\n") and out.count("\n") == 1
    document = json.loads(out)
    schema_util.assert_valid("cli/validate", document)
    return document


def found(document: dict[str, Any], *codes: str) -> list[str]:
    wanted = set(codes) or PROBE_CODES
    return [w["message"] for w in document["warnings"] if w["code"] in wanted]


def only(document: dict[str, Any], code: str) -> str:
    messages = found(document, code)
    assert len(messages) == 1, document["warnings"]
    return messages[0]


@pytest.fixture
def bare_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty directory first on PATH."""
    directory = tmp_path / "bin"
    directory.mkdir()
    with_path(monkeypatch, str(directory))
    return directory


# --- the flag itself ---


def test_plain_validate_is_unchanged(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    declare(repo, lite(["no-such-tool-xyz"]))
    configure({"step_wrapper": ["/nonexistent/wrap"]})
    capsys.readouterr()
    assert cli.main(["validate", "--json"]) == 0
    plain = json.loads(capsys.readouterr().out)
    assert "probe" not in plain
    assert not PROBE_CODES & {w["code"] for w in plain["warnings"]}
    assert cli.main(["validate"]) == 0
    assert "probe" not in capsys.readouterr().out
    # The same call with the flag is the plain document plus the findings and `probe`.
    probed = probe(capsys)
    assert {k: v for k, v in probed.items() if k not in ("probe", "warnings")} == {
        k: v for k, v in plain.items() if k != "warnings"
    }
    assert probed["warnings"][: len(plain["warnings"])] == plain["warnings"]
    assert probed["probe"] == {"checked": 1, "omitted": 0}


def test_a_clean_declaration_has_no_finding(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(bare_path / "tool")
    declare(repo, lite(["tool", "x"], ["sh", "-c", "true"]))
    configure()
    document = probe(capsys)
    assert found(document) == []
    assert document["probe"] == {"checked": 2, "omitted": 0}


def test_the_human_form_names_the_count(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(["missing-tool-xyz"]))
    configure()
    capsys.readouterr()
    assert cli.main(["validate", "--probe"]) == 0
    out = capsys.readouterr().out
    assert "warning: executable_not_found:" in out
    assert out.rstrip("\n").endswith("probe: 1 checked")


def test_findings_do_not_change_the_exit_code_and_an_invalid_config_still_exits_2(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(["missing-tool-xyz"]))
    configure()
    assert cli.main(["validate", "--probe"]) == 0
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "verifyctl" / "config.yaml"
    path.write_text("repos: 3\n", encoding="utf-8")
    assert cli.main(["validate", "--probe"]) == 2


def test_a_tree_with_no_declaration_probes_only_the_config(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configure({"hooks": {"pre_run": ["/nonexistent/hook"]}})
    document = probe(capsys)
    assert only(document, "hook_not_found")
    assert document["probe"] == {"checked": 1, "omitted": 0}


def test_outside_a_working_tree_nothing_is_probed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    configure({"hooks": {"pre_run": ["/nonexistent/hook"]}})
    document = probe(capsys)
    assert document["repo"] is None
    assert found(document) == []
    assert document["probe"] == {"checked": 0, "omitted": 0}


# --- the first entry of a step, by PATH ---


def test_a_missing_name_is_not_found(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(["missing-tool-xyz"]))
    configure()
    message = only(probe(capsys), "executable_not_found")
    assert "missing-tool-xyz" in message and "lite step s0" in message
    assert message.startswith(".verifyctl.yaml: ")


def test_a_file_without_execute_permission_is_not_executable(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(bare_path / "tool", mode=0o644)
    declare(repo, lite(["tool"]))
    configure()
    assert only(probe(capsys), "executable_not_executable")


def test_a_later_executable_on_path_is_found(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    script(tmp_path / "a" / "tool", mode=0o644)
    script(tmp_path / "b" / "tool")
    with_path(monkeypatch, str(tmp_path / "a"), str(tmp_path / "b"))
    declare(repo, lite(["tool"]))
    configure()
    assert found(probe(capsys)) == []


def test_a_directory_on_path_is_not_a_command(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (bare_path / "tool").mkdir()
    declare(repo, lite(["tool"]))
    configure()
    assert only(probe(capsys), "executable_not_found")


def test_relative_and_empty_path_entries_are_not_searched(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    script(repo / "rel" / "tool")
    script(repo / "tool")
    monkeypatch.setenv("PATH", os.pathsep.join(["", "rel", ".", str(Path(os.environ["PATH"]))]))
    declare(repo, lite(["tool"]))
    configure()
    assert only(probe(capsys), "executable_not_found")


def test_drop_env_path_leaves_no_search_path(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(bare_path / "tool")
    declare(repo, lite(["tool"]))
    configure(drop_env=["PATH"])
    assert only(probe(capsys), "executable_not_found")


def test_per_repo_extra_drop_env_applies(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(bare_path / "tool")
    declare(repo, lite(["tool"]))
    configure({"extra_drop_env": ["PATH"]})
    assert only(probe(capsys), "executable_not_found")


# --- a name with a slash ---


def test_a_relative_name_is_resolved_from_the_steps_dir(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(repo / "sub" / "tools" / "run.sh")
    declare(repo, lite(["./tools/run.sh"], dir="sub"))
    configure()
    assert found(probe(capsys)) == []
    declare(repo, lite(["./tools/run.sh"], dir="."))
    assert only(probe(capsys), "executable_not_found")


def test_a_relative_name_without_execute_permission(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(repo / "run.sh", mode=0o644)
    declare(repo, lite(["./run.sh"]))
    configure()
    assert only(probe(capsys), "executable_not_executable")


def test_a_symlink_inside_the_tree_is_followed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(repo / "real" / "run.sh")
    (repo / "link").symlink_to("real/run.sh")
    (repo / "dirlink").symlink_to("real")
    declare(repo, lite(["./link"], ["./dirlink/run.sh"]))
    configure()
    assert found(probe(capsys)) == []


def test_a_symlink_out_of_the_tree_is_outside_and_its_target_is_not_touched(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    outside = script(tmp_path / "elsewhere" / "tool")
    (repo / "tool").symlink_to(outside)
    (repo / "viadir").symlink_to(tmp_path / "elsewhere")
    (repo / "rel").symlink_to("../elsewhere/tool")
    declare(repo, lite(["./tool"], ["./viadir/tool"], ["./rel"], ["./../elsewhere/tool"]))
    configure()
    touched: list[str] = []
    for name in ("stat", "lstat", "access", "readlink"):
        real = getattr(os, name)

        def spy(path, *args, _real=real, **kwargs):
            touched.append(os.fsdecode(path))
            return _real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, spy)
    document = probe(capsys)
    assert len(found(document, "executable_outside_tree")) == 4
    assert not [p for p in touched if p.startswith(str(tmp_path / "elsewhere"))]


def test_a_symlink_loop_is_not_found(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "a").symlink_to("b")
    (repo / "b").symlink_to("a")
    (repo / "self").symlink_to("self")
    declare(repo, lite(["./a"], ["./self"], ["./a/x"]))
    configure()
    document = probe(capsys)
    assert len(found(document, "executable_not_found")) == 3


def test_a_long_symlink_chain_is_not_found(repo: Path, capsys) -> None:
    script(repo / "end")
    previous = "end"
    for number in range(60):
        (repo / f"l{number}").symlink_to(previous)
        previous = f"l{number}"
    declare(repo, lite(["./l59"], ["./l10"]))
    configure()
    document = probe(capsys)
    assert len(found(document, "executable_not_found")) == 1
    assert "l59" in only(document, "executable_not_found")


def test_a_fifo_where_a_file_is_expected_is_not_found_and_does_not_block(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    os.mkfifo(repo / "fifo")
    declare(repo, lite(["./fifo"]))
    configure()
    began = time.monotonic()
    assert only(probe(capsys), "executable_not_found")
    assert time.monotonic() - began < 30


def test_a_device_is_not_found(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    declare(repo, lite(["/dev/null"], ["/dev/zero"]))
    configure()
    assert len(found(probe(capsys), "executable_not_found")) == 2


def test_an_absolute_name_is_stat_ed_as_it_is_and_is_never_outside(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = script(tmp_path / "abs" / "good")
    plain = script(tmp_path / "abs" / "plain", mode=0o644)
    declare(
        repo,
        lite([str(good)], [str(plain)], [str(tmp_path / "abs" / "gone")], [str(tmp_path / "abs")]),
    )
    configure()
    document = probe(capsys)
    assert len(found(document, "executable_not_executable")) == 1
    assert len(found(document, "executable_not_found")) == 2
    assert not found(document, "executable_outside_tree")


def test_a_symlink_as_an_absolute_name_is_followed(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = script(tmp_path / "abs" / "good")
    (tmp_path / "abs" / "ln").symlink_to(good)
    declare(repo, lite([str(tmp_path / "abs" / "ln")]))
    configure()
    assert found(probe(capsys)) == []


def test_a_name_with_a_dot_dot_that_stays_inside_is_resolved(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(repo / "a" / "tool")
    (repo / "b").mkdir()
    declare(repo, lite(["../a/tool"], dir="b"))
    configure()
    assert found(probe(capsys)) == []


# --- only the declaration in force; a step wrapper ---


def test_an_unused_committed_file_is_not_probed(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    declare(repo, lite(["/unused-marker-path/tool"], ["./unused-marker-rel"]))
    configure({"enabled": False})
    touched: list[str] = []
    real = os.stat

    def spy(path, *args, **kwargs):
        touched.append(os.fsdecode(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", spy)
    document = probe(capsys)
    assert found(document) == []
    assert not [p for p in touched if "unused-marker" in p]
    assert document["probe"]["checked"] == 0


def test_a_user_config_declaration_is_probed_and_the_committed_one_is_not(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(["committed-missing-xyz"]))
    configure({"declaration": lite(["config-missing-xyz"])})
    document = probe(capsys)
    message = only(document, "executable_not_found")
    assert "config-missing-xyz" in message and message.startswith("user config: ")


def test_a_repository_with_a_step_wrapper_does_not_probe_its_steps(
    repo: Path, tmp_path: Path, bare_path: Path, capsys
) -> None:
    wrapper = script(tmp_path / "wrap")
    declare(repo, lite(["missing-tool-xyz"]))
    configure({"step_wrapper": [str(wrapper), "--"]})
    document = probe(capsys)
    assert found(document) == []
    assert document["probe"] == {"checked": 1, "omitted": 0}


def test_a_missing_or_plain_wrapper_is_reported(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(["x"]))
    configure({"step_wrapper": [str(tmp_path / "nowrap"), "--"]})
    assert only(probe(capsys), "wrapper_not_found")
    script(tmp_path / "nowrap", mode=0o644)
    assert only(probe(capsys), "wrapper_not_executable")


def test_the_wrapper_of_repo_defaults_is_probed(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(["x"]))
    configure(repo_defaults={"step_wrapper": [str(tmp_path / "nowrap")]})
    assert only(probe(capsys), "wrapper_not_found")


# --- hooks ---


def test_hooks_are_probed_from_the_entry_and_from_repo_defaults(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(tmp_path / "post", mode=0o644)
    declare(repo, lite(["/bin/sh"]))
    configure(
        {"hooks": {"pre_run": [str(tmp_path / "pre"), "arg"]}},
        repo_defaults={
            "hooks": {"pre_run": [str(tmp_path / "other")], "post_run": [str(tmp_path / "post")]}
        },
    )
    document = probe(capsys)
    assert "hooks.pre_run" in only(document, "hook_not_found")
    assert "pre" in only(document, "hook_not_found")
    assert "hooks.post_run" in only(document, "hook_not_executable")
    assert document["probe"]["checked"] == 3


def test_a_working_hook_has_no_finding(repo: Path, tmp_path: Path, capsys) -> None:
    declare(repo, lite(["/bin/sh"]))
    configure({"hooks": {"pre_run": [str(script(tmp_path / "pre")), "--flag"]}})
    assert found(probe(capsys)) == []


# --- nothing is executed ---


def test_nothing_that_is_named_is_ever_executed(
    repo: Path,
    tmp_path: Path,
    bare_path: Path,
    started: list[tuple[str, ...]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "ran"
    body = f"echo ran >> {marker}\nsleep 600\n"
    script(bare_path / "bytool", body)
    script(repo / "reltool", body)
    wrapper = script(tmp_path / "wrapper", body)
    pre = script(tmp_path / "pre", body)
    post = script(tmp_path / "post", body)
    declare(repo, {**lite(["bytool"], ["./reltool"], [str(pre)]), "full": []})
    configure(
        {"hooks": {"pre_run": [str(pre)], "post_run": [str(post)]}},
    )
    probe(capsys)
    configure({"step_wrapper": [str(wrapper)], "hooks": {"pre_run": [str(pre)]}})
    probe(capsys)
    assert not marker.exists()
    assert started, "git should have run"
    assert {os.path.basename(argv[0]) for argv in started} == {"git"}


# --- text from the tree ---


def test_hostile_names_are_cleaned_and_cut(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = "ev\u202eil\x1b[31m\nX\r\u200bname" + "y" * 900
    declare(repo, lite([hostile], ["./" + hostile]))
    configure()
    capsys.readouterr()
    assert cli.main(["validate", "--probe"]) == 0
    human = capsys.readouterr().out
    assert len(human.splitlines()) == 4  # valid line, two warnings, the probe line
    for ch in "\u202e\x1b\r\u200b":
        assert ch not in human
    document = probe(capsys)
    for message in found(document):
        assert len(message) <= 200
        assert not any(c in message for c in "\u202e\x1b\r\n\u200b")
        assert "\ufffd" in message


def test_at_most_100_findings_are_given_and_the_rest_counted(
    repo: Path, bare_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare(repo, lite(*[[f"missing-{n}"] for n in range(130)]))
    configure()
    document = probe(capsys)
    assert len(found(document)) == 100
    assert document["probe"] == {"checked": 130, "omitted": 30}


# --- globs ---


def packages(**globs: list[str]) -> dict[str, Any]:
    return {
        "version": 1,
        "packages": {
            name: {"globs": patterns, "lite": [{"name": "t", "run": ["/bin/true"]}], "full": []}
            for name, patterns in globs.items()
        },
    }


def test_a_glob_that_matches_no_tracked_file_is_unmatched(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "svc" / "a").mkdir(parents=True)
    (repo / "svc" / "a" / "f.txt").write_text("x", encoding="utf-8")
    declare(repo, packages(api=["svc/*", "svc/*/f.txt"], web=["nothing/*", "*/zzz"]))
    commit_all(repo)
    configure()
    document = probe(capsys)
    messages = found(document, "glob_unmatched")
    assert len(messages) == 2
    assert any("packages.web.globs" in m and "nothing/*" in m for m in messages)
    assert any("*/zzz" in m for m in messages)
    assert document["probe"]["checked"] == 6  # four patterns, two steps


def test_an_untracked_file_does_not_match(repo: Path, capsys) -> None:
    (repo / "keep").write_text("x", encoding="utf-8")
    commit_all(repo)
    (repo / "later").mkdir()
    (repo / "later" / "f").write_text("x", encoding="utf-8")
    declare(repo, packages(p=["later/*"]))
    configure()
    assert only(probe(capsys), "glob_unmatched")


def test_a_repository_with_nothing_tracked_says_nothing_about_globs(repo: Path, capsys) -> None:
    declare(repo, packages(p=["svc/*"]))
    configure()
    document = probe(capsys)
    assert found(document) == []


def test_globs_are_not_probed_for_an_unused_file(repo: Path, capsys) -> None:
    (repo / "keep").write_text("x", encoding="utf-8")
    commit_all(repo)
    declare(repo, packages(p=["svc/*"]))
    configure({"enabled": False})
    assert found(probe(capsys)) == []


def test_hostile_tracked_names_do_not_break_the_glob_probe(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = os.fsencode(repo) + b"/d"
    os.mkdir(directory)
    for name in (b"bad\xff\xfename", b"ctl\x01\x1b[2Jx", "bidi\u202ex".encode()):
        with open(directory + b"/" + name, "wb") as handle:
            handle.write(b"x")
    commit_all(repo)
    declare(repo, packages(p=["d/*"], q=["d/zzz*"]))
    configure()
    document = probe(capsys)
    assert len(found(document, "glob_unmatched")) == 1


def test_one_pass_gives_the_findings_and_counts_the_match_calls(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    big = repo / "d"
    big.mkdir()
    for number in range(100):
        (big / f"f{number:02}").write_text("", encoding="utf-8")
    commit_all(repo)
    declare(repo, packages(p=["d/*", "d/f*", "d/*0", "d/f0*", "d/zz*", "*/qq"]))
    configure()
    calls: list[str] = []
    real = globs.matches

    def counting(pattern: str, path: bytes) -> bool:
        calls.append(pattern)
        return real(pattern, path)

    monkeypatch.setattr(globs, "matches", counting)
    document = probe(capsys)
    messages = found(document, "glob_unmatched")
    assert len(messages) == 2
    assert any("d/zz*" in m for m in messages) and any("*/qq" in m for m in messages)
    # the four answered patterns stop at the first file, the other two see all 100
    assert len(calls) == 6 + 2 * 99
    assert len(calls) <= probe_module.MAX_GLOB_WORK + 100
    assert document["probe"]["checked"] == 7


def test_the_work_cap_leaves_unanswered_patterns_unjudged(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "d").mkdir()
    for name in ("a", "b", "c"):
        (repo / "d" / name).write_text("", encoding="utf-8")
    commit_all(repo)
    monkeypatch.setattr(probe_module, "MAX_GLOB_WORK", 3)
    calls: list[str] = []
    real = globs.matches

    def counting(pattern: str, path: bytes) -> bool:
        calls.append(pattern)
        return real(pattern, path)

    monkeypatch.setattr(globs, "matches", counting)
    # "d/a" is answered by the first file; "zzz/x" needs no match call; the others are not judged
    declare(repo, packages(p=["d/a", "zzz/x", "*/n1", "*/n2", "*/n3"]))
    configure()
    document = probe(capsys)
    messages = found(document, "glob_unmatched")
    assert len(messages) == 1 and "zzz/x" in messages[0]
    assert len(calls) <= 3
    assert document["probe"]["checked"] == 1 + 2  # the step and two judged patterns


def test_a_pattern_past_the_cap_is_silent_and_an_earlier_answer_still_counts(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "d").mkdir()
    (repo / "d" / "a").write_text("", encoding="utf-8")
    commit_all(repo)
    monkeypatch.setattr(probe_module, "MAX_GLOB_WORK", 1)
    declare(repo, packages(p=["d/a", "*/n1"]))
    configure()
    document = probe(capsys)
    assert found(document, "glob_unmatched") == []
    assert document["probe"]["checked"] == 1 + 1


def test_a_gitlink_or_tracked_symlink_stands_for_what_lies_below_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "keep").write_text("x", encoding="utf-8")
    (repo / "lnk").symlink_to("keep")
    head = commit_all(repo)
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    declare(repo, packages(p=["sub/*", "lnk/*", "sub/**/x", "other/*"]))
    configure()
    messages = found(probe(capsys), "glob_unmatched")
    assert len(messages) == 1 and "other/*" in messages[0]


def test_the_same_pattern_in_two_packages_is_one_lookup(repo: Path, capsys) -> None:
    (repo / "f").write_text("x", encoding="utf-8")
    commit_all(repo)
    declare(repo, packages(a=["zzz/*"], b=["zzz/*"]))
    configure()
    document = probe(capsys)
    assert len(found(document, "glob_unmatched")) == 2
    assert document["probe"]["checked"] == 3  # one pattern, two steps


def test_the_mode_of_a_file_is_what_matters_not_its_content(repo: Path, capsys) -> None:
    # A tracked symlink and a tracked executable are files to the probe, and none is opened.
    (repo / "t").symlink_to("/nonexistent/anywhere")
    commit_all(repo)
    declare(repo, packages(p=["t"]))
    configure()
    assert found(probe(capsys)) == []
    assert stat.S_ISLNK(os.lstat(repo / "t").st_mode)


# --- the walk: a component followed by another must be a directory ---


def test_a_component_followed_by_another_must_be_a_directory(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "bin").mkdir()
    os.mkfifo(repo / "bin" / "fifo")
    script(repo / "bin" / "ok")
    script(repo / "bin" / "tool")
    script(repo / "evil")
    script(repo / "plain", mode=0o644)
    (repo / "bin" / "lnk").symlink_to("ok")
    names = [
        "bin/fifo/../evil",
        "bin/ok/../ok",
        "bin/tool/",
        "bin/tool/.",
        "bin/lnk/",
        "bin/lnk/../ok",
        "plain/",
    ]
    declare(repo, lite(*[[name] for name in names]))
    configure()
    document = probe(capsys)
    assert len(found(document, "executable_not_found")) == len(names)
    assert not found(document, "executable_not_executable")


def test_dot_and_empty_components_and_a_real_directory_are_still_walked(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(repo / "bin" / "ok")
    (repo / "dirlink").symlink_to("bin")
    declare(
        repo, lite(["bin//./ok"], ["./bin/./../bin/ok"], ["dirlink/./ok"], ["dirlink/../bin/ok"])
    )
    configure()
    assert found(probe(capsys)) == []


# --- the walk: links, the root and dir ---


def touched_paths(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    touched: list[str] = []
    for name in ("stat", "lstat", "access", "readlink"):
        real = getattr(os, name)

        def spy(path, *args, _real=real, **kwargs):
            touched.append(os.fsdecode(path))
            return _real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, spy)
    return touched


def test_an_absolute_link_under_the_root_is_followed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script(repo / "real" / "run")
    (repo / "abs").symlink_to(repo.resolve() / "real" / "run")
    declare(repo, lite(["./abs"]))
    configure()
    assert found(probe(capsys)) == []


def test_an_absolute_link_to_a_sibling_with_the_root_as_prefix_is_outside(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    sibling = script(tmp_path / "shop-other" / "tool")
    (repo / "x").symlink_to(sibling)
    declare(repo, lite(["./x"]))
    configure()
    touched = touched_paths(monkeypatch)
    assert only(probe(capsys), "executable_outside_tree")
    assert not [p for p in touched if p.startswith(str(tmp_path / "shop-other"))]


def test_dot_dot_at_the_root_through_a_link_is_outside(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    script(tmp_path / "elsewhere" / "tool")
    (repo / "d").mkdir()
    (repo / "d" / "l").symlink_to("../../elsewhere/tool")
    (repo / "up").symlink_to("..")
    declare(repo, lite(["./d/l"], ["./up/elsewhere/tool"]))
    configure()
    touched = touched_paths(monkeypatch)
    assert len(found(probe(capsys), "executable_outside_tree")) == 2
    assert not [p for p in touched if p.startswith(str(tmp_path / "elsewhere"))]


def test_a_dir_that_is_a_link_out_of_the_tree_is_refused_by_the_declaration_check(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Intended: `dir` is checked when the declaration is loaded ("not a directory inside the
    # tree"), so the probe never walks it.
    script(tmp_path / "elsewhere" / "tool")
    (repo / "outl").symlink_to(tmp_path / "elsewhere")
    declare(repo, lite(["./tool"], dir="outl"))
    configure()
    capsys.readouterr()
    assert cli.main(["validate", "--probe", "--json"]) == 2
    assert "not a directory inside the tree" in capsys.readouterr().out
