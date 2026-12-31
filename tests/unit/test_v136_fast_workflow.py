"""Unit tests for v136 fast parallel DAG workflow runner."""

from __future__ import annotations

import threading
import time

import pytest

from jarvis.core.fast_workflow import (
    FastWorkflowRunner,
    WorkflowNode,
    WorkflowNodeResult,
    resolve_workflow_levels,
)


def test_real_parallelism_two_independent_tasks() -> None:
    def sleep_task(label: str) -> str:
        time.sleep(0.08)
        return label

    nodes = [
        WorkflowNode("a", lambda: sleep_task("A")),
        WorkflowNode("b", lambda: sleep_task("B")),
    ]
    runner = FastWorkflowRunner(max_workers=2)
    t0 = time.perf_counter()
    run = runner.run(nodes)
    elapsed_s = time.perf_counter() - t0

    assert run.ok is True
    assert run.cancelled is False
    assert run.levels == (("a", "b"),)
    assert run.results["a"].value == "A"
    assert run.results["b"].value == "B"
    assert elapsed_s < 0.14
    assert run.total_ms < 140.0
    assert run.speedup_hint > 1.3


def test_max_workers_bounds_concurrency() -> None:
    lock = threading.Lock()
    active = 0
    peak = 0

    def task() -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.04)
        with lock:
            active -= 1
        return 1

    nodes = [WorkflowNode(f"n{i}", task) for i in range(4)]
    run = FastWorkflowRunner(max_workers=2).run(nodes)

    assert run.ok is True
    assert peak <= 2


def test_dependencies_run_in_topological_order_and_pass_values() -> None:
    order: list[str] = []
    lock = threading.Lock()

    def record(name: str, value: int) -> int:
        with lock:
            order.append(name)
        return value

    nodes = [
        WorkflowNode("d", lambda deps: record("d", deps["b"] + deps["c"]), depends_on=("b", "c")),
        WorkflowNode("b", lambda deps: record("b", deps["a"] * 2), depends_on=("a",)),
        WorkflowNode("c", lambda deps: record("c", deps["a"] + 5), depends_on=("a",)),
        WorkflowNode("a", lambda: record("a", 10)),
    ]

    run = FastWorkflowRunner(max_workers=4).run(nodes)

    assert run.ok is True
    assert run.levels == (("a",), ("b", "c"), ("d",))
    assert order[0] == "a"
    assert set(order[1:3]) == {"b", "c"}
    assert order[3] == "d"
    assert run.results["d"].value == 35


def test_cycle_and_missing_dependency_detection() -> None:
    cycle_nodes = [
        WorkflowNode("a", lambda: 1, depends_on=("b",)),
        WorkflowNode("b", lambda: 2, depends_on=("a",)),
    ]
    with pytest.raises(ValueError, match="cycle"):
        FastWorkflowRunner().run(cycle_nodes)

    self_cycle = [WorkflowNode("x", lambda: 1, depends_on=("x",))]
    with pytest.raises(ValueError, match="cycle"):
        resolve_workflow_levels(self_cycle)

    missing_dep = [WorkflowNode("a", lambda: 1, depends_on=("ghost",))]
    with pytest.raises(ValueError, match="ghost"):
        FastWorkflowRunner().run(missing_dep)

    duplicate = [
        WorkflowNode("dup", lambda: 1),
        WorkflowNode("dup", lambda: 2),
    ]
    with pytest.raises(ValueError, match="Duplicate"):
        resolve_workflow_levels(duplicate)


def test_retries_succeed_and_exhaust() -> None:
    counter = {"flaky": 0, "always": 0}

    def flaky() -> str:
        counter["flaky"] += 1
        if counter["flaky"] < 3:
            raise RuntimeError("transient")
        return "recovered"

    def always_fail() -> str:
        counter["always"] += 1
        raise RuntimeError("boom")

    nodes = [
        WorkflowNode("flaky", flaky, retries=2),
        WorkflowNode("always", always_fail, retries=1),
    ]
    run = FastWorkflowRunner(max_workers=2).run(nodes)

    assert run.ok is False
    assert run.results["flaky"].ok is True
    assert run.results["flaky"].value == "recovered"
    assert run.results["flaky"].attempts == 3
    assert run.results["flaky"].skipped is False

    assert run.results["always"].ok is False
    assert run.results["always"].attempts == 2
    assert run.results["always"].skipped is False
    assert run.results["always"].error is not None
    assert "boom" in run.results["always"].error


def test_failure_skips_direct_and_transitive_dependents_only() -> None:
    executed: list[str] = []

    def fail_a() -> None:
        executed.append("a")
        raise RuntimeError("a failed")

    def mark(name: str) -> str:
        executed.append(name)
        return name

    nodes = [
        WorkflowNode("a", fail_a),
        WorkflowNode("b", lambda: mark("b"), depends_on=("a",)),
        WorkflowNode("c", lambda: mark("c"), depends_on=("b",)),
        WorkflowNode("independent", lambda: mark("independent")),
    ]
    run = FastWorkflowRunner(max_workers=2).run(nodes)

    assert run.ok is False
    assert "a" in run.failed_nodes
    assert set(run.skipped_nodes) == {"b", "c"}
    assert run.results["b"].skipped is True
    assert run.results["b"].ok is False
    assert run.results["c"].skipped is True
    assert run.results["c"].ok is False
    assert run.results["independent"].ok is True
    assert run.results["independent"].value == "independent"
    assert executed == ["a", "independent"] or executed == ["independent", "a"]


def test_cooperative_cancellation_before_and_mid_workflow() -> None:
    pre_cancelled = threading.Event()
    pre_cancelled.set()
    ran = False

    def should_not_run() -> None:
        nonlocal ran
        ran = True

    pre_run = FastWorkflowRunner().run(
        [WorkflowNode("a", should_not_run), WorkflowNode("b", should_not_run, depends_on=("a",))],
        cancel_event=pre_cancelled,
    )
    assert pre_run.cancelled is True
    assert pre_run.ok is False
    assert ran is False
    assert all(r.skipped and r.error == "cancelled" for r in pre_run.results.values())

    mid_cancel = threading.Event()
    second_ran = False

    def step1() -> str:
        mid_cancel.set()
        return "done"

    def step2() -> str:
        nonlocal second_ran
        second_ran = True
        return "nope"

    mid_run = FastWorkflowRunner().run(
        [WorkflowNode("first", step1), WorkflowNode("second", step2, depends_on=("first",))],
        cancel_event=mid_cancel,
    )
    assert mid_run.cancelled is True
    assert mid_run.ok is False
    assert mid_run.results["first"].ok is True
    assert mid_run.results["second"].skipped is True
    assert mid_run.results["second"].error == "cancelled"
    assert second_ran is False


def test_timeout_does_not_hang_runner_and_supports_retries() -> None:
    attempts = 0

    def slow_then_fast() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            time.sleep(2.0)
        return "ok"

    t0 = time.perf_counter()
    run = FastWorkflowRunner().run(
        [WorkflowNode("t", slow_then_fast, timeout_s=0.05, retries=1)]
    )
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 0.8
    assert run.ok is True
    assert run.results["t"].value == "ok"
    assert run.results["t"].attempts == 2


def test_empty_workflow_and_validation() -> None:
    empty = FastWorkflowRunner().run([])
    assert empty.ok is True
    assert empty.results == {}
    assert empty.levels == ()
    assert empty.speedup_hint == 0.0

    with pytest.raises(ValueError):
        FastWorkflowRunner(max_workers=0)
    with pytest.raises(ValueError):
        WorkflowNode("", lambda: 1)
    with pytest.raises(ValueError):
        WorkflowNode("bad", lambda: 1, timeout_s=0)
    with pytest.raises(ValueError):
        WorkflowNode("bad", lambda: 1, retries=-1)

    sample = WorkflowNodeResult("a", ok=True, value=42, duration_ms=1.5, attempts=1)
    assert sample.node_id == "a"
    assert sample.skipped is False
