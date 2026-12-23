"""The parts of parallel packages that need no real process: the units of the selection, the
declaration key and the config key, and the step tasks of one ``Loop`` on the fake gateway."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fake_gateway import FakeGateway, FakeResult
from verifyctl import declaration as declaration_module
from verifyctl.config import Config
from verifyctl.declschema import DeclarationError, parse_declaration
from verifyctl.gateway import SystemClock
from verifyctl.runner import Interrupts, Loop, Step, StepContext, StepResult, StepRunner, StepStatus
from verifyctl.select import Unit, select

STEPS = [{"run": ["true"]}]


def declared(packages: dict[str, list[str]], **extra: Any) -> Any:
    return parse_declaration(
        {
            "version": 1,
            "packages": {
                name: {"paths": [name], "depends_on": needs, "lite": STEPS}
                for name, needs in packages.items()
            },
            **extra,
        }
    )


def plan(packages: dict[str, list[str]], chosen: tuple[str, ...]) -> tuple[Unit, ...]:
    found = select(declared(packages), "lite", [], list(chosen), set())
    return found.schedule


# --- the units ---


def test_independent_packages_are_units_without_a_wait() -> None:
    assert plan({"b": [], "a": [], "c": []}, ("a", "b", "c")) == (
        Unit(("a",), ()),
        Unit(("b",), ()),
        Unit(("c",), ()),
    )


def test_a_unit_waits_for_everything_it_depends_on_directly_or_not() -> None:
    found = plan({"a": [], "b": ["a"], "c": ["b"], "d": []}, ("a", "b", "c", "d"))
    by_first = {u.packages[0]: u for u in found}
    index = {u.packages[0]: n for n, u in enumerate(found)}
    assert by_first["a"].after == () and by_first["d"].after == ()
    assert by_first["b"].after == (index["a"],)
    assert by_first["c"].after == tuple(sorted((index["a"], index["b"])))
    assert all(max(u.after, default=-1) < n for n, u in enumerate(found))  # waits for earlier


def test_a_dependency_through_an_unselected_package_is_kept_and_an_unselected_one_is_none() -> None:
    packages = {"a": [], "mid": ["a"], "c": ["mid"], "x": ["mid"]}
    found = plan(packages, ("a", "c"))  # mid is not selected: c still comes after a
    index = {u.packages[0]: n for n, u in enumerate(found)}
    assert found[index["c"]].after == (index["a"],)
    lone = plan(packages, ("c",))  # a is not selected: no constraint
    assert lone == (Unit(("c",), ()),)


def test_a_cycle_is_one_unit_in_its_serial_order_and_others_wait_for_it() -> None:
    packages = {"b": ["a"], "a": ["b"], "c": ["a"], "d": []}
    found = plan(packages, ("a", "b", "c", "d"))
    cycle = next(u for u in found if "a" in u.packages)
    assert cycle.packages == ("a", "b")
    after_c = next(u for u in found if u.packages == ("c",))
    assert found.index(cycle) in after_c.after


def test_the_units_cover_the_selection_in_the_serial_order() -> None:
    packages = {"w": ["z"], "z": [], "y": ["w"], "x": []}
    found = select(declared(packages), "lite", [], ["w", "x", "y", "z"], set())
    flat = [name for unit in found.schedule for name in unit.packages]
    assert flat == list(found.packages)


# --- the keys ---


def test_parallel_packages_must_be_a_boolean() -> None:
    assert parse_declaration({"version": 1, "lite": STEPS}).parallel_packages is False
    assert parse_declaration(
        {"version": 1, "lite": STEPS, "parallel_packages": True}
    ).parallel_packages
    for bad in (1, "true", None, [], {}):
        with pytest.raises(DeclarationError):
            parse_declaration({"version": 1, "lite": STEPS, "parallel_packages": bad})


def test_max_parallel_has_the_range_default_and_per_repo_override() -> None:
    assert Config().max_parallel == 1 and Config().max_parallel_for("x") == 1
    config = Config.model_validate(
        {
            "max_parallel": 4,
            "repos": {"github.com/example/shop": {"enabled": True, "max_parallel": 2}},
        }
    )
    assert config.max_parallel_for("github.com/example/shop") == 2
    assert config.max_parallel_for("github.com/example/other") == 4
    assert config.max_parallel_for(None) == 4
    for bad in (0, 17, True, "3", 2.5):
        with pytest.raises(ValueError):
            Config.model_validate({"max_parallel": bad})
        with pytest.raises(ValueError):
            Config.model_validate({"repos": {"github.com/a/b": {"max_parallel": bad}}})


def test_only_a_declaration_that_sets_the_key_changes_its_digest() -> None:
    config = Config()

    def digest(extra: dict[str, Any]) -> str | None:
        loaded = declaration_module.Loaded(
            declaration_module.Source.COMMITTED,
            declaration=parse_declaration({"version": 1, "lite": STEPS, **extra}),
            read_from="working_tree",
        )
        return declaration_module.digest(loaded, config, None)

    assert digest({}) == digest({"parallel_packages": False})
    assert digest({}) != digest({"parallel_packages": True})


# --- step tasks in one Loop ---


def context(tree: Path) -> StepContext:
    return StepContext(str(tree), "20261221T140000Z-abcdef", "lite", "", "", ())


def make_runner(gateway: FakeGateway, interrupts: Interrupts) -> StepRunner:
    return StepRunner(gateway, SystemClock(), interrupts, env=dict(os.environ), kill_grace=0.05)


def finish(loop: Loop, count: int) -> dict[int, Any]:
    done: dict[int, Any] = {}
    while len(done) < count:
        done.update(loop.step())
    return done


def py_step(name: str, timeout: float = 5.0) -> Step:
    return Step(name, (sys.executable, "-c", "pass"), timeout)


def test_steps_in_one_loop_end_in_any_order_and_each_has_its_own_result(tmp_path: Path) -> None:
    results = {"slow": FakeResult(running=True), "quick": FakeResult(returncode=3)}
    gateway = FakeGateway(lambda spec: results["slow" if "slow" in spec.argv[-1] else "quick"])
    interrupts = Interrupts()
    runner = make_runner(gateway, interrupts)
    loop = Loop()
    slow = loop.add(
        runner.task(Step("slow", (sys.executable, "-c", "slow"), 0.3), context(tmp_path))
    )
    quick = loop.add(
        runner.task(Step("quick", (sys.executable, "-c", "quick"), 5.0), context(tmp_path))
    )
    done = finish(loop, 2)
    assert (done[quick].status, done[quick].exit_code) == (StepStatus.FAIL, 3)
    assert done[slow].status is StepStatus.TIMEOUT
    assert len(loop) == 0
    # each step has its own process group, signalled on its own
    assert signal.SIGTERM in gateway.children[0].signals
    assert signal.SIGTERM not in gateway.children[1].signals
    assert all(call.new_session for call in gateway.calls)


def test_a_signal_is_seen_by_every_running_step(tmp_path: Path) -> None:
    gateway = FakeGateway(lambda spec: FakeResult(running=True))
    interrupts = Interrupts()
    runner = make_runner(gateway, interrupts)
    loop = Loop()
    numbers = [loop.add(runner.task(py_step(f"s{n}", 60.0), context(tmp_path))) for n in range(3)]
    loop.step()  # all started
    assert len(gateway.children) == 3
    interrupts._note(signal.SIGTERM)  # type: ignore[attr-defined]
    done = finish(loop, 3)
    assert all(done[n].status is StepStatus.INTERRUPTED for n in numbers)
    assert all(
        signal.SIGTERM in c.signals and signal.SIGKILL in c.signals for c in gateway.children
    )


class _Failing:
    """An observer whose ``started`` raises, as a lock file that cannot be written does."""

    def started(self, process: Any) -> None:
        raise RuntimeError("observer failed")

    def stopped(self) -> None:
        pass


def test_an_error_in_one_task_propagates_and_closing_kills_the_others(tmp_path: Path) -> None:
    gateway = FakeGateway(lambda spec: FakeResult(running=True))
    runner = make_runner(gateway, Interrupts())
    loop = Loop()
    loop.add(runner.task(py_step("quiet", 60.0), context(tmp_path)))
    loop.add(runner.task(py_step("bad", 60.0), context(tmp_path), observer=_Failing()))
    with pytest.raises(RuntimeError, match="observer failed"):
        try:
            for _ in range(5):
                loop.step()
        finally:
            loop.close()
    assert len(loop) == 0
    quiet, bad = gateway.children
    assert signal.SIGKILL in quiet.signals and signal.SIGKILL in bad.signals  # no session left


def test_closing_a_loop_of_unkillable_steps_waits_once_for_all_not_once_each(
    tmp_path: Path,
) -> None:
    """interface.md: kill_grace plus up to 7 s in all, not per step. Three steps whose first
    process survives SIGKILL are each left to the 2 s of ``KILL_WAIT``; together that is 2 s."""
    gateway = FakeGateway(lambda spec: FakeResult(running=True, unkillable=True))
    runner = make_runner(gateway, Interrupts())
    loop = Loop(closing=runner.closing)
    for name in ("a", "b", "c"):
        loop.add(runner.task(py_step(name, 60.0), context(tmp_path)))
    loop.step()
    assert len(gateway.children) == 3
    began = time.monotonic()
    loop.close()
    elapsed = time.monotonic() - began
    assert all(signal.SIGKILL in child.signals for child in gateway.children)
    assert elapsed < 3.5  # one wait of about 2 s; one each would be 6 s
    assert len(loop) == 0


def test_a_step_that_cannot_start_does_not_disturb_the_others(tmp_path: Path) -> None:
    gateway = FakeGateway(lambda spec: FakeResult())
    runner = make_runner(gateway, Interrupts())
    loop = Loop()
    bad = loop.add(runner.task(Step("bad", ("x\0y",), 5.0), context(tmp_path)))
    good = loop.add(runner.task(py_step("good"), context(tmp_path)))
    done = finish(loop, 2)
    assert done[bad].status is StepStatus.ERROR and done[good].status is StepStatus.PASS
    assert isinstance(done[good], StepResult)
