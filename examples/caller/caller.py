#!/usr/bin/env python3
"""An example caller of verifyctl: a lead and several workers, through the public interface only.

This script acts as the tool that calls `verifyctl` (a worker harness, a lead, a wrapper). It uses
only `subprocess`, exit codes, JSON and the files `--output` writes. It imports nothing from
`verifyctl`. It builds scratch repositories with real git under a scratch directory, a private
`HOME` and private XDG directories, so nothing of the real user config or state is touched.

    python3 caller.py --work /path/to/empty/scratch --verifyctl /path/to/verifyctl \\
        [--schemas /path/to/verifyctl/schemas] [--monorepo /path/to/verifyctl/examples/monorepo]

It prints one line per call (label, exit code, result and reason) and, at the end, every
discrepancy between what the interface documents (README: "Calling verifyctl from a tool") and
what was observed. It exits 0 if there was none, 1 otherwise. Every JSON document received is
validated against the schemas of the tool under test, which it reads with `verifyctl schema`
(`--schemas DIR` uses a directory instead); that needs the `jsonschema` package, and the script
refuses to run (exit 2) without it unless `--no-schema-check` is given, and then says at
the end that schema validation was skipped.

The expected exit codes and reasons of each call are written into this script by its author from
the README table; they are not read from verifyctl. The "=>" text after each call is only
informational (a reading of the exit code, as the table gives it).

It starts a few `sleep`s and shell scripts it wrote itself, and it signals only the `verifyctl`
processes it started. If the script itself fails or is interrupted, it sends SIGTERM to each
`verifyctl` it started that still runs, waits for it, and reports a discrepancy. It is inert
otherwise: no network, no credentials. The scratch directory is left in place.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent

CHECK_SH = """\
# A "check": fails while a BROKEN file exists, can be made slow or hang through the environment.
if [ -n "$CALLER_PIDFILE" ]; then echo $$ > "$CALLER_PIDFILE"; fi
if [ -e BROKEN ]; then echo "check failed: BROKEN exists"; exit 1; fi
if [ -n "$CALLER_CHILDFILE" ]; then
  sleep "${CALLER_SLEEP:-0}" &
  echo $! > "$CALLER_CHILDFILE"
  wait $!
else
  sleep "${CALLER_SLEEP:-0}"
fi
echo "check ok"
"""

SINGLE_DECLARATION = """\
version: 1
lite:
  - name: check
    run: [sh, scripts/check.sh]
    timeout: 5m
full:
  - name: full-check
    run: [sh, scripts/check.sh]
    timeout: 5m
"""

CONFIG = """\
repos:
  github.com/example/single:
    enabled: true
  github.com/example/monorepo:
    enabled: true
  github.com/example/broken:
    enabled: true
"""

BROKEN_DECLARATION = """\
version: 1
lite:
  - name: no-such-tool
    run: [./no-such-tool]
"""

UNENABLED = "repos: {}\n"


class Caller:
    """Runs verifyctl, reads exit code and JSON the way the README says, records discrepancies."""

    def __init__(self, work: Path, verifyctl: str, schemas: dict[str, Any] | None) -> None:
        self.work = work
        self.verifyctl = verifyctl
        self.schemas = schemas
        self.home = work / "home"
        self.config_file = self.home / "config" / "verifyctl" / "config.yaml"
        self.out_dir = work / "outputs"  # --output files live outside every working tree
        self.discrepancies: list[str] = []
        self.calls = 0
        self.started: list[subprocess.Popen[str]] = []  # every verifyctl this caller started
        self.validator_for: Any = self._make_validator()

    # environment ----------------------------------------------------------------------------

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_STATE_HOME": str(self.home / "state"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",
        }
        env.update(extra or {})
        return env

    # schemas --------------------------------------------------------------------------------

    def _make_validator(self) -> Any:
        if self.schemas is None:
            return None
        from jsonschema import Draft202012Validator
        from referencing import Registry, Resource

        docs = self.schemas
        registry = Registry().with_resources(
            [(d["$id"], Resource.from_contents(d)) for d in docs.values()]
        )

        def make(name: str) -> Any:
            return Draft202012Validator(docs[name], registry=registry)

        return make

    def validate_document(self, schema: str, doc: Any, label: str) -> None:
        if self.validator_for is None:
            return
        problems = [e.message for e in self.validator_for(schema).iter_errors(doc)]
        if problems:
            self.discrepancy(f"{label}: JSON does not match schemas/{schema}.json: {problems}")

    # recording ------------------------------------------------------------------------------

    def discrepancy(self, text: str) -> None:
        self.discrepancies.append(text)
        print(f"  !! DISCREPANCY: {text}")

    def schema_for(self, command: str, doc: dict[str, Any]) -> str:
        if is_error_envelope(doc):
            return "cli/error"
        if command == "run":
            return "cli/run-dry-run" if doc.get("dry_run") else "cli/run"
        return f"cli/{command}"

    # one call -------------------------------------------------------------------------------

    def argv(self, args: list[str], output: Path | None) -> list[str]:
        full = [self.verifyctl, *args, "--json"]
        if output is not None:
            full += ["--output", str(output)]
        return full

    def read_result(
        self, label: str, args: list[str], code: int, stdout: str, output: Path | None
    ) -> dict[str, Any] | None:
        self.calls += 1
        try:
            doc = json.loads(stdout) if stdout.strip() else None
        except json.JSONDecodeError:
            self.discrepancy(f"{label}: stdout is not JSON")
            doc = None
        if doc is not None:
            self.validate_document(self.schema_for(args[0], doc), doc, label)
        if output is not None and output.exists():
            try:
                file_doc = json.loads(output.read_text())
            except json.JSONDecodeError:
                file_doc = "<not JSON>"
            if file_doc != doc:
                self.discrepancy(f"{label}: --output file differs from stdout")
        elif output is not None and code != 1:
            self.discrepancy(f"{label}: no --output file written (exit {code})")
        shown = ""
        if isinstance(doc, dict):
            if is_error_envelope(doc):
                shown = f"error {doc['error'].get('code')}/{doc['error'].get('reason')}"
            elif "result" in doc:
                shown = f"{doc['result']}/{doc['reason']}"
            elif "commit" in doc:
                shown = f"clean pass at {str(doc['commit'])[:10]}"
        print(
            f"[{label}] verifyctl {' '.join(args)} -> exit {code} {shown} "
            f"=> {verdict(code, args[0])}"
        )
        return doc

    def run(
        self,
        label: str,
        args: list[str],
        cwd: Path,
        *,
        expect: int,
        reason: str | None = None,
        env: dict[str, str] | None = None,
        output: bool = True,
        timeout: float = 120,
    ) -> dict[str, Any] | None:
        proc, out = self.start(args, cwd, label, env, output=output)
        return self.finish(label, args, proc, out, expect=expect, reason=reason, timeout=timeout)

    def start(
        self,
        args: list[str],
        cwd: Path,
        label: str,
        env: dict[str, str] | None = None,
        *,
        output: bool = True,
    ) -> tuple[subprocess.Popen[str], Path | None]:
        out = self.out_dir / f"{label.replace(' ', '_')}.json" if output else None
        proc = subprocess.Popen(
            self.argv(args, out),
            cwd=cwd,
            env=self.env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.started.append(proc)
        return proc, out

    def stop_started(self) -> None:
        """SIGTERM every verifyctl this caller started that still runs (only those pids)."""
        for proc in self.started:
            if proc.poll() is None:
                self.discrepancy(f"verifyctl pid {proc.pid} was still running: sending SIGTERM")
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    self.discrepancy(f"verifyctl pid {proc.pid} did not stop after SIGTERM")

    def finish(
        self,
        label: str,
        args: list[str],
        proc: subprocess.Popen[str],
        out: Path | None,
        *,
        expect: int,
        reason: str | None = None,
        timeout: float = 120,
    ) -> dict[str, Any] | None:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.discrepancy(f"{label}: no end after {timeout} s: sending SIGTERM")
            proc.send_signal(signal.SIGTERM)
            try:
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                self.discrepancy(f"{label}: still running 30 s after SIGTERM (pid {proc.pid})")
            return None
        doc = self.read_result(label, args, proc.returncode, stdout, out)
        self.check(label, proc.returncode, doc, expect, reason)
        return doc

    def check(
        self, label: str, code: int, doc: dict[str, Any] | None, expect: int, reason: str | None
    ) -> None:
        if code != expect:
            self.discrepancy(f"{label}: expected exit {expect}, got {code}")
        if reason is not None and isinstance(doc, dict):
            got = doc.get("reason") or doc.get("error", {}).get("reason")
            if got != reason:
                self.discrepancy(f"{label}: expected reason {reason}, got {got}")
        # The caller's reading of the table: only 0 is a pass.
        if isinstance(doc, dict) and "result" in doc:
            if (code == 0) != (doc["result"] == "pass") and doc.get("dry_run") is not True:
                self.discrepancy(f"{label}: exit {code} does not agree with result {doc['result']}")
            if expect == 0 and doc.get("reason") is not None:
                self.discrepancy(f"{label}: a pass has reason {doc['reason']}, expected null")


def is_error_envelope(doc: Any) -> bool:
    """The one test for "this document is the error envelope, not a command result"."""
    return isinstance(doc, dict) and set(doc) == {"schema_version", "error"}


def verdict(code: int, command: str) -> str:
    """An informational reading of an exit code, as in the README table. Only 0 is a pass.

    The assertions of the scenarios do not use this text.
    """
    if command == "last" and code == 10:
        return "no clean pass found: run the tier"
    if command in ("validate", "show-declaration", "prune") and code == 10:
        return "nothing declared: fall back to own instructions"
    table = {
        0: "pass" if command == "run" else "ok",
        12: "fail or interrupted: fix and run again",
        10: "verified nothing: fall back to own instructions",
        22: "verified nothing: fix --base or use --scope all",
        23: "verified nothing for the packages in `missing`: report them",
        20: "refused (read error.reason or reason): try again later or stop",
        2: "usage error: fix the call",
        1: "internal error: report it",
    }
    return table.get(code, "unknown exit code: treat as failure")


def time_bound(c: Caller, args: list[str], cwd: Path, label: str) -> float:
    """What a caller does to size its own timeout: ask a dry run of the same call for
    `time_bound`, read `total_s`, add its own margin for the git calls it leaves out."""
    dry = c.run(label, [*args, "--dry-run"], cwd, expect=0, output=False)
    bound = dry.get("time_bound") if dry else None
    if not isinstance(bound, dict):
        c.discrepancy(f"{label}: the dry run has no time_bound")
        return 120.0
    total = bound["total_s"]
    if abs(total - (bound["steps_s"] + bound["stop_s"] + bound["lock_wait_s"])) > 1e-6:
        c.discrepancy(f"{label}: time_bound total_s is not the sum of its parts: {bound}")
    return float(total) + 60.0  # the margin: git calls are limited to 60 s or 300 s each


# git ------------------------------------------------------------------------------------------


def git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Caller",
        "GIT_AUTHOR_EMAIL": "caller@example.com",
        "GIT_COMMITTER_NAME": "Caller",
        "GIT_COMMITTER_EMAIL": "caller@example.com",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True, timeout=60
    )
    return done.stdout.strip()


def commit_file(tree: Path, rel: str, text: str, message: str) -> str:
    path = tree / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", message)
    return git(tree, "rev-parse", "HEAD")


def new_repo(root: Path, name: str, origin: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", origin)
    return repo


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def wait_for_file(path: Path, seconds: float = 10.0) -> bool:
    """Poll, bounded, until `path` exists and is not empty."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(0.05)
    return False


# scenarios ------------------------------------------------------------------------------------


def make_single(c: Caller) -> Path:
    repo = new_repo(c.work / "repos", "single", "https://github.com/example/single.git")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "check.sh").write_text(CHECK_SH)
    (repo / ".verifyctl.yaml").write_text(SINGLE_DECLARATION)
    (repo / "app.txt").write_text("v1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


def make_monorepo(c: Caller, source: Path) -> Path:
    repo = c.work / "repos" / "monorepo"
    shutil.copytree(source, repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", "https://github.com/example/monorepo.git")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    return repo


def scenario_single(c: Caller, repo: Path) -> None:
    print("\n== (a) single package: opt-in, base, scope")
    c.config_file.parent.mkdir(parents=True, exist_ok=True)
    c.config_file.write_text(UNENABLED)
    c.run("single not enabled", ["run", "--tier", "lite"], repo, expect=10, reason="not_enabled")
    c.config_file.write_text(CONFIG)
    c.run("single validate", ["validate"], repo, expect=0, output=False)
    c.run("single show-declaration", ["show-declaration"], repo, expect=0, output=False)
    c.run("single dry run", ["run", "--tier", "lite", "--dry-run"], repo, expect=22, output=False)
    c.run(
        "single clean default base", ["run", "--tier", "lite"], repo, expect=22, reason="no_changes"
    )
    args = ["run", "--tier", "lite", "--scope", "all"]
    limit = time_bound(c, args, repo, "single time bound")  # G8: the caller's own timeout
    doc = c.run("single clean scope all", args, repo, expect=0, timeout=limit)
    if doc and doc["scope"]["coverage"] != "all":
        c.discrepancy(f"single clean scope all: coverage {doc['scope']['coverage']}, not all")
    c.run("single bad base", ["run", "--tier", "lite", "--base", "nope"], repo, expect=2)
    c.run("single last lite", ["last", "--tier", "lite"], repo, expect=0, output=False)
    c.run("single last full none", ["last", "--tier", "full"], repo, expect=10, output=False)


def scenario_workers(c: Caller, repo: Path) -> dict[str, Path]:
    print("\n== (b) several workers in linked worktrees, concurrent runs")
    base = git(repo, "rev-parse", "main")
    workers: dict[str, Path] = {}
    for name in ("w1", "w2", "w3"):
        tree = c.work / "worktrees" / name
        git(repo, "worktree", "add", "-q", "-b", f"work/{name}", str(tree), "main")
        commit_file(tree, f"{name}.txt", f"{name}\n", f"{name}: change")
        workers[name] = tree
    # A committed worker that forgets --base verified nothing.
    c.run("w1 no base", ["run", "--tier", "lite"], workers["w1"], expect=22, reason="no_changes")
    # Three trees at once, each with a 2 s check: different trees do not block each other.
    procs: dict[str, tuple[subprocess.Popen[str], Path | None]] = {}
    t0 = time.monotonic()
    for name, tree in workers.items():
        args = ["run", "--tier", "lite", "--base", base, "--wait", "0"]
        procs[name] = c.start(args, tree, f"{name} concurrent", {"CALLER_SLEEP": "2"})
    docs = []
    for name in workers:
        args = ["run", "--tier", "lite", "--base", base, "--wait", "0"]
        proc, out = procs[name]
        docs.append(c.finish(f"{name} concurrent", args, proc, out, expect=0))
    elapsed = time.monotonic() - t0
    print(f"  three 2 s runs finished together in {elapsed:.1f} s wall time")
    # The recorded times (whole seconds) say whether the runs overlapped: none was held up.
    spans = [(d["started"], d["finished"]) for d in docs if d]
    if len(spans) == 3 and max(s for s, _ in spans) > min(f for _, f in spans):
        c.discrepancy(f"runs in different trees did not overlap: {spans}")
    # The same tree twice: the second is busy with --wait 0, and waits with --wait.
    tree = workers["w1"]
    args = ["run", "--tier", "lite", "--base", base, "--wait", "0"]
    holder_pid = c.work / "holder.pid"
    first, first_out = c.start(
        args, tree, "w1 holder", {"CALLER_SLEEP": "3", "CALLER_PIDFILE": str(holder_pid)}
    )
    if not wait_for_file(holder_pid):  # the holder's step has started: the lock is held
        c.discrepancy("w1 holder: its step did not start within 10 s")
    busy = c.run("w1 busy", args, tree, expect=20, reason="busy", env={"CALLER_SLEEP": "0"})
    wait_args = ["run", "--tier", "lite", "--base", base, "--wait", "30s"]
    t1 = time.monotonic()
    c.run("w1 waits", wait_args, tree, expect=0, env={"CALLER_SLEEP": "0"})
    print(f"  the waiting run was held for {time.monotonic() - t1:.1f} s")
    held = c.finish("w1 holder", args, first, first_out, expect=0)
    # G2: the refusal names the run that holds the tree, without parsing the message.
    holder = busy["error"].get("details", {}).get("holder") if busy else None
    if holder is None or not held:
        c.discrepancy("w1 busy: no error.details.holder")
    elif holder["run_id"] != held["run_id"] or holder["alive"] is not True:
        c.discrepancy(f"w1 busy: holder {holder} is not the holding run {held['run_id']}")
    return workers


def scenario_break_and_fix(c: Caller, workers: dict[str, Path], base: str) -> None:
    print("\n== (c) a worker breaks a check (12), reads the log, fixes it")
    tree = workers["w2"]
    args = ["run", "--tier", "lite", "--base", base]
    commit_file(tree, "BROKEN", "x\n", "w2: break")
    doc = c.run("w2 broken", args, tree, expect=12, reason="step_failed")
    if doc:
        step = doc["steps"][0]
        log = Path(step["log"]).read_text()
        print(f"  failing step {step['name']} status={step['status']} log: {log.strip()!r}")
        if "check failed" not in log:
            c.discrepancy("w2 broken: the step log does not hold the check's output")
    doc = c.run("w2 last after fail", ["last", "--tier", "lite"], tree, expect=0, output=False)
    head = git(tree, "rev-parse", "HEAD")
    if doc:
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", doc["commit"], head],
            cwd=tree,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": "/dev/null"},
            timeout=30,
        ).returncode
        if doc["commit"] == head or ancestor != 0:
            c.discrepancy("w2 last after fail: expected an earlier clean pass, an ancestor of HEAD")
    git(tree, "rm", "-q", "BROKEN")
    git(tree, "commit", "-q", "-m", "w2: fix")
    c.run("w2 fixed", args, tree, expect=0)


def scenario_lead(c: Caller, repo: Path, base: str) -> None:
    print("\n== (d) the lead merges the workers and decides whether a full run is needed")
    git(repo, "checkout", "-q", "-b", "lead", "main")
    for name in ("w1", "w2", "w3"):
        git(repo, "merge", "-q", "--no-edit", f"work/{name}")
    head = git(repo, "rev-parse", "HEAD")
    c.run("lead last before", ["last", "--tier", "full"], repo, expect=10, output=False)
    c.run("lead full", ["run", "--tier", "full", "--scope", "all", "--base", base], repo, expect=0)
    doc = c.run("lead last after", ["last", "--tier", "full"], repo, expect=0, output=False)
    clean = git(repo, "status", "--porcelain") == ""
    if doc and doc["commit"] == head and clean:
        print("  last.commit == HEAD and the tree is clean: the lead skips the full run")
    else:
        c.discrepancy("lead last after: the pass just recorded is not found at HEAD")
    commit_file(repo, "later.txt", "later\n", "lead: later change")
    doc = c.run("lead last stale", ["last", "--tier", "full"], repo, expect=0, output=False)
    if doc and doc["commit"] != git(repo, "rev-parse", "HEAD"):
        print("  last.commit != HEAD: the lead runs full again")
    else:
        c.discrepancy("lead last stale: last claims a pass at a commit it did not run")
    c.run(
        "lead full again",
        ["run", "--tier", "full", "--scope", "all", "--base", base],
        repo,
        expect=0,
    )


def scenario_declaration(c: Caller, repo: Path) -> None:
    print("\n== (d2) the declaration changes after a pass")
    declaration = repo / ".verifyctl.yaml"
    original = declaration.read_text()
    here = git(repo, "rev-parse", "HEAD")
    doc = c.run("decl last before", ["last", "--tier", "full"], repo, expect=0, output=False)
    if not doc or doc["declaration_checked"] is not True or not doc["declaration"]["digest"]:
        c.discrepancy("decl last before: expected a compared pass with a digest")
    digest = doc and doc["declaration"]["digest"]
    # A comment changes no meaning: the pass still stands (HEAD moved, so last.commit != HEAD).
    commit_file(repo, ".verifyctl.yaml", "# a note\n" + original, "declaration: comment")
    doc = c.run("decl last comment", ["last", "--tier", "full"], repo, expect=0, output=False)
    if doc and doc["declaration"]["digest"] != digest:
        c.discrepancy("decl last comment: a comment changed the digest")
    # A changed check: the old pass is not a pass of this declaration. Exit 10: run full.
    changed = original.replace("full-check", "full-check-2")
    commit_file(repo, ".verifyctl.yaml", changed, "declaration: rename the full step")
    c.run("decl last changed", ["last", "--tier", "full"], repo, expect=10, output=False)
    # With --repo there is no tree to compare: the pass is reported, and says it was not compared.
    doc = c.run(
        "decl last repo",
        ["last", "--tier", "full", "--repo", "github.com/example/single"],
        repo,
        expect=0,
        output=False,
    )
    if doc and doc["declaration_checked"] is not False:
        c.discrepancy("decl last repo: the comparison was claimed without a tree")
    # Back to the declaration that was verified: its pass counts again.
    commit_file(repo, ".verifyctl.yaml", original, "declaration: restore")
    doc = c.run("decl last restored", ["last", "--tier", "full"], repo, expect=0, output=False)
    if doc and (doc["declaration"]["digest"] != digest or doc["commit"] != here):
        c.discrepancy("decl last restored: not the pass recorded under this declaration")


def scenario_hang(c: Caller, repo: Path) -> None:
    print("\n== (e) a hung step, the caller's own timeout, SIGTERM")
    pidfile = c.work / "hang.pid"
    childfile = c.work / "hang.child"
    args = ["run", "--tier", "lite", "--scope", "all", "--wait", "0"]
    hang_env = {
        "CALLER_SLEEP": "120",
        "CALLER_PIDFILE": str(pidfile),
        "CALLER_CHILDFILE": str(childfile),
    }
    bound_args = ["run", "--tier", "lite", "--scope", "all", "--wait", "0"]
    bound = time_bound(c, bound_args, repo, "hang time bound") - 60.0
    if bound <= 3:  # the caller timeout below must be lower than what the run may take
        c.discrepancy(f"hang: time_bound {bound} s is not above the caller timeout of 3 s")
    proc, out = c.start(args, repo, "hang", hang_env)
    try:
        proc.wait(timeout=3)  # the caller's timeout, far below the step timeout of 5 m
        c.discrepancy("hang: the run ended by itself")
    except subprocess.TimeoutExpired:
        print("  caller timeout (3 s) reached: sending SIGTERM to the verifyctl it started")
        proc.send_signal(signal.SIGTERM)
    doc = c.finish("hang", args, proc, out, expect=12, reason="interrupted", timeout=60)
    if doc:
        step = doc["steps"][0]
        print(f"  step status: {step['status']}, signal {step['signal']}")
        if step["status"] != "interrupted" or step["signal"] != 15:
            c.discrepancy(f"hang: expected step interrupted by signal 15, got {step}")
    time.sleep(0.5)
    for what, path in (("the step's sh", pidfile), ("its sleep child", childfile)):
        pid = read_pid(path)
        if pid is None:
            c.discrepancy(f"hang: no pid of {what} was written to {path.name}")
        elif alive(pid):
            c.discrepancy(f"hang: {what} (pid {pid}) is still alive after the run ended")
        else:
            print(f"  {what} (pid {pid}) is gone")
    c.run("after hang", args, repo, expect=0, env={"CALLER_SLEEP": "0"})


def scenario_cause(c: Caller) -> None:
    print("\n== (h) a step that cannot start: status and cause")
    repo = new_repo(c.work / "repos", "broken", "https://github.com/example/broken.git")
    commit_file(repo, ".verifyctl.yaml", BROKEN_DECLARATION, "declare a missing tool")
    doc = c.run(
        "broken", ["run", "--tier", "lite", "--scope", "all"], repo, expect=12, reason="step_failed"
    )
    # G5: nothing ran (not_started), as against a check that failed (fail) or could not be stopped.
    if doc and [(s["status"], s["cause"]) for s in doc["steps"]] != [("error", "not_started")]:
        c.discrepancy(f"broken: expected one error step with cause not_started: {doc['steps']}")


def scenario_monorepo(c: Caller, mono: Path) -> None:
    print("\n== (a) multi-package repository")
    base = git(mono, "rev-parse", "main")
    c.run("mono clean", ["run", "--tier", "lite"], mono, expect=22, reason="no_changes")
    git(mono, "checkout", "-q", "-b", "feature")
    commit_file(mono, "libs/core/core.sh", "echo core v2\n", "core change")
    doc = c.run("mono core change", ["run", "--tier", "lite", "--base", base], mono, expect=0)
    if doc and sorted(doc["packages"]) != ["api", "core", "web"]:
        c.discrepancy(f"mono core change: packages {doc['packages']}")
    if doc and doc["scope"]["coverage"] != "partial":
        c.discrepancy("mono core change: coverage should be partial")
    c.run("mono last partial", ["last", "--tier", "lite"], mono, expect=10, output=False)
    c.run("mono scope all", ["run", "--tier", "lite", "--scope", "all"], mono, expect=0)
    c.run("mono last all", ["last", "--tier", "lite"], mono, expect=0, output=False)
    c.run(
        "mono full",
        ["run", "--tier", "full", "--scope", "all", "--base", base],
        mono,
        expect=23,
        reason="tier_missing",
    )
    doc = c.run(
        "mono fail",
        ["run", "--tier", "lite", "--scope", "all"],
        mono,
        expect=12,
        reason="step_failed",
        env={"FIXTURE_FAIL": "api"},
    )
    if doc and not any(s["package"] == "api" and s["status"] == "fail" for s in doc["steps"]):
        c.discrepancy("mono fail: no step of api with status fail")
    if doc and any(s["cause"] is not None for s in doc["steps"]):
        c.discrepancy("mono fail: a plain failure has no cause")
    doc = c.run(
        "mono timeout",
        ["run", "--tier", "lite", "--scope", "web"],
        mono,
        expect=12,
        reason="step_failed",
        env={"FIXTURE_SLEEP": "5"},
    )
    if doc and not any(s["status"] == "timeout" for s in doc["steps"]):
        c.discrepancy("mono timeout: no step with status timeout")
    c.run("mono unknown package", ["run", "--tier", "lite", "--scope", "nope"], mono, expect=2)


def scenario_prune(c: Caller, repo: Path) -> None:
    print("\n== (g) prune after many runs")
    for i in range(8):
        c.run(
            f"many {i}", ["run", "--tier", "lite", "--scope", "all"], repo, expect=0, output=False
        )
    time.sleep(1.2)
    dry = c.run(
        "prune dry", ["prune", "--older-than", "1s", "--dry-run"], repo, expect=0, output=False
    )
    real = c.run("prune", ["prune", "--older-than", "1s"], repo, expect=0, output=False)
    if dry and real:
        print(
            f"  dry run would remove {len(dry['removed'])} and keep {dry['kept']}; "
            f"real removed {len(real['removed'])} and kept {real['kept']}"
        )
        if len(dry["removed"]) != len(real["removed"]):
            c.discrepancy("prune: the dry run and the real prune disagree")
        if len(real["removed"]) < 1 or real["kept"] != 3:
            c.discrepancy(
                f"prune: expected some removed and 3 kept (the newest clean pass of each of the "
                f"three repo and tier pairs), got {len(real['removed'])} removed, "
                f"{real['kept']} kept"
            )
    c.run("last after prune", ["last", "--tier", "lite"], repo, expect=0, output=False)
    c.run("last full after prune", ["last", "--tier", "full"], repo, expect=0, output=False)


def run_all(c: Caller, monorepo: Path) -> None:
    single = make_single(c)
    base = git(single, "rev-parse", "main")
    scenario_single(c, single)
    workers = scenario_workers(c, single)
    scenario_break_and_fix(c, workers, base)
    scenario_lead(c, single, base)
    scenario_declaration(c, single)
    scenario_hang(c, single)
    scenario_cause(c)
    scenario_monorepo(c, make_monorepo(c, monorepo))
    scenario_prune(c, single)


def _raise_interrupt(signum: int, _frame: Any) -> None:
    raise KeyboardInterrupt(f"signal {signum}")


class SchemasUnreadable(Exception):
    """``verifyctl schema`` failed or printed something that is not JSON."""


def schemas_of_installed(verifyctl: str) -> dict[str, Any]:
    """The schemas of the version under test, read through its own ``schema`` command."""

    def ask(*args: str) -> Any:
        done = subprocess.run(
            [verifyctl, "--json", "schema", *args], capture_output=True, text=True, check=True
        )
        return json.loads(done.stdout)

    try:
        return {name: ask(name) for name in ask("--list")["schemas"]}
    except (subprocess.CalledProcessError, OSError, json.JSONDecodeError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        raise SchemasUnreadable(f"cannot read the schemas of {verifyctl}: {detail}") from exc


def schemas_of_directory(directory: Path) -> dict[str, Any]:
    return {
        p.relative_to(directory).with_suffix("").as_posix(): json.loads(p.read_text())
        for p in directory.rglob("*.json")
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--work", type=Path, required=True, help="an empty or missing scratch dir")
    parser.add_argument("--verifyctl", default="verifyctl", help="the verifyctl executable")
    parser.add_argument(
        "--schemas",
        type=Path,
        help="a schemas/ directory to validate with, instead of `verifyctl schema`",
    )
    parser.add_argument(
        "--no-schema-check",
        action="store_true",
        help="run without validating documents against the schemas",
    )
    parser.add_argument("--monorepo", type=Path, default=HERE.parent / "monorepo")
    ns = parser.parse_args()
    schemas: dict[str, Any] | None = None
    if not ns.no_schema_check:
        try:
            import jsonschema  # noqa: F401
            import referencing  # noqa: F401
        except ImportError:
            print(
                "the jsonschema package is required to validate documents "
                "(or pass --no-schema-check)",
                file=sys.stderr,
            )
            return 2
        try:
            schemas = (
                schemas_of_directory(ns.schemas.resolve())
                if ns.schemas
                else schemas_of_installed(ns.verifyctl)
            )
        except SchemasUnreadable as exc:
            print(exc, file=sys.stderr)
            return 2
    work: Path = ns.work.resolve()
    if work.exists() and any(work.iterdir()):
        print(f"{work} is not empty", file=sys.stderr)
        return 2
    work.mkdir(parents=True, exist_ok=True)
    c = Caller(work, ns.verifyctl, schemas)
    c.out_dir.mkdir()
    c.home.mkdir()
    signal.signal(signal.SIGTERM, _raise_interrupt)  # stop what was started, then report
    signal.signal(signal.SIGHUP, _raise_interrupt)
    try:
        version = subprocess.run(
            [ns.verifyctl, "--version"], capture_output=True, text=True, timeout=30, env=c.env()
        )
        print(version.stdout.strip(), "| git", git(work, "--version").replace("git version ", ""))
        run_all(c, ns.monorepo)
    except BaseException as exc:  # noqa: BLE001 - report, stop what was started, do not traceback
        c.discrepancy(f"the script stopped early: {type(exc).__name__}: {exc}")
    finally:
        c.stop_started()

    note = "; schema validation was SKIPPED" if ns.no_schema_check else ""
    print(f"\n{c.calls} verifyctl calls; {len(c.discrepancies)} discrepancies{note}")
    for d in c.discrepancies:
        print(f"  - {d}")
    print(f"scratch directory left in place: {work}")
    return 1 if c.discrepancies else 0


if __name__ == "__main__":
    sys.exit(main())
