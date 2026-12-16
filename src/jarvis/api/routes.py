from __future__ import annotations

import asyncio
import json
import socket
import time
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from jarvis.api.authentication import make_auth_dependency
from jarvis.app import JarvisRuntime
from jarvis.core.contracts import MemoryRecord, OperatingMode, UserRequest
from jarvis.tools.trading import scan_market_opportunities

ALLOWED_SELF_IMPROVE_ACTIONS: frozenset[str] = frozenset({
    "audit_codebase",
    "propose_upgrade",
    "list_proposals",
    "apply_upgrade",
    "reject_upgrade",
    "rollback_upgrade",
    "run_learning_and_improve_cycle",
    "compare_models",
    "checkpoint_status",
    "inspect_architecture_map",
    "read_own_source",
    "detect_improvement_opportunities",
    "continuous_health_check",
})

ALLOWED_PROPOSAL_STATUS_FILTERS: frozenset[str] = frozenset({
    "",
    "pending_approval",
    "applied",
    "rejected",
    "rolled_back",
    "rolled_back_on_verification_failure",
})

ALLOWED_GOOGLE_FLOW_CONTROL_ACTIONS: frozenset[str] = frozenset({
    "status",
    "pause",
    "resume",
    "list",
    "audit_continuity",
    "repair_continuity",
    "edit_shot",
})


class MissionSubmit(BaseModel):
    text: str
    mode: OperatingMode | None = None
    source: str = "api"


class ApprovalDecisionBody(BaseModel):
    approve: bool


class MemoryCreateBody(BaseModel):
    layer: str = "semantic"
    key: str
    content: str


class ScheduleCreateBody(BaseModel):
    name: str
    kind: str = "reminder"
    delay_seconds: float = 10.0
    interval_seconds: float | None = None
    payload: dict[str, Any] = {}


class ResourcePermissionBody(BaseModel):
    resource: str
    enabled: bool


class GrantPermissionBody(BaseModel):
    tool_name: str
    ttl_minutes: int | None = None


class TradingDecisionBody(BaseModel):
    symbol: str = "BTC-USD"
    capital_usd: float | None = None
    risk_percent: float = 1.5
    auto_execute_paper: bool = False
    closes_1d: list[float] | None = None
    highs_1d: list[float] | None = None
    lows_1d: list[float] | None = None


class TradingPredictBody(BaseModel):
    symbol: str = "BTC-USD"
    horizon_days: int = 30
    capital_usd: float | None = None
    auto_execute_paper: bool = False
    closes_1d: list[float] | None = None
    highs_1d: list[float] | None = None
    lows_1d: list[float] | None = None


class LearnBody(BaseModel):
    topic: str = ""
    knowledge: str
    category: str = "auto"
    tags: list[str] = []


class SkillManageBody(BaseModel):
    action: str = "create"
    name: str = ""
    description: str = ""
    instructions: str = ""
    category: str = "general"
    triggers: list[str] = []


class ProfileUpdateBody(BaseModel):
    action: str = "update"
    section: str = "preferences"
    key: str = ""
    value: str = ""


class MeetingJoinBody(BaseModel):
    link_or_code: str = ""
    platform_hint: str = ""
    profile_hint: str = ""
    as_participant: bool = True
    participant_name: str = "NOVA"
    mute_mic_on_join: bool | None = None
    disable_cam_on_join: bool = True
    auto_click_join: bool = True
    guest_name: str = ""
    dry_run: bool = False
    lobby_override: dict[str, Any] | None = None
    cdp_override: dict[str, Any] | None = None


class AgentMeetAccountBody(BaseModel):
    url: str = "https://accounts.google.com"
    dry_run: bool = False


class DeepReasonBody(BaseModel):
    problem_or_question: str
    domain: str = "general"
    constraints: list[str] = []
    use_cloud_synthesis: bool = True


class DeepLearnBody(BaseModel):
    topic: str = ""
    experience_or_text: str
    domain: str = "general"
    causal_relations: list[dict[str, Any]] | None = None
    create_skill: bool = False


class AutonomousLearnBody(BaseModel):
    action: str = "investigate"
    topic_hint: str = ""
    max_topics: int = 2
    use_web: bool = True
    dry_run: bool = False
    propose_only: bool = False
    reason: str = ""


class EvolveCapabilityBody(BaseModel):
    action: str = "evolve"
    goal: str = ""
    domain: str = ""
    use_web: bool = True
    name: str = ""
    dry_run: bool = False


class QuantForecastBody(BaseModel):
    symbol: str = "BTC-USD"
    horizon_days: int = 21
    capital_usd: float | None = None
    risk_percent: float = 1.5
    auto_execute_paper: bool = False
    closes_1d: list[float] | None = None
    highs_1d: list[float] | None = None
    lows_1d: list[float] | None = None
    closes_1h: list[float] | None = None


class DatasetAnalyzeBody(BaseModel):
    file_path: str
    target_column: str = ""
    sqlite_table: str = ""
    max_rows: int = 250000
    export_report_path: str = ""


class ScientificResearchBody(BaseModel):
    query_or_topic: str
    local_paths: list[str] = []
    include_online: bool = True
    max_papers: int = 8
    save_to_rag: bool = True
    export_path: str = ""
    online_papers_override: list[dict[str, Any]] | None = None


class WorkflowAutomateBody(BaseModel):
    goal: str
    constraints: list[str] = []
    pipeline_steps: list[dict[str, Any]] = []
    schedule_name: str = ""
    schedule_interval_minutes: float | None = None
    output_report_path: str = ""
    crystallize_skill: bool = True


class NeuroSymbolicBody(BaseModel):
    mode: str = "math"
    expression: str = ""
    variables: dict[str, float] = {}
    quadratic: list[float] | None = None
    integrate_bounds: list[float] | None = None
    var_name: str = "x"
    prior_h: float = 0.5
    likelihood_e_given_h: float = 0.8
    likelihood_e_given_not_h: float = 0.2
    premises: list[str] = []
    facts: dict[str, bool] = {}
    conclusion: str = ""
    start_date: str = ""
    end_date: str = ""
    point_a: list[float] = []
    point_b: list[float] = []
    candidate_text: str = ""
    evidence_texts: list[str] = []
    discipline: str = ""
    question: str = ""


class MemoryLifecycleBody(BaseModel):
    action: str = "graph_query"
    query: str = ""
    limit: int = 8
    key: str = ""
    corrected_content: str = ""
    reason: str = ""
    event_summary: str = ""
    outcome: str = "succeeded"
    min_confidence: float = 0.25


class AdaptiveRLBody(BaseModel):
    action: str = "recommend_strategy"
    domain: str = "general"
    strategy: str = "default"
    reward: float = 0.5
    candidates: list[str] | None = None
    examples: list[dict[str, Any]] = []
    rule_name: str = "few_shot_rule"
    query_input: Any = None
    error_signature: str = ""
    root_cause: str = ""
    prevention_rule: str = ""


class PronunciationBody(BaseModel):
    action: str = "list"
    term: str = ""
    spoken: str = ""


class VoiceConfigUpdateBody(BaseModel):
    voice_name: str = ""
    fallback_voice_name: str = ""
    turn_sensitivity: str = ""
    mood: str = ""
    call_audio_mode: str = ""


class GoogleFlowProduceBody(BaseModel):
    topic: str
    kind: str = "cinema"
    duration_seconds: int = 120
    clip_seconds: int = 8
    style: str = "auto"
    aspect_ratio: str = "16:9"
    transition_style: str = "seamless_film"
    mode: str = "plan_only"
    character_notes: str = ""
    audio_language: str = "es"
    dry_run: bool = True
    run_in_background: bool = False


class GoogleFlowAuditBody(BaseModel):
    project: str = ""


class GoogleFlowControlBody(BaseModel):
    action: str = "status"
    project: str = ""
    shot_number: int | None = None
    new_direction: str = ""
    new_flow_mode: str = ""
    max_shots: int | None = None
    profile_hint: str = ""
    auto_export: bool = False
    dry_run: bool = False
    run_in_background: bool = True


class CognitionAuditBody(BaseModel):
    candidate_text: str
    evidence_texts: list[str] = []
    known_facts: list[str] = []


class AdaptationObserveBody(BaseModel):
    text: str
    channel: str = "api"
    domain: str = "general"
    active_strategy: str = "default"
    context: dict[str, Any] | None = None


class ResilienceInspectBody(BaseModel):
    text: str = ""
    source: str = "api"
    source_timestamps: dict[str, str] | None = None


class CognitionSimulateBody(BaseModel):
    action_name: str
    baseline_metrics: dict[str, float] = {}
    risk_factors: list[dict[str, Any]] = []
    trials: int = 200


class CognitionMetaDecideBody(BaseModel):
    topic_or_question: str
    context_notes: list[str] = []
    evidence_items: list[str] = []
    statistical_metrics: dict[str, Any] | list[float] | None = None
    options: list[str] = []
    domain: str = "general"
    risk_tolerance: str = "balanced"


class CausalDoBody(BaseModel):
    mode: str = "do_intervention"
    intervention_node: str = ""
    intervention_delta: float = 1.0
    target_node: str = ""
    observed_effect: str = ""
    custom_edges: list[dict[str, Any]] | None = None
    max_depth: int = 5


class InterdisciplinaryBody(BaseModel):
    problem: str
    disciplines: list[str] | None = None


class InquiryLoopBody(BaseModel):
    action: str = "status"
    mode: str = "voice_dialogue"
    topic: str = ""
    target_partner: str = "ChatGPT"
    target_window: str = "ChatGPT"
    max_turns: int = 0
    max_rounds: int = 3
    wait_seconds: float = 4.0
    dry_run: bool = False
    reply_text: str = ""


class ScientificExperimentBody(BaseModel):
    problem: str
    null_hypothesis: str = ""
    alt_hypothesis: str = ""
    control_values: list[float] | None = None
    treatment_values: list[float] | None = None
    n_samples: int = 80
    effect_size_sim: float = 0.6
    seed: int = 42
    alpha: float = 0.05
    export_report_path: str = ""


class BusinessIntelBody(BaseModel):
    mode: str = "fraud_detection"
    amounts: list[float] = []
    file_path: str = ""
    amount_column: str = "amount"
    series: list[float] = []
    horizon_periods: int = 6
    texts: list[str] = []
    competitors: list[dict[str, Any]] = []


class SelfImproveBody(BaseModel):
    action: str = "audit_codebase"
    target_file: str = ""
    improvement_goal: str = ""
    proposal_id: str = ""
    approved: bool = False
    patch_target: str = ""
    patch_replacement: str = ""
    auto_draft_patch: bool = False
    run_tests: bool = True
    reason: str = ""
    status_filter: str = ""
    start_line: int = 1
    max_lines: int = 120


class MeetingControlBody(BaseModel):
    action: str = "status"
    chat_message: str = ""
    platform_hint: str = ""
    dry_run: bool = False
    grounding_override: dict[str, Any] | None = None


class DocumentGenerateBody(BaseModel):
    topic: str
    doc_type: str = "monografia"
    format: str = "docx"
    formats: list[str] | None = None
    citation_style: str = "auto"
    output_path: str = ""
    use_web: bool = True
    open_after: bool = False
    dry_run: bool = False
    sources_override: list[dict[str, Any]] | None = None


def _discover_local_lan_ips() -> list[str]:
    ips: list[str] = []
    seen: set[str] = set()

    def _add(ip: str) -> None:
        clean = (ip or "").strip()
        if (
            not clean
            or clean.startswith("127.")
            or clean.startswith("169.254.")
            or clean == "0.0.0.0"
            or clean in seen
        ):
            return
        seen.add(clean)
        ips.append(clean)

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            _add(str(sock.getsockname()[0]))
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass
    return ips


def _normalize_step_output(res: Any) -> dict[str, Any]:
    if isinstance(res.output, dict):
        return res.output
    return {"ok": bool(getattr(res, "ok", False)), "output": getattr(res, "output", None)}


def _extract_step_error_detail(res: Any, out: dict[str, Any]) -> str:
    err = getattr(res, "error", None)
    if err is not None and getattr(err, "message", None):
        return str(err.message)
    for key in ("reason", "error", "detail"):
        val = out.get(key)
        if val:
            return str(val)
    return str(out)


def _execute_api_tool(
    runtime: JarvisRuntime,
    *,
    task_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    require_output_ok: bool = True,
    allow_awaiting_permission: bool = False,
    raise_on_error: bool = True,
    forbidden_on_blocked: bool = False,
    mode: OperatingMode = OperatingMode.OPERATOR,
) -> dict[str, Any]:
    res, _, _ = runtime.executor.execute_step(
        task_id=task_id,
        step_id="s1",
        correlation_id="api",
        tool_name=tool_name,
        arguments=arguments,
        mode=mode,
    )
    out = _normalize_step_output(res)
    if not raise_on_error:
        return out
    if allow_awaiting_permission and out.get("awaiting_user_permission"):
        return out
    failed = (not res.ok) or (require_output_ok and not out.get("ok"))
    if failed:
        err_code = str(getattr(getattr(res, "error", None), "code", "") or "")
        is_forbidden = forbidden_on_blocked and (bool(out.get("blocked")) or err_code == "PERMISSION_DENIED")
        status_code = 403 if is_forbidden else 400
        raise HTTPException(status_code=status_code, detail=_extract_step_error_detail(res, out))
    return out


async def _execute_api_tool_async(
    runtime: JarvisRuntime,
    *,
    task_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    require_output_ok: bool = True,
    allow_awaiting_permission: bool = False,
    raise_on_error: bool = True,
    forbidden_on_blocked: bool = False,
    mode: OperatingMode = OperatingMode.OPERATOR,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _execute_api_tool,
        runtime,
        task_id=task_id,
        tool_name=tool_name,
        arguments=arguments,
        require_output_ok=require_output_ok,
        allow_awaiting_permission=allow_awaiting_permission,
        raise_on_error=raise_on_error,
        forbidden_on_blocked=forbidden_on_blocked,
        mode=mode,
    )


def _validate_proposal_status_filter(status_filter: str) -> str:
    clean = (status_filter or "").strip().lower()
    if clean not in ALLOWED_PROPOSAL_STATUS_FILTERS:
        valid_str = ", ".join(sorted(s for s in ALLOWED_PROPOSAL_STATUS_FILTERS if s))
        raise HTTPException(
            status_code=400,
            detail=f"Filtro 'status_filter' inválido: '{status_filter}'. Valores válidos: {valid_str}.",
        )
    return clean


def _validate_self_improve_body(body: SelfImproveBody) -> dict[str, Any]:
    action = (body.action or "audit_codebase").strip().lower()
    if action not in ALLOWED_SELF_IMPROVE_ACTIONS:
        valid = ", ".join(sorted(ALLOWED_SELF_IMPROVE_ACTIONS))
        raise HTTPException(
            status_code=400,
            detail=f"Acción de automejora no soportada: '{body.action}'. Acciones válidas: {valid}.",
        )
    args = body.model_dump()
    args["action"] = action

    if action == "list_proposals":
        args["status_filter"] = _validate_proposal_status_filter(body.status_filter)
    elif action == "propose_upgrade":
        if not body.target_file.strip():
            raise HTTPException(status_code=400, detail="Se requiere 'target_file' para 'propose_upgrade'.")
        if not body.improvement_goal.strip():
            raise HTTPException(status_code=400, detail="Se requiere 'improvement_goal' para 'propose_upgrade'.")
        if body.patch_replacement and not body.patch_target:
            raise HTTPException(
                status_code=400,
                detail="No se puede especificar 'patch_replacement' sin 'patch_target'.",
            )
    elif action == "read_own_source":
        if not body.target_file.strip():
            raise HTTPException(status_code=400, detail="Se requiere 'target_file' para 'read_own_source'.")
        if body.start_line < 1:
            raise HTTPException(status_code=400, detail="'start_line' debe ser >= 1.")
        if body.max_lines < 1 or body.max_lines > 250:
            raise HTTPException(status_code=400, detail="'max_lines' debe estar entre 1 y 250.")

    return args


def _build_self_improve_diagnostics(
    runtime: JarvisRuntime,
    *,
    include_checkpoint: bool = False,
) -> dict[str, Any]:
    eng = getattr(runtime, "self_improver", None)
    if eng is None:
        return {
            "ok": True,
            "enabled": False,
            "security_kernel_immutable": True,
            "total_count": 0,
            "pending_count": 0,
            "applied_count": 0,
            "rejected_count": 0,
            "rolled_back_count": 0,
            "failure_signals_count": 0,
            "status_breakdown": {},
            "latest_pending_proposal_id": None,
        }

    listing = eng.list_proposals()
    proposals = list(listing.get("proposals") or [])
    breakdown: dict[str, int] = {}
    latest_pending: str | None = None
    for prop in proposals:
        st = str(prop.get("status") or "unknown")
        breakdown[st] = breakdown.get(st, 0) + 1
        if st == "pending_approval":
            latest_pending = str(prop.get("proposal_id") or "")

    rolled_back_count = breakdown.get("rolled_back", 0) + breakdown.get(
        "rolled_back_on_verification_failure", 0
    )
    diag: dict[str, Any] = {
        "ok": True,
        "enabled": True,
        "security_kernel_immutable": True,
        "total_count": int(listing.get("total_count", len(proposals))),
        "pending_count": int(listing.get("pending_count", breakdown.get("pending_approval", 0))),
        "applied_count": int(listing.get("applied_count", breakdown.get("applied", 0))),
        "rejected_count": breakdown.get("rejected", 0),
        "rolled_back_count": rolled_back_count,
        "failure_signals_count": int(listing.get("failure_signals_count", 0)),
        "status_breakdown": breakdown,
        "latest_pending_proposal_id": latest_pending or None,
    }
    if include_checkpoint:
        diag["checkpoint"] = eng.checkpoint_status()
    return diag


def _build_health_payload(runtime: JarvisRuntime, started_at: float) -> dict[str, Any]:
    circuits = runtime.router.circuit_status()
    providers_available = [name for name, info in circuits.items() if info.get("available")]
    perc_health = runtime.perception.health_snapshot()
    si_diag = _build_self_improve_diagnostics(runtime, include_checkpoint=False)
    return {
        "status": "ok",
        "version": "4.0.0",
        "mode": runtime.session.mode.value,
        "offline_only": runtime.router.offline_only,
        "uptime_seconds": round(max(0.0, time.monotonic() - started_at), 2),
        "tools_registered": len(runtime.registry.list_specs()),
        "pending_approvals": len(runtime.approvals.list_pending()),
        "providers_available": providers_available,
        "providers_total": len(circuits),
        "perception": {
            "running": bool(perc_health.get("running")),
            "paused": bool(perc_health.get("paused")),
        },
        "voice": {
            "muted": bool(runtime.voice.gate.muted),
            "call_audio_mode": str(getattr(runtime.voice, "call_audio_mode", "auto")),
        },
        "self_improvement": {
            "enabled": si_diag["enabled"],
            "pending_proposals": si_diag["pending_count"],
            "applied_proposals": si_diag["applied_count"],
            "failure_signals": si_diag["failure_signals_count"],
            "security_kernel_immutable": True,
        },
    }


def _register_core_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any, started_at: float) -> None:
    @app.get("/v1/health", dependencies=[auth_dep])
    def health() -> dict[str, Any]:
        return _build_health_payload(runtime, started_at)

    @app.get("/v1/mobile/bridge-info", dependencies=[auth_dep])
    def mobile_bridge_info() -> dict[str, Any]:
        lan_ips = _discover_local_lan_ips()
        port = int(runtime.config.api_port)
        return {
            "ok": True,
            "hostname": socket.gethostname(),
            "lan_ips": lan_ips,
            "api_host": runtime.config.api_host,
            "api_port": port,
            "lan_enabled": runtime.config.api_host in ("0.0.0.0", "::"),
            "suggested_urls": [f"http://{ip}:{port}" for ip in lan_ips],
            "mode": runtime.session.mode.value,
        }

    @app.get("/v1/telemetry", dependencies=[auth_dep])
    def telemetry() -> dict[str, Any]:
        return runtime.run_doctor()

    @app.get("/v1/capabilities", dependencies=[auth_dep])
    def capabilities() -> dict[str, Any]:
        return {
            "tools": [s.model_dump(mode="json") for s in runtime.registry.list_specs()],
            "providers": runtime.router.circuit_status(),
            "metrics": runtime.metrics.snapshot(),
        }

    @app.post("/v1/missions", dependencies=[auth_dep])
    async def submit_mission(body: MissionSubmit) -> dict[str, Any]:
        req = UserRequest(
            text=body.text,
            source=body.source,
            mode=body.mode or runtime.session.mode,
        )
        task = await runtime.orchestrator.run_mission_async(req)
        return task.model_dump(mode="json")

    @app.post("/v1/chat/stream", dependencies=[auth_dep])
    async def stream_chat(body: MissionSubmit) -> StreamingResponse:
        text = (body.text or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="El texto del mensaje no puede estar vacío.")
        req = UserRequest(
            text=text,
            source=body.source or "chat_stream",
            mode=body.mode or runtime.session.mode,
        )

        async def _sse_generator():
            t0 = time.perf_counter()
            yield f"data: {json.dumps({'event': 'accepted', 'text': text, 'mode': req.mode.value}, ensure_ascii=False)}\n\n"
            try:
                task = await runtime.orchestrator.run_mission_async(req)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                payload = {
                    "event": "final",
                    "task_id": task.task_id,
                    "status": task.status.value,
                    "response_text": task.response_text,
                    "elapsed_ms": elapsed_ms,
                    "verified_steps": sum(1 for e in task.evidence if e.get("verified")),
                }
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            except Exception as exc:
                err_payload = {"event": "error", "error": f"{type(exc).__name__}: {str(exc)[:180]}"}
                yield f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(_sse_generator(), media_type="text/event-stream")

    @app.get("/v1/missions/{task_id}", dependencies=[auth_dep])
    def get_mission(task_id: str) -> dict[str, Any]:
        task = runtime.session.tasks.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Misión no encontrada")
        return task.model_dump(mode="json")

    @app.post("/v1/stop", dependencies=[auth_dep])
    def trigger_stop() -> dict[str, Any]:
        return runtime.orchestrator.stop_all("STOP vía API local")


def _register_governance_and_storage_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.get("/v1/approvals", dependencies=[auth_dep])
    def list_approvals() -> list[dict[str, Any]]:
        return [a.model_dump(mode="json") for a in runtime.approvals.list_pending()]

    @app.post("/v1/approvals/{approval_id}/decide", dependencies=[auth_dep])
    def decide_approval(approval_id: str, body: ApprovalDecisionBody) -> dict[str, Any]:
        grant = runtime.approvals.decide(approval_id, approve=body.approve)
        if not body.approve:
            return {"decided": "rejected", "approval_id": approval_id}
        if not grant:
            raise HTTPException(status_code=404, detail="Aprobación no encontrada o expirada")
        task = runtime.orchestrator.resume_with_approval(grant.task_id, grant.approval_id)
        return {"decided": "approved", "task": task.model_dump(mode="json") if task else None}

    @app.get("/v1/memory", dependencies=[auth_dep])
    def query_memory(q: str = "") -> list[dict[str, Any]]:
        return [m.model_dump(mode="json") for m in runtime.store.query_memory(q, limit=25)]

    @app.post("/v1/memory", dependencies=[auth_dep])
    def create_memory(body: MemoryCreateBody) -> dict[str, Any]:
        rec = MemoryRecord(layer=body.layer, key=body.key, content=body.content)
        contradictions = runtime.store.put_memory(rec)
        return {"stored": rec.model_dump(mode="json"), "contradictions": contradictions}

    @app.delete("/v1/memory/{record_id}", dependencies=[auth_dep])
    def delete_memory(record_id: str) -> dict[str, Any]:
        return {"deleted": runtime.store.delete_memory(record_id)}

    @app.get("/v1/schedules", dependencies=[auth_dep])
    def list_schedules() -> list[dict[str, Any]]:
        return runtime.scheduler.list_jobs()

    @app.post("/v1/schedules", dependencies=[auth_dep])
    def create_schedule(body: ScheduleCreateBody) -> dict[str, Any]:
        jid = runtime.scheduler.schedule_job(
            name=body.name,
            kind=body.kind,
            payload=body.payload,
            delay_seconds=body.delay_seconds,
            interval_seconds=body.interval_seconds,
        )
        return {"job_id": jid}

    @app.delete("/v1/schedules/{job_id}", dependencies=[auth_dep])
    def delete_schedule(job_id: str) -> dict[str, Any]:
        return {"deleted": runtime.scheduler.delete_job(job_id)}

    @app.get("/v1/audit", dependencies=[auth_dep])
    def recent_audit() -> list[dict[str, Any]]:
        return [e.model_dump(mode="json") for e in runtime.audit.list_recent(100)]

    @app.get("/v1/permissions", dependencies=[auth_dep])
    def get_permissions() -> dict[str, Any]:
        return runtime.persistent_permissions.snapshot()

    @app.post("/v1/permissions/resource", dependencies=[auth_dep])
    def set_resource_permission(body: ResourcePermissionBody) -> dict[str, Any]:
        resources = runtime.persistent_permissions.set_resource_permission(body.resource, body.enabled)
        if body.resource == "screen":
            runtime.capture.screen_enabled = bool(body.enabled)
        return {"resources": resources}

    @app.post("/v1/permissions/grant", dependencies=[auth_dep])
    def grant_tool_permission(body: GrantPermissionBody) -> dict[str, Any]:
        try:
            entry = runtime.persistent_permissions.grant_tool_permission(body.tool_name, ttl_minutes=body.ttl_minutes)
            return {"granted": body.tool_name, "entry": entry}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/v1/permissions/grant/{tool_name}", dependencies=[auth_dep])
    def revoke_tool_permission(tool_name: str) -> dict[str, Any]:
        return {"revoked": runtime.persistent_permissions.revoke_tool_permission(tool_name), "tool_name": tool_name}

    @app.get("/v1/conversations", dependencies=[auth_dep])
    def get_conversations(limit: int = 30, q: str = "") -> dict[str, Any]:
        safe_limit = max(1, min(200, int(limit)))
        turns = (
            runtime.store.search_conversation_turns(q, limit=safe_limit)
            if q.strip()
            else runtime.store.get_recent_conversation_turns(limit=safe_limit)
        )
        return {"turns": turns}


def _register_trading_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.get("/v1/trading/paper", dependencies=[auth_dep])
    def get_paper_portfolio() -> dict[str, Any]:
        return runtime.paper_trading.report()

    @app.post("/v1/trading/decision", dependencies=[auth_dep])
    def evaluate_trading_decision(body: TradingDecisionBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_trading_decision",
            tool_name="evaluate_investment_decision",
            arguments=body.model_dump(exclude_none=True),
            require_output_ok=False,
        )

    @app.get("/v1/trading/scan", dependencies=[auth_dep])
    def scan_trading_markets(capital_usd: float = 10000.0) -> dict[str, Any]:
        return scan_market_opportunities(capital_usd=capital_usd)

    @app.post("/v1/trading/predict", dependencies=[auth_dep])
    def predict_trading_scenarios(body: TradingPredictBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_trading_predict",
            tool_name="simulate_future_scenarios",
            arguments=body.model_dump(exclude_none=True),
            require_output_ok=False,
        )

    @app.post("/v1/trading/quant-forecast", dependencies=[auth_dep])
    def trading_quant_forecast(body: QuantForecastBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_quant_forecast",
            tool_name="forecast_market_regime_and_risk",
            arguments=body.model_dump(exclude_none=True),
        )


def _register_analysis_and_docs_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/data/analyze", dependencies=[auth_dep])
    def data_analyze(body: DatasetAnalyzeBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_data_analyze",
            tool_name="analyze_complex_dataset",
            arguments=body.model_dump(),
        )

    @app.post("/v1/research/synthesize", dependencies=[auth_dep])
    def research_synthesize(body: ScientificResearchBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_research_synth",
            tool_name="synthesize_scientific_research",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/workflows/solve-automate", dependencies=[auth_dep])
    def workflows_solve_automate(body: WorkflowAutomateBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_workflow_solve",
            tool_name="solve_and_automate_complex_workflow",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/science/experiment", dependencies=[auth_dep])
    def science_experiment(body: ScientificExperimentBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_sci_exp",
            tool_name="run_scientific_experiment_cycle",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/business/intel", dependencies=[auth_dep])
    def business_intel(body: BusinessIntelBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_bi_intel",
            tool_name="run_business_and_fraud_intel",
            arguments=body.model_dump(),
        )

    @app.post("/v1/documents/generate", dependencies=[auth_dep])
    async def generate_document_endpoint(body: DocumentGenerateBody) -> dict[str, Any]:
        return await _execute_api_tool_async(
            runtime,
            task_id="api_generate_document",
            tool_name="generate_document",
            arguments=body.model_dump(exclude_none=True),
        )


def _register_learning_and_hermes_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.get("/v1/integrations", dependencies=[auth_dep])
    def get_integrations() -> list[dict[str, Any]]:
        return runtime.integrations.list_status()

    @app.get("/v1/learning", dependencies=[auth_dep])
    def recall_learning(q: str = "", category: str | None = None, top_k: int = 8) -> dict[str, Any]:
        return runtime.learning.recall(q, category=category, top_k=max(1, min(100, int(top_k))))

    @app.post("/v1/learning", dependencies=[auth_dep])
    def capture_learning(body: LearnBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_learning",
            tool_name="learn_knowledge",
            arguments=body.model_dump(),
            require_output_ok=False,
        )

    @app.post("/v1/learning/adapt-rl", dependencies=[auth_dep])
    def learning_adapt_rl(body: AdaptiveRLBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_adapt_rl",
            tool_name="adapt_from_feedback_and_rl",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.get("/v1/hermes/skills", dependencies=[auth_dep])
    def list_hermes_skills() -> dict[str, Any]:
        return {"skills": runtime.hermes.list_skills()}

    @app.post("/v1/hermes/skills", dependencies=[auth_dep])
    def manage_hermes_skill(body: SkillManageBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_hermes_skill",
            tool_name="skill_manage",
            arguments=body.model_dump(),
        )

    @app.get("/v1/hermes/profile", dependencies=[auth_dep])
    def get_hermes_profile() -> dict[str, Any]:
        return runtime.hermes.profile.snapshot()

    @app.post("/v1/hermes/profile", dependencies=[auth_dep])
    def update_hermes_profile(body: ProfileUpdateBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_hermes_profile",
            tool_name="user_profile_model",
            arguments=body.model_dump(),
        )

    @app.get("/v1/hermes/sessions", dependencies=[auth_dep])
    def search_hermes_sessions(q: str = "", limit: int = 8) -> dict[str, Any]:
        return runtime.hermes.search_sessions(q, limit=max(1, min(100, int(limit))))


def _register_meeting_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/meetings/join", dependencies=[auth_dep])
    def join_meeting(body: MeetingJoinBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_meeting_join",
            tool_name="join_video_meeting",
            arguments=body.model_dump(exclude_none=True),
            require_output_ok=False,
        )

    @app.post("/v1/meetings/control", dependencies=[auth_dep])
    def control_meeting(body: MeetingControlBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_meeting_ctrl",
            tool_name="control_video_meeting",
            arguments=body.model_dump(exclude_none=True),
            require_output_ok=False,
        )

    @app.post("/v1/meetings/agent-account", dependencies=[auth_dep])
    def setup_agent_meeting_account(body: AgentMeetAccountBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_meeting_agent_account",
            tool_name="setup_agent_meeting_account",
            arguments=body.model_dump(),
            require_output_ok=False,
        )

    @app.get("/v1/meetings/participant-status", dependencies=[auth_dep])
    def get_meeting_participant_status() -> dict[str, Any]:
        return runtime.meet_participant.status()


def _register_intelligence_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/intelligence/reason", dependencies=[auth_dep])
    def intelligence_reason(body: DeepReasonBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_deep_reason",
            tool_name="deep_reason_world_model",
            arguments=body.model_dump(),
        )

    @app.post("/v1/intelligence/deep-learn", dependencies=[auth_dep])
    def intelligence_deep_learn(body: DeepLearnBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_deep_learn",
            tool_name="deep_self_learn",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/intelligence/autonomous-learn", dependencies=[auth_dep])
    def intelligence_autonomous_learn(body: AutonomousLearnBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_autonomous_learn",
            tool_name="autonomous_web_self_learn",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/intelligence/evolve", dependencies=[auth_dep])
    def intelligence_evolve(body: EvolveCapabilityBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_evolve_capability",
            tool_name="evolve_new_capability",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.get("/v1/intelligence/evolved", dependencies=[auth_dep])
    def intelligence_list_evolved() -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_list_evolved",
            tool_name="evolve_new_capability",
            arguments={"action": "list"},
            raise_on_error=False,
        )

    @app.get("/v1/intelligence/inquiry/status", dependencies=[auth_dep])
    def intelligence_inquiry_status() -> dict[str, Any]:
        eng = getattr(runtime, "inquiry_engine", None)
        if eng is None:
            return {"ok": True, "active": False, "mode": "none"}
        return eng.status()

    @app.post("/v1/intelligence/inquiry", dependencies=[auth_dep])
    def intelligence_inquiry(body: InquiryLoopBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_inquiry_loop",
            tool_name="autonomous_inquiry_loop",
            arguments=body.model_dump(),
        )


def _register_cognition_and_adaptation_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/intelligence/neuro-symbolic", dependencies=[auth_dep])
    def intelligence_neuro_symbolic(body: NeuroSymbolicBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_neuro_symbolic",
            tool_name="neuro_symbolic_reason_and_verify",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/intelligence/causal-do", dependencies=[auth_dep])
    def intelligence_causal_do(body: CausalDoBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_causal_do",
            tool_name="causal_do_intervention_and_root_cause",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/intelligence/interdisciplinary", dependencies=[auth_dep])
    def intelligence_interdisciplinary(body: InterdisciplinaryBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_interdisciplinary",
            tool_name="interdisciplinary_problem_synthesis",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/memory/lifecycle", dependencies=[auth_dep])
    def memory_lifecycle(body: MemoryLifecycleBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_mem_lifecycle",
            tool_name="manage_memory_lifecycle",
            arguments=body.model_dump(),
        )

    @app.post("/v1/cognition/audit", dependencies=[auth_dep])
    def cognition_audit(body: CognitionAuditBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_cognition_audit",
            tool_name="metacognitive_audit_response",
            arguments=body.model_dump(exclude_none=True),
        )

    @app.post("/v1/cognition/simulate", dependencies=[auth_dep])
    def cognition_simulate(body: CognitionSimulateBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_cognition_simulate",
            tool_name="simulate_action_scenario",
            arguments=body.model_dump(),
        )

    @app.post("/v1/cognition/meta-decide", dependencies=[auth_dep])
    async def cognition_meta_decide(body: CognitionMetaDecideBody) -> dict[str, Any]:
        return await _execute_api_tool_async(
            runtime,
            task_id="api_cognition_meta_decide",
            tool_name="reflective_meta_evaluate_and_decide",
            arguments=body.model_dump(exclude_none=True),
        )


def _register_adaptation_and_resilience_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/adaptation/observe", dependencies=[auth_dep])
    def adaptation_observe(body: AdaptationObserveBody) -> dict[str, Any]:
        out = runtime.realtime_adapter.observe_interaction(
            body.text,
            channel=body.channel,
            domain=body.domain,
            active_strategy=body.active_strategy,
            context=body.context,
        )
        if not out.get("ok"):
            status_code = 429 if out.get("rate_limited") else 400
            raise HTTPException(status_code=status_code, detail=out.get("error") or "Error al observar interacción")
        return out

    @app.get("/v1/adaptation/status", dependencies=[auth_dep])
    def adaptation_status() -> dict[str, Any]:
        return runtime.realtime_adapter.status()

    @app.post("/v1/resilience/inspect", dependencies=[auth_dep])
    def resilience_inspect(body: ResilienceInspectBody) -> dict[str, Any]:
        insp = (
            runtime.realtime_adapter.resilience.inspect_input(body.text, source=body.source)
            if body.text.strip()
            else None
        )
        return {
            "ok": True,
            "inspection": insp,
            "snapshot": runtime.realtime_adapter.resilience.snapshot(),
        }


def _register_self_improve_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/system/self-improve", dependencies=[auth_dep])
    def system_self_improve(body: SelfImproveBody) -> dict[str, Any]:
        args = _validate_self_improve_body(body)
        return _execute_api_tool(
            runtime,
            task_id="api_self_improve",
            tool_name="supervised_self_improve",
            arguments=args,
            allow_awaiting_permission=True,
            forbidden_on_blocked=True,
        )

    @app.get("/v1/system/self-improve/proposals", dependencies=[auth_dep])
    def system_self_improve_proposals(status_filter: str = "") -> dict[str, Any]:
        clean_filter = _validate_proposal_status_filter(status_filter)
        out = _execute_api_tool(
            runtime,
            task_id="api_self_improve_list",
            tool_name="supervised_self_improve",
            arguments={"action": "list_proposals", "status_filter": clean_filter},
            raise_on_error=False,
        )
        diag = _build_self_improve_diagnostics(runtime, include_checkpoint=False)
        out["status_filter"] = clean_filter
        out["status_breakdown"] = diag["status_breakdown"]
        out["latest_pending_proposal_id"] = diag["latest_pending_proposal_id"]
        return out

    @app.get("/v1/system/self-improve/proposals/{proposal_id}", dependencies=[auth_dep])
    def system_self_improve_proposal_detail(proposal_id: str) -> dict[str, Any]:
        pid = (proposal_id or "").strip()
        if not pid:
            raise HTTPException(status_code=400, detail="Se requiere un 'proposal_id' válido.")
        out = _execute_api_tool(
            runtime,
            task_id="api_self_improve_detail",
            tool_name="supervised_self_improve",
            arguments={"action": "list_proposals", "status_filter": ""},
            raise_on_error=False,
        )
        for item in reversed(list(out.get("proposals") or [])):
            if str(item.get("proposal_id") or "") == pid:
                return {"ok": True, "proposal": item, "security_kernel_immutable": True}
        eng = getattr(runtime, "self_improver", None)
        if eng is not None:
            for item in reversed(list(getattr(eng, "proposals", []) or [])):
                if str(item.get("proposal_id") or "") == pid:
                    return {"ok": True, "proposal": item, "security_kernel_immutable": True}
        raise HTTPException(status_code=404, detail=f"Propuesta de automejora '{pid}' no encontrada.")

    @app.get("/v1/system/self-improve/status", dependencies=[auth_dep])
    def system_self_improve_status() -> dict[str, Any]:
        return _build_self_improve_diagnostics(runtime, include_checkpoint=True)

    @app.get("/v1/system/architecture", dependencies=[auth_dep])
    def system_architecture() -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_architecture_map",
            tool_name="supervised_self_improve",
            arguments={"action": "inspect_architecture_map"},
            raise_on_error=False,
        )


def _register_system_and_perception_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.get("/v1/system/cognitive-maturity", dependencies=[auth_dep])
    def system_cognitive_maturity() -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_cog_eval",
            tool_name="evaluate_cognitive_maturity",
            arguments={},
            raise_on_error=False,
        )

    @app.get("/v1/system/governor", dependencies=[auth_dep])
    def system_governor() -> dict[str, Any]:
        return runtime.governor.snapshot()

    @app.get("/v1/agents/roles", dependencies=[auth_dep])
    def agents_roles() -> dict[str, Any]:
        return {"count": len(runtime.supervisor.specialists), "roles": runtime.supervisor.list_roles()}

    @app.get("/v1/perception/context", dependencies=[auth_dep])
    def perception_context(
        refresh_vision: bool = False,
        with_ocr: bool = False,
        include_tabs: bool = False,
    ) -> dict[str, Any]:
        return runtime.perception.get_live_context(
            refresh_vision=refresh_vision,
            with_ocr=with_ocr,
            include_tabs=include_tabs,
        )

    @app.get("/v1/perception/health", dependencies=[auth_dep])
    def perception_health() -> dict[str, Any]:
        return runtime.perception.health_snapshot()

    @app.post("/v1/perception/pause", dependencies=[auth_dep])
    def perception_pause() -> dict[str, Any]:
        return runtime.perception.pause()

    @app.post("/v1/perception/resume", dependencies=[auth_dep])
    def perception_resume() -> dict[str, Any]:
        return runtime.perception.resume()

    @app.get("/v1/system/inventory", dependencies=[auth_dep])
    def system_inventory(include_software: bool = True) -> dict[str, Any]:
        return runtime.perception.telemetry_service.collect_full_inventory(include_software=include_software)

    @app.get("/v1/android/status", dependencies=[auth_dep])
    def android_status() -> dict[str, Any]:
        return runtime.perception.android_adapter.get_device_context()

    @app.get("/v1/system/async-metrics", dependencies=[auth_dep])
    async def system_async_metrics() -> dict[str, Any]:
        return {
            "ok": True,
            "async_performance": runtime.voice.async_profiler.snapshot(),
            "active_asyncio_tasks": len(asyncio.all_tasks()),
        }


def _register_voice_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.get("/v1/voice/telemetry", dependencies=[auth_dep])
    def voice_telemetry() -> dict[str, Any]:
        return runtime.voice.status()

    @app.post("/v1/voice/config", dependencies=[auth_dep])
    def voice_config_update(body: VoiceConfigUpdateBody) -> dict[str, Any]:
        if body.voice_name.strip():
            if runtime.live_voice is not None and hasattr(runtime.live_voice, "switch_voice"):
                runtime.live_voice.switch_voice(body.voice_name.strip())
            else:
                runtime.voice.set_voice_name(body.voice_name.strip())
        if body.fallback_voice_name.strip() and hasattr(runtime.voice, "set_fallback_voice"):
            runtime.voice.set_fallback_voice(body.fallback_voice_name.strip())
        if body.turn_sensitivity.strip():
            runtime.voice.set_turn_sensitivity(body.turn_sensitivity.strip())
        if body.call_audio_mode.strip() and hasattr(runtime.voice, "set_call_audio_mode"):
            runtime.voice.set_call_audio_mode(body.call_audio_mode.strip())
            if runtime.live_voice is not None:
                runtime.live_voice._sync_loopback_state(force=True)
        if body.mood.strip():
            runtime.voice.set_mood(body.mood.strip())
            ra = getattr(runtime, "realtime_adapter", None)
            if ra is not None and hasattr(ra, "set_user_locked_mood"):
                ra.set_user_locked_mood(True)
        return {"ok": True, "voice": runtime.voice.status()}

    @app.post("/v1/voice/pronunciation", dependencies=[auth_dep])
    def voice_pronunciation(body: PronunciationBody) -> dict[str, Any]:
        act = (body.action or "list").strip().lower()
        if act == "set":
            try:
                entries = runtime.voice.pronunciation.set_entry(body.term, body.spoken)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"ok": True, "action": "set", "entries": entries}
        if act == "remove":
            removed = runtime.voice.pronunciation.remove_entry(body.term)
            return {
                "ok": True,
                "action": "remove",
                "removed": removed,
                "entries": runtime.voice.pronunciation.list_entries(),
            }
        if act == "apply":
            return {"ok": True, "action": "apply", "spoken_text": runtime.voice.pronunciation.apply(body.term)}
        return {"ok": True, "action": "list", "entries": runtime.voice.pronunciation.list_entries()}


def _validate_google_flow_control_body(body: GoogleFlowControlBody) -> dict[str, Any]:
    action = (body.action or "").strip().lower()
    if action not in ALLOWED_GOOGLE_FLOW_CONTROL_ACTIONS:
        valid = ", ".join(sorted(ALLOWED_GOOGLE_FLOW_CONTROL_ACTIONS))
        raise HTTPException(
            status_code=400,
            detail=f"Acción de Google Flow no soportada: '{body.action}'. Acciones válidas: {valid}.",
        )
    if body.max_shots is not None and body.max_shots < 1:
        raise HTTPException(status_code=400, detail="'max_shots' debe ser >= 1.")

    args: dict[str, Any] = {
        "action": action,
        "project": (body.project or "").strip(),
    }
    if action == "edit_shot":
        if body.shot_number is not None and body.shot_number < 1:
            raise HTTPException(status_code=400, detail="'shot_number' debe ser >= 1.")
        if not (body.new_direction or "").strip() and not (body.new_flow_mode or "").strip():
            raise HTTPException(
                status_code=400,
                detail="Se requiere 'new_direction' o 'new_flow_mode' para 'edit_shot'.",
            )
        args["shot_number"] = int(body.shot_number or 1)
        args["new_direction"] = (body.new_direction or "").strip()
        args["new_flow_mode"] = (body.new_flow_mode or "").strip()
    elif action == "resume":
        if body.max_shots is not None:
            args["max_shots"] = int(body.max_shots)
        if (body.profile_hint or "").strip():
            args["profile_hint"] = body.profile_hint.strip()
        args["auto_export"] = bool(body.auto_export)
        args["dry_run"] = bool(body.dry_run)
        args["run_in_background"] = bool(body.run_in_background)
    return args


def _register_google_flow_routes(app: FastAPI, runtime: JarvisRuntime, auth_dep: Any) -> None:
    @app.post("/v1/studio/google-flow/produce", dependencies=[auth_dep])
    def studio_google_flow_produce(body: GoogleFlowProduceBody) -> dict[str, Any]:
        is_anime = (body.kind or "").strip().lower() == "anime"
        tool_name = "produce_anime_video_google_flow" if is_anime else "produce_cinema_film_google_flow"
        args: dict[str, Any] = {
            "topic": body.topic,
            "duration_seconds": body.duration_seconds,
            "clip_seconds": body.clip_seconds,
            "style": body.style,
            "aspect_ratio": body.aspect_ratio,
            "mode": body.mode,
            "character_notes": body.character_notes,
            "audio_language": body.audio_language,
            "dry_run": body.dry_run,
            "run_in_background": body.run_in_background,
        }
        if not is_anime:
            args["transition_style"] = body.transition_style
        return _execute_api_tool(
            runtime,
            task_id="api_google_flow_produce",
            tool_name=tool_name,
            arguments=args,
        )

    @app.post("/v1/studio/google-flow/audit-continuity", dependencies=[auth_dep])
    def studio_google_flow_audit_continuity(body: GoogleFlowAuditBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_google_flow_audit",
            tool_name="google_flow_project_control",
            arguments={"action": "audit_continuity", "project": body.project.strip()},
        )

    @app.post("/v1/studio/google-flow/repair-continuity", dependencies=[auth_dep])
    def studio_google_flow_repair_continuity(body: GoogleFlowAuditBody) -> dict[str, Any]:
        return _execute_api_tool(
            runtime,
            task_id="api_google_flow_repair",
            tool_name="google_flow_project_control",
            arguments={"action": "repair_continuity", "project": body.project.strip()},
        )

    @app.post("/v1/studio/google-flow/control", dependencies=[auth_dep])
    def studio_google_flow_control(body: GoogleFlowControlBody) -> dict[str, Any]:
        args = _validate_google_flow_control_body(body)
        return _execute_api_tool(
            runtime,
            task_id="api_google_flow_control",
            tool_name="google_flow_project_control",
            arguments=args,
        )

    @app.get("/v1/studio/google-flow/projects", dependencies=[auth_dep])
    def studio_google_flow_projects() -> dict[str, Any]:
        return runtime.google_flow_manager.list_projects()


def create_api_app(runtime: JarvisRuntime) -> FastAPI:
    app = FastAPI(title="NOVA v4.0 Local Control API", version="4.0.0")
    auth_dep = make_auth_dependency(runtime.api_token)
    started_at = time.monotonic()

    _register_core_routes(app, runtime, auth_dep, started_at)
    _register_governance_and_storage_routes(app, runtime, auth_dep)
    _register_trading_routes(app, runtime, auth_dep)
    _register_analysis_and_docs_routes(app, runtime, auth_dep)
    _register_learning_and_hermes_routes(app, runtime, auth_dep)
    _register_meeting_routes(app, runtime, auth_dep)
    _register_intelligence_routes(app, runtime, auth_dep)
    _register_cognition_and_adaptation_routes(app, runtime, auth_dep)
    _register_adaptation_and_resilience_routes(app, runtime, auth_dep)
    _register_self_improve_routes(app, runtime, auth_dep)
    _register_system_and_perception_routes(app, runtime, auth_dep)
    _register_voice_routes(app, runtime, auth_dep)
    _register_google_flow_routes(app, runtime, auth_dep)

    return app
