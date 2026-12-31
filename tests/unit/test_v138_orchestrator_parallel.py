"""Unit tests for v138 FastWorkflowRunner wiring inside MissionOrchestrator."""

from __future__ import annotations

import threading
import time

from jarvis.core.fast_workflow import WorkflowNode
from jarvis.core.orchestrator import MissionOrchestrator


def test_orchestrator_run_parallel_steps_executes_concurrently() -> None:
    def _work(tag: str) -> str:
        time.sleep(0.08)
        return f"done:{tag}"

    nodes = [
        WorkflowNode(node_id="a", fn=lambda: _work("a")),
        WorkflowNode(node_id="b", fn=lambda: _work("b")),
        WorkflowNode(
            node_id="merge",
            fn=lambda deps: f"{deps['a']}+{deps['b']}",
            depends_on=("a", "b"),
        ),
    ]
    orch = object.__new__(MissionOrchestrator)
    t0 = time.perf_counter()
    res = orch.run_parallel_steps(nodes, max_workers=4)
    elapsed = time.perf_counter() - t0

    assert res.ok is True
    assert res.results["merge"].value == "done:a+done:b"
    assert res.speedup_hint > 1.25
    assert elapsed < 0.16


def test_orchestrator_run_parallel_steps_honors_cancel() -> None:
    ev = threading.Event()
    ev.set()
    nodes = [WorkflowNode(node_id="x", fn=lambda: "never")]
    orch = object.__new__(MissionOrchestrator)
    res = orch.run_parallel_steps(nodes, cancel_event=ev)
    assert res.cancelled is True
