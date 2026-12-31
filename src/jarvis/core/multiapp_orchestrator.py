"""Multi-application orchestration helpers (v147).

Plans and chains complex workflows spanning multiple desktop/web applications
with shared thread-safe context, smart app-focus switching (skipping redundant
switches), topological dependency resolution, retry/failure propagation,
cooperative cancellation, and irreversible-action pause/resume gating.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jarvis.core.skydive_v127 import IrreversibleActionGate

__all__ = [
    "AppStepSpec",
    "MultiAppContext",
    "MultiAppStepOutcome",
    "MultiAppWorkflowResult",
    "resolve_multiapp_order",
    "MultiAppOrchestrator",
]


@dataclass(frozen=True)
class AppStepSpec:
    """Declarative step executed inside a specific target application."""

    step_id: str
    app_name: str
    action_goal: str
    fn: Callable[[dict[str, Any]], Any]
    depends_on: tuple[str, ...] = ()
    output_key: str | None = None
    requires_focus: bool = True
    retries: int = 0

    def __post_init__(self) -> None:
        if not str(self.step_id or "").strip():
            raise ValueError("step_id must not be empty")
        if not str(self.app_name or "").strip():
            raise ValueError("app_name must not be empty")
        if not callable(self.fn):
            raise TypeError("fn must be callable")
        if isinstance(self.retries, bool) or int(self.retries) < 0:
            raise ValueError("retries must be >= 0")


class MultiAppContext:
    """Thread-safe shared blackboard preserving state across application switches."""

    def __init__(self, initial: Mapping[str, Any] | None = None) -> None:
        self._lock = threading.RLock()
        self._values: dict[str, Any] = dict(initial or {})
        self.active_app: str = ""
        self.app_switch_log: list[dict[str, Any]] = []

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._values[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._values.get(key, default)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._values)

    def record_switch(self, from_app: str, to_app: str, step_id: str, ok: bool) -> None:
        with self._lock:
            self.app_switch_log.append(
                {
                    "from_app": from_app,
                    "to_app": to_app,
                    "step_id": step_id,
                    "ok": bool(ok),
                    "timestamp": time.monotonic(),
                }
            )
            if ok:
                self.active_app = to_app


@dataclass(frozen=True)
class MultiAppStepOutcome:
    """Outcome of a single step within a multi-app workflow."""

    step_id: str
    app_name: str
    ok: bool
    value: Any = None
    error: str = ""
    attempts: int = 0
    duration_ms: float = 0.0
    skipped: bool = False
    paused: bool = False


@dataclass(frozen=True)
class MultiAppWorkflowResult:
    """Aggregate outcome of a multi-app workflow execution."""

    ok: bool
    steps: dict[str, MultiAppStepOutcome] = field(default_factory=dict)
    context_snapshot: dict[str, Any] = field(default_factory=dict)
    app_switches: list[dict[str, Any]] = field(default_factory=list)
    paused_at_step: str | None = None
    confirmation_prompt_es: str = ""
    cancelled: bool = False
    total_ms: float = 0.0


def resolve_multiapp_order(steps: Sequence[AppStepSpec]) -> list[AppStepSpec]:
    """Topologically sorts steps via Kahn's algorithm, rejecting duplicates, missing deps, and cycles."""
    by_id: dict[str, AppStepSpec] = {}
    for step in steps:
        if step.step_id in by_id:
            raise ValueError(f"Duplicate step_id: {step.step_id!r}")
        by_id[step.step_id] = step

    in_degree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {sid: [] for sid in by_id}
    for step in steps:
        unique_deps = list(dict.fromkeys(step.depends_on))
        for dep in unique_deps:
            if dep not in by_id:
                raise ValueError(f"Step {step.step_id!r} depends on missing step {dep!r}")
            dependents[dep].append(step.step_id)
        in_degree[step.step_id] = len(unique_deps)

    queue: deque[str] = deque(step.step_id for step in steps if in_degree[step.step_id] == 0)
    ordered: list[AppStepSpec] = []
    while queue:
        sid = queue.popleft()
        ordered.append(by_id[sid])
        for nxt in dependents[sid]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(ordered) != len(steps):
        raise ValueError("Cycle detected in multi-app workflow dependencies")
    return ordered


class MultiAppOrchestrator:
    """Executes chained tasks across multiple applications without losing context."""

    def __init__(
        self,
        *,
        focus_app_fn: Callable[[str], dict[str, Any]] | None = None,
        confirmation_gate: IrreversibleActionGate | None = None,
        enforce_confirmation_gate: bool = True,
    ) -> None:
        self._focus_app_fn = focus_app_fn
        self._confirmation_gate = confirmation_gate or IrreversibleActionGate()
        self.enforce_confirmation_gate = bool(enforce_confirmation_gate)

    def run(
        self,
        steps: Sequence[AppStepSpec],
        *,
        initial_context: Mapping[str, Any] | None = None,
        confirmed_steps: set[str] | frozenset[str] | None = None,
        completed_steps: set[str] | frozenset[str] | None = None,
        prev_outcomes: Mapping[str, MultiAppStepOutcome] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> MultiAppWorkflowResult:
        t0 = time.perf_counter()
        ordered = resolve_multiapp_order(steps)
        ctx = MultiAppContext(initial=initial_context)
        confirmed = set(confirmed_steps or ())
        completed = set(completed_steps or ())
        outcomes: dict[str, MultiAppStepOutcome] = dict(prev_outcomes or {})
        all_ok = True
        cancelled = False
        paused_at_step: str | None = None
        confirmation_prompt_es = ""

        for step in ordered:
            if step.step_id in completed:
                if step.step_id not in outcomes:
                    outcomes[step.step_id] = MultiAppStepOutcome(
                        step_id=step.step_id,
                        app_name=step.app_name,
                        ok=True,
                        value=ctx.get(step.output_key or step.step_id),
                        skipped=True,
                    )
                continue

            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                all_ok = False
                break

            failed_dep = next(
                (dep for dep in step.depends_on if dep in outcomes and (not outcomes[dep].ok or outcomes[dep].paused)),
                None,
            )
            if failed_dep is not None:
                outcomes[step.step_id] = MultiAppStepOutcome(
                    step_id=step.step_id,
                    app_name=step.app_name,
                    ok=False,
                    error=f"dependency_failed:{failed_dep}",
                    skipped=True,
                )
                all_ok = False
                continue

            if self.enforce_confirmation_gate and step.step_id not in confirmed:
                decision = self._confirmation_gate.evaluate(step.action_goal)
                if decision.requires_confirmation:
                    paused_at_step = step.step_id
                    confirmation_prompt_es = decision.prompt_es
                    outcomes[step.step_id] = MultiAppStepOutcome(
                        step_id=step.step_id,
                        app_name=step.app_name,
                        ok=True,
                        paused=True,
                    )
                    break

            if step.requires_focus and step.app_name.lower() != ctx.active_app.lower():
                prev_app = ctx.active_app
                if self._focus_app_fn is not None:
                    try:
                        focus_res = self._focus_app_fn(step.app_name)
                    except Exception as exc:
                        focus_res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    focus_ok = bool(isinstance(focus_res, dict) and focus_res.get("ok", True))
                    ctx.record_switch(prev_app, step.app_name, step.step_id, ok=focus_ok)
                    if not focus_ok:
                        outcomes[step.step_id] = MultiAppStepOutcome(
                            step_id=step.step_id,
                            app_name=step.app_name,
                            ok=False,
                            error=f"focus_failed:{step.app_name}",
                        )
                        all_ok = False
                        continue
                else:
                    ctx.record_switch(prev_app, step.app_name, step.step_id, ok=True)

            s_t0 = time.perf_counter()
            attempts = 0
            last_err = ""
            succeeded = False
            value: Any = None
            max_attempts = 1 + int(step.retries)
            for _ in range(max_attempts):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    last_err = "cancelled"
                    break
                attempts += 1
                try:
                    value = step.fn(ctx.snapshot())
                    succeeded = True
                    break
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"

            dur_ms = round((time.perf_counter() - s_t0) * 1000.0, 2)
            if succeeded:
                ctx.set(step.output_key or step.step_id, value)
                outcomes[step.step_id] = MultiAppStepOutcome(
                    step_id=step.step_id,
                    app_name=step.app_name,
                    ok=True,
                    value=value,
                    attempts=attempts,
                    duration_ms=dur_ms,
                )
            else:
                outcomes[step.step_id] = MultiAppStepOutcome(
                    step_id=step.step_id,
                    app_name=step.app_name,
                    ok=False,
                    error=last_err,
                    attempts=attempts,
                    duration_ms=dur_ms,
                )
                all_ok = False
                if cancelled:
                    break

        return MultiAppWorkflowResult(
            ok=all_ok and not cancelled,
            steps=outcomes,
            context_snapshot=ctx.snapshot(),
            app_switches=list(ctx.app_switch_log),
            paused_at_step=paused_at_step,
            confirmation_prompt_es=confirmation_prompt_es,
            cancelled=cancelled,
            total_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    def resume(
        self,
        steps: Sequence[AppStepSpec],
        prev_result: MultiAppWorkflowResult,
        *,
        approve_paused_step: bool = True,
        cancel_event: threading.Event | None = None,
    ) -> MultiAppWorkflowResult:
        completed = {
            sid for sid, outcome in prev_result.steps.items() if outcome.ok and not outcome.paused
        }
        preserved_outcomes = {
            sid: outcome for sid, outcome in prev_result.steps.items() if sid in completed
        }
        confirmed: set[str] = set()
        if approve_paused_step and prev_result.paused_at_step:
            confirmed.add(prev_result.paused_at_step)
        return self.run(
            steps,
            initial_context=prev_result.context_snapshot,
            confirmed_steps=confirmed,
            completed_steps=completed,
            prev_outcomes=preserved_outcomes,
            cancel_event=cancel_event,
        )
