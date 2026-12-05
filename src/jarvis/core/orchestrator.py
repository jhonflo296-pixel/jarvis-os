from __future__ import annotations

import os
import subprocess
import threading
import time
from typing import Any, Callable

from jarvis.core.contracts import (
    TaskState,
    TaskStatus,
    UserRequest,
    WorldFact,
    utc_now,
)
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, CancellationToken, SessionState
from jarvis.execution.executor import SafeToolExecutor, reconcile_interrupted_tasks
from jarvis.execution.verification import summarize_step_evidence


def _format_mission_results(task: TaskState) -> str:
    """Synthesizes key verified outputs from `task.step_results` into a readable 2-5 line summary."""
    lines: list[str] = []
    for sr in task.step_results.values():
        out = sr.get("output") if isinstance(sr, dict) else None
        if not isinstance(out, dict):
            continue
        if "own_decision" in out and "bull_case" in out and "bear_case" in out:
            bull = out["bull_case"]
            bear = out["bear_case"]
            base = out.get("base_case") or {}
            lines.append(
                f"{out.get('symbol')}: {out['own_decision']} (Prob. éxito {out.get('prob_profit_pct')}% | EV {out.get('expected_value_pct')}%)"
            )
            lines.append(
                f"Escenarios ({out.get('horizon_days')}d): Alcista {bull.get('target_price')} ({bull.get('return_pct')}%) | "
                f"Base {base.get('target_price')} | Bajista {bear.get('target_price')} ({bear.get('return_pct')}%)"
            )
            plan_if = out.get("if_then_plan") or {}
            if plan_if.get("if_invalidation"):
                lines.append(str(plan_if["if_invalidation"]))
        elif "verdict" in out and "conviction_score" in out:
            sym = out.get("symbol", "")
            lines.append(
                f"{sym}: {out['verdict']} (Score {out['conviction_score']}/100, Confianza {out.get('confidence_pct')}%)"
            )
            lines.append(
                f"Entrada {out.get('entry_price')} | SL {out.get('stop_loss')} | "
                f"TP1 {out.get('take_profit_1')} | Capital sugerido ${out.get('recommended_capital_usd')}"
            )
            thesis = out.get("thesis") or []
            if thesis:
                lines.append("Tesis: " + " ".join(str(t) for t in thesis[:2]))
        elif "portfolio_allocation" in out:
            top = out.get("top_pick") or {}
            lines.append(
                f"Régimen: {out.get('market_regime')} | Top: {top.get('symbol')} ({top.get('verdict')}, Score {top.get('conviction_score')})"
            )
            allocs = [
                f"{a.get('symbol')} {a.get('allocation_pct')}%"
                for a in (out.get("portfolio_allocation") or [])[:4]
            ]
            if allocs:
                lines.append("Asignación: " + ", ".join(allocs))
        elif "decision" in out and "reasons" in out:
            lines.append(f"Decisión: {out['decision']}")
            extra = []
            if out.get("npv_usd") is not None:
                extra.append(f"VAN=${out['npv_usd']}")
            if out.get("irr_annual_pct") is not None:
                extra.append(f"TIR={out['irr_annual_pct']}%")
            if extra:
                lines.append("Métricas: " + " | ".join(extra))
            if out["reasons"]:
                lines.append(str(out["reasons"][0]))
        elif "cpu" in out and "ram" in out:
            lines.append(
                f"CPU {out['cpu'].get('usage_percent')}% | RAM {out['ram'].get('used_percent')}% | "
                f"Disco C libre {out.get('disk_c', {}).get('free_gb')} GB"
            )
        elif "moved_count" in out:
            lines.append(f"Archivos organizados: {out['moved_count']} en {out.get('directory')}")
        elif "tab_name" in out and "raw_title" in out:
            lines.append(f"Pestaña activa: {out['tab_name'] or 'ninguna'} ({out.get('app') or ''})")
        elif "typed_chars" in out and "mode" in out:
            lines.append(f"Texto escrito al instante ({out['typed_chars']} caracteres, modo {out['mode']}).")
        elif "memory_key" in out and "learned_preview" in out:
            lines.append(f"Aprendido [{out.get('category', 'general')}]: {out['learned_preview']}")
        elif "lessons" in out and "summary" in out:
            lines.append(f"Conocimiento recuperado ({out.get('count', 0)}): {out['summary']}")
        elif "action" in out and ("skills" in out or ("name" in out and "version" in out)):
            if out.get("action") == "list":
                names = ", ".join(s.get("name", "") for s in (out.get("skills") or [])[:6])
                lines.append(f"Skills Hermes ({out.get('count', 0)}): {names or 'ninguna todavía'}")
            else:
                lines.append(f"Skill Hermes '{out.get('name')}' v{out.get('version')} ({out.get('action')}) lista.")
        elif "instructions" in out and "name" in out:
            lines.append(f"Skill '{out['name']}' v{out.get('version')}: {out.get('description') or out['instructions'][:120]}")
        elif "missions" in out and "summary" in out:
            lines.append(f"Búsqueda cross-session: {out['summary']}")
        elif ("profile" in out and "summary" in out) or ("section" in out and "key" in out and "value" in out):
            if "section" in out and "key" in out:
                lines.append(f"Perfil actualizado [{out['section']}] {out['key']}: {out.get('value')}")
            else:
                lines.append("Perfil evolutivo: " + (", ".join(out.get("summary") or []) or "sin rasgos aún"))
        elif "role" in out and "tool_name" in out:
            lines.append(f"Delegación [{out['role']} -> {out['tool_name']}]: ok={out.get('ok')}")
        elif "target_xy" in out and ("thought" in out or "element_label" in out):
            lines.append(
                f"Acción visual en {out.get('element_label') or out.get('symbol') or 'pantalla'} {out['target_xy']}: {out.get('thought') or 'completada'}"
            )
    return "\n".join(lines[:5])


class MissionOrchestrator:
    """
    Runs the full cognitive cycle:
    perceive -> understand -> plan DAG -> policy -> execute -> observe -> verify -> replan -> report.
    Supports interactive approvals, mid-run objective interruption, startup reconciliation, and STOP.
    """

    def __init__(
        self,
        *,
        session: SessionState,
        router: ModelRouter,
        planner: CognitivePlanner,
        executor: SafeToolExecutor,
        event_bus: BoundedEventBus,
        fact_provider: Callable[[], list[WorldFact]] | None = None,
        task_persister: Callable[[TaskState], None] | None = None,
        learning: Any = None,
        hermes: Any = None,
    ) -> None:
        self.session = session
        self.router = router
        self.planner = planner
        self.executor = executor
        self.event_bus = event_bus
        self.fact_provider = fact_provider
        self.task_persister = task_persister
        self.learning = learning
        self.hermes = hermes
        self._tokens: dict[str, CancellationToken] = {}
        self._lock = threading.Lock()

    def _persist(self, task: TaskState) -> None:
        task.updated_at = utc_now()
        self.session.tasks[task.task_id] = task
        if self.task_persister:
            try:
                self.task_persister(task)
            except Exception:
                pass

    def perceive_world(self) -> dict[str, Any]:
        if self.fact_provider:
            for f in self.fact_provider():
                self.session.set_fact(f)
        return self.session.get_fresh_facts()

    def stop_all(self, reason: str = "Botón STOP activado por el usuario") -> dict[str, Any]:
        """Global STOP: cancels active tasks and terminates tracked own child processes."""
        cancelled_tasks: list[str] = []
        killed_pids: list[int] = []
        with self._lock:
            tokens = list(self._tokens.items())

        for tid, tok in tokens:
            tok.cancel()
            for pid in tok.snapshot_pids():
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/F", "/T"],
                            capture_output=True,
                            timeout=3,
                            creationflags=0x08000000,
                        )
                    killed_pids.append(pid)
                except Exception:
                    pass
            task = self.session.tasks.get(tid)
            if task and task.status in (TaskStatus.QUEUED, TaskStatus.PLANNING, TaskStatus.RUNNING, TaskStatus.VERIFYING, TaskStatus.AWAITING_APPROVAL):
                task.status = TaskStatus.CANCELLED
                task.cancelled = True
                task.response_text = f"{reason}. Pasos ya completados: {len(task.completed_steps)}."
                self._persist(task)
                cancelled_tasks.append(tid)

        self.event_bus.publish("system.stop", {"cancelled_tasks": cancelled_tasks, "killed_pids": killed_pids})
        return {"stopped": True, "cancelled_tasks": cancelled_tasks, "killed_pids": killed_pids}

    def run_mission(
        self,
        req: UserRequest,
        *,
        approval_id: str | None = None,
        existing_task: TaskState | None = None,
    ) -> TaskState:
        # Handle STOP intent directly
        if req.text.strip().lower() in ("detente", "para", "stop", "cancela", "cancelar"):
            res = self.stop_all()
            t = TaskState(
                correlation_id=req.correlation_id,
                source=req.source,
                scope=req.scope,
                goal=req.text,
                mode=req.mode,
                status=TaskStatus.CANCELLED,
                cancelled=True,
                response_text=f"Detenido de inmediato. Tareas canceladas: {res['cancelled_tasks']}.",
            )
            self._persist(t)
            return t

        # Interrupt current active mission safely if a new urgent mission arrives
        paused = self.session.pause_active_for_interrupt()
        if paused is not None and (existing_task is None or paused.task_id != existing_task.task_id):
            self._persist(paused)

        task = existing_task or TaskState(
            correlation_id=req.correlation_id,
            source=req.source,
            scope=req.scope,
            goal=req.text,
            mode=req.mode,
            status=TaskStatus.PLANNING,
        )
        self.session.push_objective(task)
        tok = self._tokens.setdefault(task.task_id, CancellationToken())
        self._persist(task)
        self.event_bus.publish("task.updated", {"task_id": task.task_id, "status": task.status.value})

        facts = self.perceive_world()
        intent = self.planner.classify_intent(task.goal)
        learned_hints = self.learning.recall_for_prompt(task.goal, limit=4) if self.learning is not None else []
        hermes_skills = self.hermes.progressive_disclosure_index(limit=12) if self.hermes is not None else []
        user_profile = self.hermes.profile.compact_summary(max_items=6) if self.hermes is not None else []

        if task.plan is None:
            task.plan = self.planner.build_plan(
                task.task_id,
                task.goal,
                {
                    "mode": req.mode.value,
                    "facts": facts,
                    "learned_knowledge": learned_hints,
                    "hermes_skills_index": hermes_skills,
                    "user_profile": user_profile,
                },
                sensitivity=req.sensitivity,
            )

        if tok.is_cancelled():
            task.status = TaskStatus.CANCELLED
            task.cancelled = True
            self._persist(task)
            return task

        if not task.plan.steps or not intent.requires_tools and len(task.plan.steps) == 0:
            # Pure conversational turn
            reply = self.router.route_and_generate(
                req.text,
                sensitivity=req.sensitivity,
                system="Eres JARVIS, asistente técnico preciso, calmado y natural en español. No inventes acciones ni resultados de herramientas.",
            )
            task.status = TaskStatus.SUCCEEDED
            task.response_text = str(reply.get("text") or "Operando en modo conversación local.")
            self._persist(task)
            return task

        task.status = TaskStatus.RUNNING
        self._persist(task)

        # Execute DAG respecting dependencies
        retries_used = 0
        for step in task.plan.steps:
            if step.step_id in task.completed_steps:
                continue
            if tok.is_cancelled():
                task.status = TaskStatus.CANCELLED
                task.cancelled = True
                self._persist(task)
                return task

            # Wait/check dependencies satisfied
            unmet = [d for d in step.depends_on if d not in task.completed_steps]
            if unmet:
                task.status = TaskStatus.FAILED
                task.response_text = f"Dependencias no satisfechas para '{step.title}': {unmet}"
                self._persist(task)
                return task

            if not step.tool_name:
                step.status = TaskStatus.SUCCEEDED
                task.completed_steps.append(step.step_id)
                continue

            step.status = TaskStatus.RUNNING
            res, pause_status, apr_req = self.executor.execute_step(
                task_id=task.task_id,
                step_id=step.step_id,
                correlation_id=task.correlation_id,
                tool_name=step.tool_name,
                arguments=step.arguments,
                mode=req.mode,
                approval_id=approval_id,
                resource_key=step.resource_key,
                idempotency_key=step.idempotency_key,
                cancel_token=tok,
            )

            task.step_results[step.step_id] = res.model_dump(mode="json")
            task.evidence.append(summarize_step_evidence(step.step_id, res))

            if pause_status == TaskStatus.AWAITING_APPROVAL:
                task.status = TaskStatus.AWAITING_APPROVAL
                task.pending_approval = apr_req
                step.status = TaskStatus.AWAITING_APPROVAL
                task.response_text = f"Se requiere autorización ({apr_req.risk_level.value}) para '{step.tool_name}': {apr_req.reason}"
                self._persist(task)
                return task

            if pause_status == TaskStatus.CANCELLED or tok.is_cancelled():
                task.status = TaskStatus.CANCELLED
                task.cancelled = True
                step.status = TaskStatus.CANCELLED
                task.response_text = "Misión cancelada mediante STOP."
                self._persist(task)
                return task

            if not res.ok:
                if res.error and res.error.recoverable and retries_used < task.plan.max_retries:
                    retries_used += 1
                    time.sleep(0.05)
                    res2, pause2, _ = self.executor.execute_step(
                        task_id=task.task_id,
                        step_id=step.step_id,
                        correlation_id=task.correlation_id,
                        tool_name=step.tool_name,
                        arguments=step.arguments,
                        mode=req.mode,
                        approval_id=approval_id,
                        resource_key=step.resource_key,
                        cancel_token=tok,
                    )
                    if res2.ok:
                        step.status = TaskStatus.SUCCEEDED
                        task.completed_steps.append(step.step_id)
                        task.step_results[step.step_id] = res2.model_dump(mode="json")
                        task.evidence[-1] = summarize_step_evidence(step.step_id, res2)
                        continue

                step.status = TaskStatus.FAILED
                task.status = TaskStatus.FAILED
                task.error = res.error
                task.response_text = f"Falló el paso '{step.title}': {res.error.message if res.error else 'Error desconocido'}"
                self._persist(task)
                if self.learning is not None:
                    try:
                        self.learning.capture_mission_lesson(task)
                    except Exception:
                        pass
                return task

            step.status = TaskStatus.SUCCEEDED
            task.completed_steps.append(step.step_id)
            approval_id = None  # single-use approval consumed

        task.status = TaskStatus.SUCCEEDED
        verified_count = sum(1 for e in task.evidence if e.get("verified"))
        base_msg = (
            f"Misión completada: {len(task.completed_steps)}/{len(task.plan.steps)} pasos ejecutados "
            f"({verified_count} verificados con evidencia real)."
        )
        summary = _format_mission_results(task)
        task.response_text = f"{base_msg}\n{summary}" if summary else base_msg
        self._persist(task)
        if self.learning is not None:
            try:
                self.learning.capture_mission_lesson(task)
            except Exception:
                pass
        if self.hermes is not None:
            try:
                self.hermes.review_and_crystallize_mission(task)
            except Exception:
                pass
        self.event_bus.publish("task.updated", {"task_id": task.task_id, "status": task.status.value})
        return task

    def resume_with_approval(self, task_id: str, approval_id: str) -> TaskState | None:
        task = self.session.tasks.get(task_id)
        if not task or task.status != TaskStatus.AWAITING_APPROVAL:
            return None
        task.pending_approval = None
        req = UserRequest(
            request_id=task.task_id,
            correlation_id=task.correlation_id,
            source=task.source,
            scope=task.scope,
            text=task.goal,
            mode=task.mode,
        )
        return self.run_mission(req, approval_id=approval_id, existing_task=task)

    def startup_reconcile(self, saved_tasks: list[TaskState]) -> list[dict[str, Any]]:
        for t in saved_tasks:
            self.session.tasks[t.task_id] = t
        report = reconcile_interrupted_tasks(saved_tasks)
        for t in saved_tasks:
            if t.status == TaskStatus.INTERRUPTED:
                self._persist(t)
        return report
