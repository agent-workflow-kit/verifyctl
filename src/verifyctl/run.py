"""``run``: execute a tier (interface.md, run, Outcomes, Records and logs).

This composes the other modules and holds no rule of its own about selection, steps, logs or
records. What it decides is the order of things and what each way out reports. The rule that
guards against a false pass: ``pass`` is only ever produced by ``_finish``, from a run in which at
least one step ran, every step is ``pass``, nothing was interrupted and nothing selected lacks
the tier.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import os
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast

from verifyctl import changes, declaration, labels, lock, records, select, summary, tree
from verifyctl.config import Config, load_config
from verifyctl.declaration import NotDeclared, Source
from verifyctl.declschema import Step as DeclaredStep
from verifyctl.errors import DeadlineExpired, ErrorCode, ExitCode, VerifyctlError
from verifyctl.gateway import SubprocessGateway, SystemClock
from verifyctl.hardgit import HardGit, RepoGit
from verifyctl.logs import StepLog, log_name, secret_values
from verifyctl.output import SCHEMA_VERSION, well_formed
from verifyctl.runner import (
    DRAIN_S,
    KILL_WAIT,
    HookRun,
    Interrupts,
    Loop,
    Step,
    StepCause,
    StepContext,
    StepResult,
    StepRunner,
    StepStatus,
    Wait,
)
from verifyctl.select import PlannedStep, Selection, Unverified
from verifyctl.statedir import state_root

type Tier = Literal["lite", "full"]

_UNVERIFIED_EXIT = {
    Unverified.NO_CHANGES: ExitCode.NO_CHANGES,
    Unverified.TIER_MISSING: ExitCode.TIER_MISSING,
    Unverified.NO_STEPS: ExitCode.NOT_FOUND,
}
UNDECLARED_REASON = {
    NotDeclared.NO_DECLARATION: "no_declaration",
    NotDeclared.NOT_ENABLED: "not_enabled",
}


@dataclass(frozen=True)
class PostRun:
    """What ``Outcome.post`` found: the ``hooks`` object of the result, with ``post_run``, and the
    warnings of the hook."""

    hooks: dict[str, Any]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class Outcome:
    payload: dict[str, Any]
    human: str
    exit_code: ExitCode
    warnings: tuple[str, ...] = ()
    # The ``post_run`` hook, called once by the caller after everything that persists is done
    # (``--output``, ``decide``'s counter); it never changes the result, reason or exit code.
    post: Callable[[], PostRun] | None = None
    # Ends the run's signal handling. The caller calls it once the result has been delivered, so
    # that a signal between the record and the output cannot make the exit code disagree with it.
    release: Callable[[], None] = lambda: None


class _Interrupts(Interrupts):
    """Counts signals. Until the first step is about to start, a second one aborts at once
    (as ``KeyboardInterrupt``), so that a slow git command cannot hold up a caller that insists."""

    def __init__(self, clock: SystemClock | None = None, deadline_at: float | None = None) -> None:
        super().__init__(clock, deadline_at)
        self.abort_on_second = True

    def _note(self, _signum: int) -> None:
        super()._note(_signum)
        if self.abort_on_second and self.count >= 2:
            raise KeyboardInterrupt


def _interrupted(interrupts: Interrupts | None = None) -> VerifyctlError:
    """``interrupted``; naming the deadline when that is what stopped the run."""
    if interrupts is not None and interrupts.deadline_hit:
        return DeadlineExpired()
    return VerifyctlError(ErrorCode.INTERRUPTED, "interrupted")


def deadline_at(args: argparse.Namespace) -> float | None:
    """The deadline on the gateway's monotonic clock: ``--deadline`` from the moment the command
    line was accepted (``cli`` records it), so that the lock wait and everything before ``run``
    count."""
    seconds = getattr(args, "deadline", None)
    if seconds is None:
        return None
    return float(args.accepted_at) + seconds


def _check(interrupts: Interrupts) -> None:
    """Between the phases before the first step: a signal is reported as ``interrupted``."""
    if interrupts.count:
        raise _interrupted(interrupts)


# --- the result document ---


def _base_json(found: changes.Changes) -> dict[str, Any] | None:
    base = found.base
    if base is None:
        return None
    return {"ref": base.ref, "commit": base.commit, "merge_base": base.merge_base}


def _step_json(planned: PlannedStep, result: StepResult | None, log: str | None, cut: bool) -> Any:
    entry: dict[str, Any] = {
        "package": planned.package,
        "name": planned.step.name,
        "argv": list(planned.step.run),
        "status": StepStatus.NOT_RUN.value if result is None else result.status.value,
        "exit_code": None if result is None else result.exit_code,
        "signal": None if result is None else result.signal,
        "duration_s": None if result is None else result.duration_s,
        "log": log,
        "truncated": cut,
        "cause": None if result is None or result.cause is None else result.cause.value,
    }
    return entry


def _timeout(config: Config, repo_id: str | None, tier: Tier, step: DeclaredStep) -> float:
    return config.step_timeout_s(repo_id, tier) if step.timeout_s is None else step.timeout_s


class _Run:
    """The facts a run has gathered; ``document`` puts them in the shape of run.json."""

    def __init__(self, args: argparse.Namespace, config: Config, clock: SystemClock) -> None:
        self.args = args
        self.config = config
        self.tier: Tier = args.tier
        self.clock = clock
        self.started_at: datetime = clock.now()
        self.began = clock.monotonic()
        self.run_id = records.new_run_id(self.started_at)
        self.root = ""
        self.repo_id: str | None = None
        self.commit: str | None = None
        self.source = Source.NONE
        self.differs: bool | None = None
        self.digest: str | None = None
        self.read_from: str | None = None
        self.wrapped = False
        self.found: changes.Changes | None = None
        # The hooks as the result shows them; null when none is configured (interface.md, Hooks).
        self.hooks: dict[str, dict[str, Any] | None] = {"pre_run": None, "post_run": None}
        self.selection: Selection | None = None
        # The limit in force for a run whose declaration set ``parallel_packages`` (interface.md,
        # Parallel packages, #76); None for every other run, which then has no ``concurrency``.
        self.concurrency: int | None = None
        # The stored form: masked with the config's mask_env, like a step's output.
        try:
            self.labels = labels.masked(
                getattr(args, "labels", None) or {}, secret_values(os.environ, config.mask_env)
            )
        except ValueError as error:  # a key that holds a secret; the text repeats nothing
            raise VerifyctlError(ErrorCode.USAGE, str(error)) from None

    def document(
        self,
        result: str,
        reason: str | None,
        steps: list[dict[str, Any]],
        *,
        finished: bool = True,
        changed_during_run: bool = False,
        coverage: str | None = None,
    ) -> dict[str, Any]:
        now = self.clock.now()
        found, selection = self.found, self.selection
        shown = changes.shown_paths(() if found is None else found.paths)
        scope = None
        if selection is not None:
            scope = selection.scope_json()
            if coverage is not None:
                scope["coverage"] = coverage
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "result": result,
            "reason": reason,
            "tier": self.tier,
            "repo": self.repo_id,
            "tree": well_formed(self.root),
            "commit": self.commit,
            "base": None if found is None else _base_json(found),
            "dirty": None if found is None else found.dirty,
            "changed_during_run": changed_during_run,
            "changed_count": None if found is None else len(found.paths),
            "changed_files": None if found is None else shown.files,
            "changed_files_truncated": shown.truncated,
            "changed_files_altered": shown.altered,
            "scope": scope,
            "packages": [] if selection is None else list(selection.packages),
            "missing": [] if selection is None else list(selection.missing),
            "declaration": {
                "source": self.source.value,
                "differs_from_base": self.differs,
                "digest": self.digest,
                "read_from": self.read_from,
                "wrapped": self.wrapped,
            },
            "started": records.timestamp(self.started_at),
            "finished": records.timestamp(now) if finished else None,
            "duration_s": round(self.clock.monotonic() - self.began, 3) if finished else None,
            "steps": steps,
            "labels": dict(self.labels),
            "hooks": dict(self.hooks),
            # Only for a run that opted in, so that every other result is as it always was.
            **({} if self.concurrency is None else {"concurrency": self.concurrency}),
        }


# --- human text ---


def _no_changes_text(base: str) -> str:
    return f"no changed files since {base}; pass --base or --scope all"


def _summary(document: dict[str, Any], base_ref: str) -> list[str]:
    result, reason = document["result"], document["reason"]
    if reason == "no_changes":
        head = _no_changes_text(base_ref)
    else:
        head = result if reason is None else f"{result} ({reason})"
        head = f"{head}: tier {document['tier']}"
    lines = [head]
    for step in document["steps"]:
        where = f" [{step['package']}]" if step["package"] else ""
        detail = step["status"]
        if step["exit_code"] is not None:
            detail += f", exit {step['exit_code']}"
        if step["signal"] is not None:
            detail += f", signal {step['signal']}"
        log = f" log {step['log']}" if step["log"] else ""
        lines.append(f"  {step['name']}{where}: {detail}{log}")
    if document["missing"]:
        lines.append("  packages without this tier: " + ", ".join(document["missing"]))
    scope = document["scope"]
    if scope is not None and (scope["uncovered"] or scope["uncovered_repo_wide"]):
        names = list(scope["uncovered"]) + (["(repo-wide)"] if scope["uncovered_repo_wide"] else [])
        lines.append("  not selected, but changed: " + ", ".join(names))
    if scope is not None and scope["coverage"] == "partial" and reason is None:
        lines.append("  coverage: partial")
    if document["changed_during_run"]:
        lines.append("  the working tree changed during the run")
    return lines


# --- phases ---


def _not_declared(run: _Run, why: str, code: ExitCode, base_ref: str) -> Outcome:
    document = run.document("not_declared", why, [])
    return Outcome(document, "\n".join(_summary(document, base_ref)), code)


def _dry_run(run: _Run, reason: str | None, code: ExitCode, planned: Sequence[Step]) -> Outcome:
    """``reason`` is that of the ``not_declared`` result the real run would give, else ``None``."""
    document = run.document("not_declared", reason, [])
    keep = ("schema_version", "tier", "repo", "tree", "commit", "base", "dirty", "changed_count")
    keep += ("changed_files", "changed_files_truncated", "changed_files_altered")
    keep += ("scope", "packages", "missing", "declaration")
    shown: dict[str, Any] = {key: document[key] for key in keep}
    shown["selection"] = _selection_json(run.selection)
    shown["dry_run"] = True
    shown["result"] = None if reason is None else "not_declared"
    shown["reason"] = reason
    shown["time_bound"] = _time_bound(run, reason, planned)
    shown["steps"] = [
        {
            "package": step.package,
            "name": step.name,
            "argv": list(step.argv),
            "dir": step.dir,
            "timeout_s": step.timeout_s,
        }
        for step in planned
    ]
    if reason == "no_changes":
        text = _no_changes_text(run.args.base)
    elif reason is None:
        text = f"dry run: would run {len(planned)} steps"
    else:
        text = f"dry run: not_declared ({reason})"
    lines = [text]
    lines += [f"  {s.name}" + (f" [{s.package}]" if s.package else "") for s in planned]
    return Outcome(shown, "\n".join(lines), code)


def _selection_json(selection: Selection | None) -> list[dict[str, Any]]:
    """``selection`` of the dry run (interface.md, Run result). The glob strings are repository
    text and are shown as a changed path is."""
    if selection is None:
        return []
    return [
        {
            "package": item.package,
            "selected": item.selected,
            "reason": item.reason,
            "matched_count": item.matched_count,
            **(
                {"globs": [{"glob": changes.shown_text(g), "count": n} for g, n in item.globs]}
                if item.globs
                else {}
            ),
        }
        for item in selection.details
    ]


def _time_bound(run: _Run, reason: str | None, planned: Sequence[Step]) -> dict[str, float]:
    """interface.md, Time bound. Every step is taken to run to its timeout and then to be stopped,
    which is the most one can take: the timeout, ``kill_grace`` for SIGTERM, ``DRAIN_S`` for its
    output to close (the SIGKILL wait of 2 s lies inside that) and ``KILL_WAIT`` once more, for
    releasing a group that cannot be killed. Poll overshoot and the record are not counted."""
    steps = sum(step.timeout_s for step in planned)
    stop = len(planned) * (run.config.kill_grace_for(run.repo_id) + DRAIN_S + KILL_WAIT)
    undeclared = reason in UNDECLARED_REASON.values()  # the real run takes no lock
    wait = 0.0 if undeclared else run.config.lock_wait if run.args.wait is None else run.args.wait
    # Each hook that would run: its timeout, then what stopping it can take (interface.md, Hooks).
    hooks = run.config.hooks_for(run.repo_id)
    count = 0 if undeclared or not planned else sum(1 for h in (hooks.pre_run, hooks.post_run) if h)
    hooks_s = count * (
        run.config.hook_timeout + run.config.kill_grace_for(run.repo_id) + DRAIN_S + KILL_WAIT
    )
    return {
        "steps_s": steps,
        "stop_s": stop,
        "hooks_s": hooks_s,
        "lock_wait_s": wait,
        "total_s": steps + stop + hooks_s + wait,
    }


def _plan(run: _Run, selection: Selection) -> list[Step]:
    return [
        Step(
            name=item.step.name,
            argv=item.step.run,
            timeout_s=_timeout(run.config, run.repo_id, run.tier, item.step),
            dir=item.step.dir,
            package=item.package,
        )
        for item in selection.steps
    ]


def _changed_during_run(repo: RepoGit, start: changes.Changes) -> bool:
    """interface.md, Tree changes during a run. Unknown is reported as changed: a clean pass
    must never rest on a check that could not be made."""
    try:
        if repo.head() != start.head:
            return True
        if start.dirty:
            return False
        state = changes.worktree_state(repo, start.head)
        return bool(state.staged or state.unstaged)
    except VerifyctlError:
        return True


def _hook_json(result: StepResult | None, log: str | None, cut: bool) -> dict[str, Any]:
    """A hook as the record shows it: a step's fields without package, name and argv."""
    return {
        "status": StepStatus.NOT_RUN.value if result is None else result.status.value,
        "exit_code": None if result is None else result.exit_code,
        "signal": None if result is None else result.signal,
        "duration_s": None if result is None else result.duration_s,
        "log": log,
        "truncated": cut,
        "cause": None if result is None or result.cause is None else result.cause.value,
    }


def _run_hook(
    runner: StepRunner,
    run: _Run,
    lease: lock.Lease,
    hook: HookRun,
    argv: Sequence[str],
    context: StepContext,
    run_dir: records.RunDir,
    secrets: tuple[str, ...],
    warnings: list[str],
) -> StepResult:
    """One hook, as a step is run: its own session, the timeout, the stop, the leftover check,
    the lock entry and a cleaned, masked, bounded log (``hook-<name>.log``). The outcome is
    stored in ``run.hooks``; a hook that did not start (a signal came first) leaves it
    ``not_run``."""
    step = Step(
        name=f"hook:{hook.name}", argv=argv, timeout_s=run.config.hook_timeout, package=None
    )
    log = StepLog(run.config.log_max_bytes_for(run.repo_id), secrets)
    result = runner.run(
        step, context, sink=log.write, observer=lock.LeaseObserver(lease, run.run_id), hook=hook
    )
    if result.status is StepStatus.NOT_RUN:
        return result
    saved_path, cut = None, False
    try:
        saved = log.save(run_dir.fd, os.path.abspath(run_dir.path), f"hook-{hook.name}.log")
        saved_path, cut = saved.path, saved.truncated
    except VerifyctlError as error:
        warnings.append(f"hook {hook.name}: {error.message}")
    run.hooks[hook.name] = _hook_json(result, saved_path, cut)
    if result.error:
        warnings.append(f"hook {hook.name}: {result.error}")
    return result


def _execute_steps(
    run: _Run,
    repo: RepoGit,
    interrupts: _Interrupts,
    selection: Selection,
    found: changes.Changes,
    lease: lock.Lease,
    stack: contextlib.ExitStack,
) -> Outcome:
    config, tier = run.config, run.tier
    root_state = state_root()
    plan = _plan(run, selection)
    warnings: list[str] = []
    steps = [_step_json(p, None, None, False) for p in selection.steps]
    hooks = config.hooks_for(run.repo_id)
    for name, argv in (("pre_run", hooks.pre_run), ("post_run", hooks.post_run)):
        if argv:
            run.hooks[name] = _hook_json(None, None, False)

    # The last check before the run exists: after this a record is written, and it must end
    # marked as not passed.
    _check(interrupts)
    run_dir = records.create_run(root_state, cast(str, run.repo_id), run.started_at)
    # Closed with the run's signal handling (``Outcome.release``), after a ``post_run`` that
    # writes into it.
    stack.enter_context(run_dir)
    # From here a second signal must not raise: the record has to end as ``interrupted``.
    interrupts.abort_on_second = False
    run.run_id = run_dir.run_id
    changed_file = os.path.join(os.path.abspath(run_dir.path), "changed-files")
    changes.write_changed_files(changed_file, found.paths)
    run_dir.write(run.document("fail", "incomplete", steps, finished=False))
    # Several steps can run at once: the lock file takes the form that a kill cannot tear
    # (before the first entry, hooks included). A run that does not is as it always was.
    parallel = run.concurrency is not None and run.concurrency > 1
    if parallel:
        lease.several()

    context = StepContext(
        tree=run.root,
        run_id=run_dir.run_id,
        tier=tier,
        base_commit="" if found.base is None else found.base.merge_base,
        changed_files=changed_file,
        packages=selection.packages,
    )
    runner = StepRunner(
        SubprocessGateway(),
        run.clock,
        interrupts,
        env=os.environ,
        kill_grace=config.kill_grace_for(run.repo_id),
        drop_env=config.drop_env_for(run.repo_id),
        wrapper=config.repo(run.repo_id).step_wrapper or (),
    )
    secrets = secret_values(os.environ, config.mask_env)

    # pre_run: after the first record, before the first step. A hook that does not pass means no
    # step runs (``hook_failed``); a signal first is an interruption, not a failed hook.
    hook_failed = left_behind = False
    if hooks.pre_run:
        pre = _run_hook(
            runner,
            run,
            lease,
            HookRun("pre_run", run.repo_id),
            hooks.pre_run,
            context,
            run_dir,
            secrets,
            warnings,
        )
        hook_failed = pre.status not in (StepStatus.PASS, StepStatus.NOT_RUN)
        left_behind = pre.left_behind
        if hook_failed:
            # Like a post_run: the status and the exit code, never log text or the argv.
            # Not for an interruption (its own error) nor a left-behind hook (its warning).
            if pre.status is not StepStatus.INTERRUPTED and not pre.left_behind:
                exit_text = "" if pre.exit_code is None else f" (exit {pre.exit_code})"
                warnings.append(
                    f"hook pre_run did not pass: {pre.status.value}{exit_text}; "
                    f"see show-run {run.run_id} --log hook:pre_run"
                )
            # Nothing is left to stop (a hook left behind keeps its lock entry).
            interrupts.stop_deadline()
        _progress(run_dir, run, steps, warnings)

    results: list[StepResult | None] = [None] * len(plan)
    texts: dict[int, bytes] = {}  # the end of the log of a started failing step
    if parallel:
        if not (interrupts.count or hook_failed):
            scheduler = _Scheduler(
                run, runner, lease, interrupts, plan, selection, context, run_dir, secrets, steps
            )
            scheduler.run()
            results, texts = scheduler.results, scheduler.texts
            left_behind = left_behind or scheduler.left_behind
            warnings.extend(scheduler.warnings())
    else:
        for index, step in enumerate(plan):
            if interrupts.count or hook_failed:
                break  # the rest stay not_run
            result, log_path, cut, text = _run_step(
                runner,
                run,
                lease,
                step,
                context,
                index + 1,
                run_dir,
                secrets,
                warnings,
                last=index + 1 == len(plan),
            )
            if text is not None:
                texts[index] = text
            results[index] = result
            steps[index] = _step_json(selection.steps[index], result, log_path, cut)
            if result.error:
                warnings.append(f"step {step.name}: {result.error}")
            if result.left_behind or index + 1 == len(plan):
                # Nothing is left to stop: a deadline that expires from here on counts for nothing.
                interrupts.stop_deadline()
            if result.left_behind:
                left_behind = True
                break  # its lock entry stays for the next run to find; the rest stay not_run
            # After every step, the last one too: a signal during clean-up leaves the step as it
            # was (it can be ``pass``), and the run still is not.
            if index + 1 < len(plan):
                _progress(run_dir, run, steps, warnings)

    started_any = any(r is not None and r.status is not StepStatus.NOT_RUN for r in results)
    changed = _changed_during_run(repo, found) if started_any else False
    # The result is final once the record is written: signals are read here, as late as
    # possible, and later ones are counted but change nothing.
    interrupted = interrupts.count > 0
    by_deadline = interrupted and interrupts.deadline_hit
    document = _finish(
        run,
        selection,
        steps,
        interrupted=interrupted,
        changed=changed,
        deadline=by_deadline,
        hook_failed=hook_failed,
    )
    run_dir.write(document)
    _after_record(run, root_state, document, warnings, lease)
    if interrupted and not started_any and not by_deadline:
        # interface.md, Errors: interrupted before the first step started. The record is kept,
        # marked as not passed. (A deadline is answered with the record's own result.)
        raise _interrupted()
    base_ref = run.args.base
    payload = document
    if run.args.summary is not None:
        payload = {**document, "summary": _summary_of(document, texts, secrets, run.args.summary)}
    post = None
    if hooks.post_run and not interrupted and not left_behind:
        post = _post_run(
            runner, run, lease, hooks.post_run, context, run_dir, secrets, document, interrupts
        )
    return Outcome(
        payload,
        "\n".join(_summary(document, base_ref)),
        _exit_code(document, selection),
        tuple(warnings),
        post=post,
    )


@dataclass(frozen=True)
class _Work:
    """What the scheduler starts: the steps (by index in the serial order) of the repo-wide list
    or of one unit of packages, and the work that must have ended first."""

    indices: tuple[int, ...]
    after: tuple[int, ...]


def _work(selection: Selection) -> list[_Work]:
    """Repo-wide steps first, as today and serial; every package unit after them and after the
    units of the packages it depends on (interface.md, Parallel packages)."""
    by_package: dict[str | None, list[int]] = {}
    for index, item in enumerate(selection.steps):
        by_package.setdefault(item.package, []).append(index)
    work: list[_Work] = []
    if None in by_package:
        work.append(_Work(tuple(by_package[None]), ()))
    first = tuple(range(len(work)))
    for unit in selection.schedule:
        indices = tuple(i for name in unit.packages for i in by_package.get(name, ()))
        work.append(_Work(indices, (*first, *(len(first) + n for n in unit.after))))
    return work


class _Scheduler:
    """Runs the units of a run that runs packages in parallel (interface.md, Parallel packages):
    at most ``concurrency`` at a time, one thread, every step a task of one ``Loop``. A step that
    fails stops nothing; a signal or the deadline is seen by every running step (each stops its
    own session) and starts no more; a step that could not be stopped starts no more either."""

    def __init__(
        self,
        run: _Run,
        runner: StepRunner,
        lease: lock.Lease,
        interrupts: _Interrupts,
        plan: list[Step],
        selection: Selection,
        context: StepContext,
        run_dir: records.RunDir,
        secrets: tuple[str, ...],
        steps: list[dict[str, Any]],
    ) -> None:
        self.run_state, self.runner, self.lease, self.interrupts = run, runner, lease, interrupts
        self.plan, self.selection, self.context = plan, selection, context
        self.run_dir, self.secrets, self.steps = run_dir, secrets, steps
        assert run.concurrency is not None
        self.limit = run.concurrency
        self.work = _work(selection)
        self.results: list[StepResult | None] = [None] * len(plan)
        self.texts: dict[int, bytes] = {}
        self.left_behind = False
        self._notes: dict[int, list[str]] = {}  # by step: reported in the serial order
        self._progress_notes: list[str] = []
        self._started: set[int] = set()
        self._ended: set[int] = set()
        self._active: set[int] = set()

    def warnings(self) -> list[str]:
        """What the steps had to say, in the serial order of the steps whatever ended first."""
        found = [text for index in sorted(self._notes) for text in self._notes[index]]
        return found + self._progress_notes

    def _stopped(self) -> bool:
        """No step starts from here on."""
        return self.interrupts.count > 0 or self.left_behind

    def _pending(self) -> bool:
        return not self._stopped() and any(
            n not in self._started and w.indices for n, w in enumerate(self.work)
        )

    def _last(self, final: bool) -> bool:
        """Nothing is left to stop once this step ends: it is the only one running, nothing is
        waiting to start and it is the last of its unit (or none will follow)."""
        return (final or self._stopped()) and len(self._active) == 1 and not self._pending()

    def _start(self, loop: Loop) -> None:
        moved = True
        while moved and not self._stopped():
            moved = False
            for number, work in enumerate(self.work):
                if number in self._started or not all(a in self._ended for a in work.after):
                    continue
                if not work.indices:  # a package without steps has ended as it starts
                    self._started.add(number)
                    self._ended.add(number)
                    moved = True
                elif len(self._active) < self.limit:
                    self._started.add(number)
                    self._active.add(number)
                    loop.add(self._unit(number))

    def run(self) -> None:
        loop = Loop(closing=self.runner.closing)
        try:
            while True:
                self._start(loop)
                if not self._active:
                    return
                loop.step()
        finally:
            loop.close()  # on an error: every step still running is killed

    def _unit(self, number: int) -> Generator[Wait, None, None]:
        indices = self.work[number].indices
        try:
            for position, index in enumerate(indices):
                if self._stopped():
                    return  # the rest stay not_run
                yield from self._one(index, position == len(indices) - 1)
        finally:
            self._active.discard(number)
            self._ended.add(number)

    def _one(self, index: int, final: bool) -> Generator[Wait, None, None]:
        run, step, notes = self.run_state, self.plan[index], self._notes.setdefault(index, [])
        result: StepResult
        if declaration.resolve_dir(run.root, step.dir) is None:
            result = StepResult(
                StepStatus.ERROR,
                error="dir is not a directory inside the tree",
                cause=StepCause.NOT_STARTED,
            )
            log_path, cut, text = None, False, None
        else:
            log = StepLog(run.config.log_max_bytes_for(run.repo_id), self.secrets)
            result = yield from self.runner.task(
                step,
                self.context,
                sink=log.write,
                observer=lock.LeaseObserver(self.lease, run.run_id),
                last=lambda: self._last(final),
            )
            result, log_path, cut, text = _keep_log(
                run, log, result, step, index + 1, self.run_dir, self.secrets, notes
            )
        if text is not None:
            self.texts[index] = text
        self.results[index] = result
        self.steps[index] = _step_json(self.selection.steps[index], result, log_path, cut)
        if result.error:
            notes.append(f"step {step.name}: {result.error}")
        if result.left_behind:
            self.left_behind = True  # its lock entry stays for the next run to find
        if self._last(final):
            # Nothing is left to stop: a deadline that expires from here on counts for nothing.
            self.interrupts.stop_deadline()
        else:
            _progress(self.run_dir, run, self.steps, self._progress_notes)


def _post_run(
    runner: StepRunner,
    run: _Run,
    lease: lock.Lease,
    argv: Sequence[str],
    context: StepContext,
    run_dir: records.RunDir,
    secrets: tuple[str, ...],
    document: dict[str, Any],
    interrupts: _Interrupts,
) -> Callable[[], PostRun]:
    """What is left after everything that persists is done (interface.md, Hooks, Order): run the
    hook, then rewrite the record once to add ``hooks.post_run``. Nothing else changes: not the
    result, the reason or the exit code, and a failure only becomes a warning."""

    def post() -> PostRun:
        warnings: list[str] = []
        interrupts.resume_deadline()  # the hook counts against --deadline; the result is final
        hook = HookRun("post_run", run.repo_id, document["result"], document["reason"] or "")
        try:
            result = _run_hook(runner, run, lease, hook, argv, context, run_dir, secrets, warnings)
            if result.status not in (StepStatus.PASS, StepStatus.NOT_RUN):
                warnings.append(f"hook post_run did not pass: {result.status.value}")
            if result.status is not StepStatus.NOT_RUN:
                run_dir.write({**document, "hooks": dict(run.hooks)})
        except VerifyctlError as error:
            warnings.append(f"hook post_run: {error.message}")
        except Exception as error:  # the result is final and is not changed by what follows it
            warnings.append(f"hook post_run: unexpected {type(error).__name__}")
        return PostRun(dict(run.hooks), tuple(warnings))

    return post


def _summary_of(
    document: dict[str, Any], texts: dict[int, bytes], secrets: tuple[str, ...], limit: int
) -> dict[str, Any] | None:
    """The failure summary of a ``fail`` result; ``None`` when no started step failed."""
    if document["result"] != "fail":
        return None
    failed = [
        summary.FailedStep(
            step["package"],
            step["name"],
            step["status"],
            step["cause"],
            step["exit_code"],
            step["signal"],
            texts.get(index, b""),
        )
        for index, step in enumerate(document["steps"])
        if summary.started_failure(step["status"], step["cause"])
    ]
    return summary.build(failed, limit, secrets)


def _progress(
    run_dir: records.RunDir, run: _Run, steps: list[dict[str, Any]], warnings: list[str]
) -> None:
    """The record between steps. Failing to write it says nothing about the checks: every step
    still runs, and only the final write decides."""
    try:
        run_dir.write(run.document("fail", "incomplete", steps, finished=False))
    except VerifyctlError as error:
        warnings.append(f"record could not be updated during the run: {error.message}")


def _run_step(
    runner: StepRunner,
    run: _Run,
    lease: lock.Lease,
    step: Step,
    context: StepContext,
    position: int,
    run_dir: records.RunDir,
    secrets: tuple[str, ...],
    warnings: list[str],
    *,
    last: bool = False,
) -> tuple[StepResult, str | None, bool, bytes | None]:
    # An earlier step can have replaced the directory: it is resolved again when the step starts.
    if declaration.resolve_dir(run.root, step.dir) is None:
        return (
            StepResult(
                StepStatus.ERROR,
                error="dir is not a directory inside the tree",
                cause=StepCause.NOT_STARTED,
            ),
            None,
            False,
            None,
        )
    log = StepLog(run.config.log_max_bytes_for(run.repo_id), secrets)
    result = runner.run(
        step, context, sink=log.write, observer=lock.LeaseObserver(lease, run.run_id), last=last
    )
    return _keep_log(run, log, result, step, position, run_dir, secrets, warnings)


def _keep_log(
    run: _Run,
    log: StepLog,
    result: StepResult,
    step: Step,
    position: int,
    run_dir: records.RunDir,
    secrets: tuple[str, ...],
    warnings: list[str],
) -> tuple[StepResult, str | None, bool, bytes | None]:
    """What follows a step that ran: its log, saved under its position in the serial order."""
    if result.status is StepStatus.NOT_RUN:
        return result, None, False, None
    rendered = log.render()
    try:
        saved = log.save(
            run_dir.fd, os.path.abspath(run_dir.path), log_name(position, step.name), rendered
        )
    except VerifyctlError as error:
        # The step keeps its status: a log that cannot be written says nothing about the check.
        warnings.append(f"step {step.name}: {error.message}")
        return result, None, False, None
    text = None
    if run.args.summary is not None and summary.started_failure(
        result.status.value, None if result.cause is None else result.cause.value
    ):
        text = summary.keep(rendered.body)
    return result, saved.path, saved.truncated, text


def _finish(
    run: _Run,
    selection: Selection,
    steps: list[dict[str, Any]],
    *,
    interrupted: bool,
    changed: bool,
    deadline: bool = False,
    hook_failed: bool = False,
) -> dict[str, Any]:
    """The only place a result is decided after steps ran."""
    statuses = [step["status"] for step in steps]
    reached = "not_run" not in statuses
    coverage = selection.coverage if reached and not interrupted else "partial"
    if interrupted:
        result, reason = "fail", "deadline" if deadline else "interrupted"
    elif hook_failed:  # no step ran, so it cannot meet step_failed
        result, reason = "fail", "hook_failed"
    elif not statuses or any(status != "pass" for status in statuses):
        result, reason = "fail", "step_failed"
    elif selection.unverified is not None:
        result, reason = "not_declared", selection.unverified.value
    else:
        result, reason = "pass", None
    return run.document(result, reason, steps, changed_during_run=changed, coverage=coverage)


def _exit_code(document: dict[str, Any], selection: Selection) -> ExitCode:
    result = document["result"]
    if result == "pass":
        return ExitCode.OK
    if result == "fail":
        return ExitCode.FAIL
    assert selection.unverified is not None
    return _UNVERIFIED_EXIT[selection.unverified]


def _after_record(
    run: _Run,
    root_state: str,
    document: dict[str, Any],
    warnings: list[str],
    lease: lock.Lease,
) -> None:
    """The log line and pruning never change the outcome of the run."""
    now = run.clock.now()
    try:
        records.log_run(root_state, document, now)
    except VerifyctlError as error:
        warnings.append(f"{records.LOG} could not be written: {error.message}")
    records.prune_after_run(root_state, cast(str, run.repo_id), run.config.retention, now, lease)


def _unrecorded(run: _Run, selection: Selection) -> Outcome:
    """A run that starts no step: ``no_changes``, ``no_steps`` or ``tier_missing`` with nothing
    to run. No run directory and no record."""
    assert selection.unverified is not None and not selection.steps
    document = run.document("not_declared", selection.unverified.value, [])
    return Outcome(
        document,
        "\n".join(_summary(document, run.args.base)),
        _UNVERIFIED_EXIT[selection.unverified],
    )


def _git_of(config: Config) -> HardGit:
    return HardGit.find(SubprocessGateway(), os.environ, config.git_bin)


def execute(args: argparse.Namespace) -> Outcome:
    """The ``run`` command. Raises ``VerifyctlError`` for anything that is not a result.

    On success the run's signal handlers stay installed until ``Outcome.release`` is called."""
    config = load_config(args.config)
    clock = SystemClock()
    if getattr(args, "accepted_at", None) is None:
        args.accepted_at = clock.monotonic()
    run = _Run(args, config, clock)
    interrupts = _Interrupts(clock, deadline_at(args))
    with contextlib.ExitStack() as stack:
        stack.enter_context(interrupts)
        outcome = _decide_and_run(args, config, run, interrupts, stack)
        if args.summary is not None and "summary" not in outcome.payload:
            # Asked for and nothing to say (not_declared, no steps): null, not absent.
            outcome = dataclasses.replace(outcome, payload={**outcome.payload, "summary": None})
        # A signal now is counted by the handler that stays: the result is already final.
        outcome = dataclasses.replace(outcome, release=stack.pop_all().close)
    return outcome


def _decide_and_run(
    args: argparse.Namespace,
    config: Config,
    run: _Run,
    interrupts: _Interrupts,
    stack: contextlib.ExitStack,
) -> Outcome:
    git = _git_of(config)
    found_tree = tree.locate(args.tree or ".", git)
    run.root = found_tree.root
    repo = found_tree.git(git)
    identity = tree.identify(found_tree, git, config)
    run.repo_id = identity.repo_id
    notes = () if identity.note is None else (f"no repo id: {identity.note}",)
    _check(interrupts)

    # 2. Is anything declared? Before change detection, the lock and the file are read.
    decision = declaration.decide(run.root, config, run.repo_id)
    if decision.source is Source.NONE:
        assert decision.reason is not None
        run.commit = repo.head()
        why = UNDECLARED_REASON[decision.reason]
        _check(interrupts)
        if args.dry_run:
            outcome = _dry_run(run, why, ExitCode.NOT_FOUND, ())
        else:
            outcome = _not_declared(run, why, ExitCode.NOT_FOUND, args.base)
        return dataclasses.replace(outcome, warnings=notes)
    # Under base_only the base commit decides whether a file is declared (before the lock).
    preloaded: declaration.Loaded | None = None
    pinned_base: str | None = None
    if declaration.needs_base(config, run.repo_id):
        head = repo.head()
        pinned = changes.resolve_base(repo, found_tree, args.base, head)
        # the changed files are measured from this very base commit; HEAD is read after the lock
        pinned_base = None if pinned is None else pinned.commit
        preloaded = declaration.load(
            run.root, config, run.repo_id, repo, None if pinned is None else pinned.commit
        )
        if preloaded.source is Source.NONE:
            assert preloaded.reason is not None
            run.commit = head
            why = UNDECLARED_REASON[preloaded.reason]
            _check(interrupts)
            if args.dry_run:
                return _dry_run(run, why, ExitCode.NOT_FOUND, ())
            return _not_declared(run, why, ExitCode.NOT_FOUND, args.base)
    _check(interrupts)

    # 3. The lock, held until ``Outcome.release``. A dry run takes none and writes nothing.
    lease: lock.Lease | None = None
    if not args.dry_run:
        wait = config.lock_wait if args.wait is None else args.wait
        try:
            lease = stack.enter_context(
                lock.acquire(state_root(), run.root, wait, lambda: interrupts.count > 0)
            )
        except VerifyctlError as error:
            if error.code is ErrorCode.INTERRUPTED:
                raise _interrupted(interrupts) from error
            raise
    loaded = preloaded or declaration.load(run.root, config, run.repo_id)
    assert loaded.declaration is not None
    run.source = loaded.source
    run.read_from = loaded.read_from
    run.wrapped = bool(config.repo(run.repo_id).step_wrapper)
    run.digest = declaration.digest(loaded, config, run.repo_id)  # before any step
    if loaded.declaration.parallel_packages:  # the repository's consent; the user's is the limit
        run.concurrency = config.max_parallel_for(run.repo_id)
    found = changes.detect(repo, found_tree, args.base, pinned_base)
    run.found, run.commit = found, found.head
    # Under base_only the comparison is with the file at the --base commit, not the merge base.
    anchor = None if found.base is None else found.base.merge_base
    if loaded.read_from == "base" and found.base is not None:
        anchor = found.base.commit
    run.differs = declaration.differs_from_base(repo, anchor, loaded, run.root)
    # ``--scope`` is passed as typed; select checks the names.
    selection = select.select(
        loaded.declaration, run.tier, found.paths, args.scope, found.entries, detail=args.dry_run
    )
    run.selection = selection
    _check(interrupts)

    if args.dry_run:
        unverified = selection.unverified
        code = ExitCode.OK if unverified is None else _UNVERIFIED_EXIT[unverified]
        reason = None if unverified is None else unverified.value
        return _dry_run(run, reason, code, _plan(run, selection))
    if not selection.steps:
        return _unrecorded(run, selection)
    assert lease is not None
    return _execute_steps(run, repo, interrupts, selection, found, lease, stack)
