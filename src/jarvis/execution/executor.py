from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any, Callable

from jarvis.core.contracts import (
    AuditEvent,
    JarvisError,
    OperatingMode,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolRequest,
    ToolResult,
)
from jarvis.core.desktop_turn import GUIDE_NOTICE, GUIDE_TOOLS, current_turn, stale_turn
from jarvis.core.state import BoundedEventBus, CancellationToken, ResourceLockManager
from jarvis.execution.verification import verify_tool_execution
from jarvis.observability.metrics import MetricsRegistry
from jarvis.security.approved_context import consumed_r2_scope
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

_UNTRUSTED_VISUAL_RESEARCH_TOOLS = frozenset(
    {
        "research_and_prepare_solution",
        "operate_screen_and_web",
        "find_on_screen",
        "interact_with_screen",
        "observe_screen",
        "capture_screen",
        "read_screen_ocr",
        "analyze_screen",
        "web_search",
        "analyze_web_page",
        "synthesize_scientific_research",
        "autonomous_web_self_learn",
    }
)

_UNTRUSTED_TOP_LEVEL_FIELDS: tuple[str, ...] = (
    "content",
    "text",
    "ocr_text",
    "matched_text",
    "window_title",
    "summary_es",
    "research_context",
)


def _extract_untrusted_text_fields(raw_out: dict[str, Any]) -> list[tuple[str, str]]:
    """Collects top-level and nested untrusted text fields from tool output for prompt-injection scanning."""
    fields: list[tuple[str, str]] = []
    for key in _UNTRUSTED_TOP_LEVEL_FIELDS:
        val = raw_out.get(key)
        if isinstance(val, str) and val.strip():
            fields.append((key, val))

    capture_meta = raw_out.get("capture_meta")
    if isinstance(capture_meta, dict):
        for subkey in ("ocr_text", "window_title", "text"):
            subval = capture_meta.get(subkey)
            if isinstance(subval, str) and subval.strip():
                fields.append((f"capture_meta.{subkey}", subval))

    for list_key in ("matches", "results", "sources"):
        items = raw_out.get(list_key)
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items[:10]):
            if not isinstance(item, dict):
                continue
            for item_key in ("matched_text", "ocr_text", "text", "snippet", "title"):
                ival = item.get(item_key)
                if isinstance(ival, str) and ival.strip():
                    fields.append((f"{list_key}[{idx}].{item_key}", ival))
    return fields


class SafeToolExecutor:
    """
    Executes registered typed tools through:
    1) Cancellation check (STOP)
    2) DeterministicPolicyEngine (R0-R3 + single-use ApprovalGrant)
    3) ResourceLockManager (no write races)
    4) Untrusted output sanitization & PromptInjection detection
    5) Independent postcondition verification
    """

    def __init__(
        self,
        *,
        registry: InMemoryToolRegistry,
        policy: DeterministicPolicyEngine,
        locks: ResourceLockManager,
        audit: AuditLog,
        event_bus: BoundedEventBus,
        metrics: MetricsRegistry,
        max_idempotency_cache: int = 256,
    ) -> None:
        self.registry = registry
        self.policy = policy
        self.locks = locks
        self.audit = audit
        self.event_bus = event_bus
        self.metrics = metrics
        self._max_idempotency_cache = max(16, int(max_idempotency_cache))
        self._idempotency_cache: OrderedDict[str, ToolResult] = OrderedDict()
        self._cache_lock = threading.Lock()

    def execute_step(
        self,
        *,
        task_id: str,
        step_id: str,
        correlation_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        mode: OperatingMode,
        approval_id: str | None = None,
        resource_key: str | None = None,
        idempotency_key: str | None = None,
        cancel_token: CancellationToken | None = None,
    ) -> tuple[ToolResult, TaskStatus | None, Any]:
        req = ToolRequest(
            task_id=task_id,
            step_id=step_id,
            correlation_id=correlation_id,
            tool_name=tool_name,
            arguments=arguments,
            mode=mode,
            approval_id=approval_id,
        )

        if stale_turn() or (cancel_token and cancel_token.is_cancelled()):
            res = ToolResult(
                request_id=req.request_id,
                tool_name=tool_name,
                ok=False,
                error=JarvisError(code="CANCELLED", message="Ejecución cancelada por STOP.", recoverable=False),
            )
            return res, TaskStatus.CANCELLED, None

        reg = self.registry.get(tool_name)
        if reg is None:
            res = ToolResult(
                request_id=req.request_id,
                tool_name=tool_name,
                ok=False,
                error=JarvisError(code="TOOL_NOT_FOUND", message=f"Herramienta no registrada: {tool_name}", recoverable=True),
            )
            return res, TaskStatus.FAILED, None

        turn = current_turn() or getattr(cancel_token, "turn", None)
        if turn and turn.guide and (tool_name not in GUIDE_TOOLS or reg.spec.side_effects
                                  or reg.spec.risk_level != RiskLevel.R0):
            return ToolResult(
                request_id=req.request_id, tool_name=tool_name, ok=False,
                error=JarvisError(code="GUIDE_ONLY", message=GUIDE_NOTICE, recoverable=False),
            ), TaskStatus.FAILED, None
        decision = self.policy.evaluate(reg.spec, req)
        self.audit.record(
            AuditEvent(
                correlation_id=correlation_id,
                task_id=task_id,
                category="policy",
                action=f"evaluate:{tool_name}",
                risk_level=decision.risk_level,
                decision="allow" if decision.allowed else ("awaiting_approval" if decision.requires_approval else "deny"),
                details={"reason": decision.reason, "arguments": arguments},
            )
        )

        if not decision.allowed:
            if decision.requires_approval and decision.approval_request is not None:
                self.event_bus.publish(
                    "approval.requested",
                    {"task_id": task_id, "approval": decision.approval_request.model_dump(mode="json")},
                )
                res = ToolResult(
                    request_id=req.request_id,
                    tool_name=tool_name,
                    ok=False,
                    error=JarvisError(code="AWAITING_APPROVAL", message=decision.reason, recoverable=True),
                )
                return res, TaskStatus.AWAITING_APPROVAL, decision.approval_request

            res = ToolResult(
                request_id=req.request_id,
                tool_name=tool_name,
                ok=False,
                error=JarvisError(
                    code="PERMISSION_DENIED",
                    message=decision.reason,
                    recoverable=False,
                    context={"risk_level": decision.risk_level.value},
                ),
            )
            return res, TaskStatus.FAILED, None

        # Cache only successful, read-only results scoped to this request. Always re-evaluate permission first.
        cache_key = None
        if idempotency_key and decision.risk_level == RiskLevel.R0 and reg.spec.risk_level == RiskLevel.R0 and not reg.spec.side_effects:
            try:
                payload = json.dumps([task_id, step_id, tool_name, idempotency_key, arguments], sort_keys=True, default=str)
                cache_key = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            except (TypeError, ValueError):
                pass
            if cache_key is not None:
                with self._cache_lock:
                    cached = self._idempotency_cache.get(cache_key)
                    if cached is not None:
                        self._idempotency_cache.move_to_end(cache_key)
                        return cached, None, None

        # Consume R2 grants atomically BEFORE side effects; a losing replay must not execute.
        r2_consumed = False
        if decision.risk_level == RiskLevel.R2:
            r2_consumed = bool(approval_id and self.policy.approvals.consume_grant(approval_id))
            if not r2_consumed:
                res = ToolResult(request_id=req.request_id, tool_name=tool_name, ok=False,
                                 error=JarvisError(code="APPROVAL_CONSUMPTION_FAILED", message="Aprobación vencida o ya consumida.", recoverable=False))
                return res, TaskStatus.FAILED, None
        elif approval_id and decision.risk_level == RiskLevel.R1:
            self.policy.approvals.consume_grant(approval_id)

        lock_key = resource_key or str(arguments.get("path") or tool_name)
        lk = self.locks.acquire_lock(lock_key)

        t0 = time.perf_counter()
        with lk:
            if stale_turn() or (cancel_token and cancel_token.is_cancelled()):
                res = ToolResult(
                    request_id=req.request_id,
                    tool_name=tool_name,
                    ok=False,
                    error=JarvisError(code="CANCELLED", message="Cancelado antes de adquirir recurso.", recoverable=False),
                )
                return res, TaskStatus.CANCELLED, None
            try:
                with consumed_r2_scope(tool_name, arguments, r2_consumed):
                    raw_out = reg.handler(arguments)
            except Exception as exc:
                dur = round((time.perf_counter() - t0) * 1000.0, 2)
                self.metrics.incr("tool.error")
                res = ToolResult(
                    request_id=req.request_id,
                    tool_name=tool_name,
                    ok=False,
                    duration_ms=dur,
                    error=JarvisError(
                        code="TOOL_EXECUTION_ERROR",
                        message=f"{type(exc).__name__}: {exc}",
                        recoverable=decision.risk_level == RiskLevel.R0 and reg.spec.risk_level == RiskLevel.R0 and not reg.spec.side_effects,
                    ),
                )
                return res, TaskStatus.FAILED, None

        dur = round((time.perf_counter() - t0) * 1000.0, 2)
        self.metrics.record_latency(f"tool.{tool_name}", dur)

        # Prompt-injection guard on untrusted outputs (top-level + OCR/visual/research + nested capture_meta)
        untrusted = bool(
            reg.untrusted_output
            or getattr(reg.spec, "untrusted_output", False)
            or tool_name in _UNTRUSTED_VISUAL_RESEARCH_TOOLS
        )
        if untrusted and isinstance(raw_out, dict):
            scanned_fields = _extract_untrusted_text_fields(raw_out)
            all_hits: list[str] = []
            matched_fields: list[str] = []
            flagged_blobs: list[str] = []
            for field_name, text_val in scanned_fields:
                field_hits = PromptInjectionGuard.detect(text_val)
                if field_hits:
                    matched_fields.append(field_name)
                    flagged_blobs.append(text_val)
                    for h in field_hits:
                        if h not in all_hits:
                            all_hits.append(h)
            if all_hits:
                self.audit.record(
                    AuditEvent(
                        correlation_id=correlation_id,
                        task_id=task_id,
                        category="security",
                        action="prompt_injection_detected",
                        risk_level=RiskLevel.R2,
                        decision="isolated",
                        details={
                            "tool": tool_name,
                            "patterns_matched": len(all_hits),
                            "fields": matched_fields,
                        },
                    )
                )
                raw_out["injection_warning"] = True
                raw_out["injection_detected"] = True
                raw_out["injection_fields"] = matched_fields
                primary_blob = str(raw_out.get("content") or raw_out.get("text") or "")
                wrap_source_blob = (
                    primary_blob
                    if primary_blob and PromptInjectionGuard.detect(primary_blob)
                    else "\n".join(flagged_blobs)
                )
                raw_out["wrapped_content"] = PromptInjectionGuard.wrap_untrusted(tool_name, wrap_source_blob)

        if stale_turn() or (cancel_token and cancel_token.is_cancelled()):
            return ToolResult(
                request_id=req.request_id, tool_name=tool_name, ok=False,
                error=JarvisError(code="CANCELLED", message="Interrumpido. Revisa el último cambio.", recoverable=False),
            ), TaskStatus.CANCELLED, None
        verification = verify_tool_execution(reg, arguments, raw_out)
        ok_flag = bool(verification.verified) if reg.verifier is not None else True
        verify_err = (
            None
            if ok_flag
            else JarvisError(
                code="VERIFICATION_FAILED",
                message=verification.message or f"Verificación fallida para '{tool_name}'.",
                recoverable=False,
                context={"strategy": verification.strategy},
            )
        )

        res = ToolResult(
            request_id=req.request_id,
            tool_name=tool_name,
            ok=ok_flag,
            output=raw_out,
            untrusted=untrusted,
            verified=verification.verified,
            verification=verification,
            error=verify_err,
            duration_ms=dur,
        )
        if cache_key is not None and ok_flag:
            with self._cache_lock:
                self._idempotency_cache[cache_key] = res
                self._idempotency_cache.move_to_end(cache_key)
                while len(self._idempotency_cache) > self._max_idempotency_cache:
                    self._idempotency_cache.popitem(last=False)

        self.audit.record(
            AuditEvent(
                correlation_id=correlation_id,
                task_id=task_id,
                category="execution",
                action=f"executed:{tool_name}",
                risk_level=decision.risk_level,
                decision="verified" if verification.verified else "unverified",
                details={"duration_ms": dur},
            )
        )
        return res, None, None


def reconcile_interrupted_tasks(tasks: list[TaskState], *, can_reexecute: Callable[[Any], bool] | None = None) -> list[dict[str, Any]]:
    """
    On startup recovery:
    - Marks running/verifying tasks interrupted by unexpected crash/reboot as INTERRUPTED.
    - Separates steps safe to resume (idempotent) from external non-idempotent steps that require human review.
    """
    actions: list[dict[str, Any]] = []
    for task in tasks:
        if task.status in (TaskStatus.RUNNING, TaskStatus.VERIFYING, TaskStatus.PLANNING):
            task.status = TaskStatus.INTERRUPTED
            pending_non_idem = []
            if task.plan:
                for step in task.plan.steps:
                    safe = can_reexecute(step) if can_reexecute is not None else step.idempotent
                    if step.step_id not in task.completed_steps and not safe:
                        pending_non_idem.append(step.step_id)
            actions.append({
                "task_id": task.task_id,
                "goal": task.goal,
                "new_status": task.status.value,
                "requires_confirmation_for_steps": pending_non_idem,
                "safe_to_auto_resume": len(pending_non_idem) == 0,
            })
    return actions
