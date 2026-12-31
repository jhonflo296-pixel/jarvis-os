"""Fast parallel DAG workflow runner (v136).

Executes dependency graphs in topological levels using a bounded
``ThreadPoolExecutor`` so independent nodes run concurrently, while
propagating failures (skipping direct and transitive dependents),
supporting per-node timeouts and retries, measuring real wall time
and ``speedup_hint``, and honoring cooperative cancellation.
"""

from __future__ import annotations

import inspect
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any

__all__ = [
    "WorkflowNode",
    "WorkflowNodeResult",
    "WorkflowRunResult",
    "FastWorkflowRunner",
    "resolve_workflow_levels",
]

_POSITIONAL_KINDS = frozenset(
    {
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    }
)


@dataclass(frozen=True)
class WorkflowNode:
    """Declarative unit of work in a DAG workflow."""

    node_id: str
    fn: Callable[..., Any]
    depends_on: tuple[str, ...] = ()
    timeout_s: float | None = None
    retries: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        if not callable(self.fn):
            raise TypeError(f"fn for node '{self.node_id}' must be callable")
        if not isinstance(self.depends_on, tuple):
            raise TypeError(f"depends_on for node '{self.node_id}' must be a tuple[str, ...]")
        for dep in self.depends_on:
            if not isinstance(dep, str) or not dep.strip():
                raise ValueError(f"depends_on entries for node '{self.node_id}' must be non-empty strings")
        if self.timeout_s is not None:
            if isinstance(self.timeout_s, bool) or not isinstance(self.timeout_s, (int, float)):
                raise ValueError(f"timeout_s for node '{self.node_id}' must be a positive finite number")
            if not math.isfinite(self.timeout_s) or self.timeout_s <= 0:
                raise ValueError(f"timeout_s for node '{self.node_id}' must be > 0 and finite")
        if isinstance(self.retries, bool) or not isinstance(self.retries, int) or self.retries < 0:
            raise ValueError(f"retries for node '{self.node_id}' must be an int >= 0")


@dataclass(frozen=True)
class WorkflowNodeResult:
    """Outcome of a single workflow node execution."""

    node_id: str
    ok: bool
    value: Any = None
    error: str | None = None
    duration_ms: float = 0.0
    attempts: int = 0
    skipped: bool = False


@dataclass(frozen=True)
class WorkflowRunResult:
    """Aggregate result and timing metrics for a workflow run."""

    results: dict[str, WorkflowNodeResult]
    levels: tuple[tuple[str, ...], ...]
    total_ms: float
    sum_duration_ms: float
    speedup_hint: float
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        """True when not cancelled and every node succeeded without skipping."""
        return not self.cancelled and all(r.ok and not r.skipped for r in self.results.values())

    @property
    def failed_nodes(self) -> tuple[str, ...]:
        """IDs of nodes that executed and failed."""
        return tuple(nid for nid, r in self.results.items() if not r.ok and not r.skipped)

    @property
    def skipped_nodes(self) -> tuple[str, ...]:
        """IDs of nodes that were skipped due to failed dependencies or cancellation."""
        return tuple(nid for nid, r in self.results.items() if r.skipped)


def _format_error(exc: BaseException) -> str:
    message = str(exc).strip()
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


def _accepts_deps_arg(fn: Callable[..., Any]) -> bool:
    """Return True if ``fn`` declares at least one required positional parameter."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        param.kind in _POSITIONAL_KINDS and param.default is inspect.Parameter.empty
        for param in sig.parameters.values()
    )


def _invoke_with_optional_timeout(
    fn: Callable[..., Any],
    call_args: tuple[Any, ...],
    timeout_s: float | None,
) -> Any:
    """Invoke ``fn(*call_args)``, enforcing ``timeout_s`` via a daemon thread.

    Using a daemon thread avoids blocking ``ThreadPoolExecutor.shutdown()`` if a
    timed-out function keeps running.
    """
    if timeout_s is None:
        return fn(*call_args)

    done = threading.Event()
    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["value"] = fn(*call_args)
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()

    if not done.wait(timeout=timeout_s):
        raise TimeoutError(f"node timed out after {timeout_s}s")

    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def resolve_workflow_levels(nodes: Sequence[WorkflowNode]) -> tuple[tuple[str, ...], ...]:
    """Validate a workflow DAG and partition node IDs into parallel topological levels.

    Raises:
        ValueError: If duplicate node IDs, missing dependencies, or cycles exist.
    """
    if not nodes:
        return ()

    node_map: dict[str, WorkflowNode] = {}
    order: list[str] = []
    for node in nodes:
        if node.node_id in node_map:
            raise ValueError(f"Duplicate node_id detected: '{node.node_id}'")
        node_map[node.node_id] = node
        order.append(node.node_id)

    unique_deps: dict[str, tuple[str, ...]] = {}
    dependents: dict[str, list[str]] = {nid: [] for nid in order}
    in_degree: dict[str, int] = {}

    for nid in order:
        seen: set[str] = set()
        deduped: list[str] = []
        for dep in node_map[nid].depends_on:
            if dep not in node_map:
                raise ValueError(f"Node '{nid}' depends on missing node '{dep}'")
            if dep not in seen:
                seen.add(dep)
                deduped.append(dep)
                dependents[dep].append(nid)
        unique_deps[nid] = tuple(deduped)
        in_degree[nid] = len(deduped)

    current_level = [nid for nid in order if in_degree[nid] == 0]
    levels: list[tuple[str, ...]] = []
    visited = 0

    while current_level:
        levels.append(tuple(current_level))
        visited += len(current_level)
        next_set: set[str] = set()
        for nid in current_level:
            for child in dependents[nid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_set.add(child)
        current_level = [nid for nid in order if nid in next_set]

    if visited < len(order):
        cycle_nodes = [nid for nid in order if in_degree[nid] > 0]
        raise ValueError(f"Workflow cycle detected involving nodes: {', '.join(cycle_nodes)}")

    return tuple(levels)


class FastWorkflowRunner:
    """Bounded parallel executor for DAG workflows with failure skipping and cancellation."""

    def __init__(self, max_workers: int | None = None) -> None:
        if max_workers is None:
            resolved = min(32, (os.cpu_count() or 1) + 4)
        else:
            if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
                raise ValueError("max_workers must be an int >= 1 or None")
            resolved = max_workers
        self.max_workers = resolved

    @staticmethod
    def resolve_levels(nodes: Sequence[WorkflowNode]) -> tuple[tuple[str, ...], ...]:
        """Resolve topological execution levels and validate DAG integrity."""
        return resolve_workflow_levels(nodes)

    def _execute_node(
        self,
        node: WorkflowNode,
        dep_values: dict[str, Any],
        cancel_event: threading.Event | None,
    ) -> WorkflowNodeResult:
        if cancel_event is not None and cancel_event.is_set():
            return WorkflowNodeResult(
                node_id=node.node_id,
                ok=False,
                value=None,
                error="cancelled",
                duration_ms=0.0,
                attempts=0,
                skipped=True,
            )

        call_args: tuple[Any, ...] = (dep_values,) if _accepts_deps_arg(node.fn) else ()
        max_attempts = 1 + node.retries
        started = time.perf_counter()
        last_error: str | None = None
        attempts = 0

        for attempt in range(1, max_attempts + 1):
            if cancel_event is not None and cancel_event.is_set():
                duration_ms = (time.perf_counter() - started) * 1000.0
                return WorkflowNodeResult(
                    node_id=node.node_id,
                    ok=False,
                    value=None,
                    error="cancelled",
                    duration_ms=duration_ms,
                    attempts=attempts,
                    skipped=attempts == 0,
                )

            attempts = attempt
            try:
                value = _invoke_with_optional_timeout(node.fn, call_args, node.timeout_s)
            except Exception as exc:  # noqa: BLE001
                last_error = _format_error(exc)
            else:
                duration_ms = (time.perf_counter() - started) * 1000.0
                return WorkflowNodeResult(
                    node_id=node.node_id,
                    ok=True,
                    value=value,
                    error=None,
                    duration_ms=duration_ms,
                    attempts=attempts,
                    skipped=False,
                )

        duration_ms = (time.perf_counter() - started) * 1000.0
        return WorkflowNodeResult(
            node_id=node.node_id,
            ok=False,
            value=None,
            error=last_error,
            duration_ms=duration_ms,
            attempts=attempts,
            skipped=False,
        )

    def run(
        self,
        nodes: Sequence[WorkflowNode],
        cancel_event: threading.Event | None = None,
    ) -> WorkflowRunResult:
        """Execute all workflow nodes level by level with bounded parallelism."""
        levels = self.resolve_levels(nodes)
        node_map = {node.node_id: node for node in nodes}
        results: dict[str, WorkflowNodeResult] = {}
        cancelled = False

        t0 = time.perf_counter()

        if levels:
            pool_size = min(self.max_workers, max(len(level) for level in levels))
            with ThreadPoolExecutor(max_workers=pool_size) as executor:
                for level_idx, level in enumerate(levels):
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        for rem_level in levels[level_idx:]:
                            for rem_id in rem_level:
                                results[rem_id] = WorkflowNodeResult(
                                    node_id=rem_id,
                                    ok=False,
                                    value=None,
                                    error="cancelled",
                                    duration_ms=0.0,
                                    attempts=0,
                                    skipped=True,
                                )
                        break

                    to_run: list[WorkflowNode] = []
                    for nid in level:
                        node = node_map[nid]
                        failed_deps = [dep for dep in node.depends_on if not results[dep].ok]
                        if failed_deps:
                            results[nid] = WorkflowNodeResult(
                                node_id=nid,
                                ok=False,
                                value=None,
                                error=f"dependency_failed:{','.join(failed_deps)}",
                                duration_ms=0.0,
                                attempts=0,
                                skipped=True,
                            )
                        else:
                            to_run.append(node)

                    if not to_run:
                        continue

                    futures = {
                        executor.submit(
                            self._execute_node,
                            node,
                            {dep: results[dep].value for dep in node.depends_on},
                            cancel_event,
                        ): node.node_id
                        for node in to_run
                    }
                    for future in as_completed(futures):
                        res = future.result()
                        results[res.node_id] = res
                        if res.error == "cancelled":
                            cancelled = True

        total_ms = (time.perf_counter() - t0) * 1000.0
        ordered_results = {node.node_id: results[node.node_id] for node in nodes}
        sum_duration_ms = sum(r.duration_ms for r in ordered_results.values())
        speedup_hint = (sum_duration_ms / total_ms) if total_ms > 0.0 else 0.0

        return WorkflowRunResult(
            results=ordered_results,
            levels=levels,
            total_ms=total_ms,
            sum_duration_ms=sum_duration_ms,
            speedup_hint=speedup_hint,
            cancelled=cancelled,
        )
