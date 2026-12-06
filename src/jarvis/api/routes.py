from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from jarvis.api.authentication import make_auth_dependency
from jarvis.app import JarvisRuntime
from jarvis.core.contracts import MemoryRecord, OperatingMode, UserRequest
from jarvis.tools.trading import scan_market_opportunities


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
    participant_name: str = "JARVIS"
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


class MeetingControlBody(BaseModel):
    action: str = "status"
    chat_message: str = ""
    platform_hint: str = ""
    dry_run: bool = False
    grounding_override: dict[str, Any] | None = None


def create_api_app(runtime: JarvisRuntime) -> FastAPI:
    app = FastAPI(title="JARVIS v2.1 Local Control API", version="2.1.0")
    auth_dep = make_auth_dependency(runtime.api_token)

    @app.get("/v1/health", dependencies=[auth_dep])
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "mode": runtime.session.mode.value,
            "offline_only": runtime.router.offline_only,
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
    def submit_mission(body: MissionSubmit) -> dict[str, Any]:
        req = UserRequest(
            text=body.text,
            source=body.source,
            mode=body.mode or runtime.session.mode,
        )
        task = runtime.orchestrator.run_mission(req)
        return task.model_dump(mode="json")

    @app.get("/v1/missions/{task_id}", dependencies=[auth_dep])
    def get_mission(task_id: str) -> dict[str, Any]:
        t = runtime.session.tasks.get(task_id)
        if not t:
            raise HTTPException(status_code=404, detail="Misión no encontrada")
        return t.model_dump(mode="json")

    @app.post("/v1/stop", dependencies=[auth_dep])
    def trigger_stop() -> dict[str, Any]:
        return runtime.orchestrator.stop_all("STOP vía API local")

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

    @app.get("/v1/trading/paper", dependencies=[auth_dep])
    def get_paper_portfolio() -> dict[str, Any]:
        return runtime.paper_trading.report()

    @app.post("/v1/trading/decision", dependencies=[auth_dep])
    def evaluate_trading_decision(body: TradingDecisionBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_trading_decision",
            step_id="s1",
            correlation_id="api",
            tool_name="evaluate_investment_decision",
            arguments=body.model_dump(exclude_none=True),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.error.message if res.error else str(out))
        return out

    @app.get("/v1/trading/scan", dependencies=[auth_dep])
    def scan_trading_markets(capital_usd: float = 10000.0) -> dict[str, Any]:
        return scan_market_opportunities(capital_usd=capital_usd)

    @app.post("/v1/trading/predict", dependencies=[auth_dep])
    def predict_trading_scenarios(body: TradingPredictBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_trading_predict",
            step_id="s1",
            correlation_id="api",
            tool_name="simulate_future_scenarios",
            arguments=body.model_dump(exclude_none=True),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.error.message if res.error else str(out))
        return out

    @app.get("/v1/integrations", dependencies=[auth_dep])
    def get_integrations() -> list[dict[str, Any]]:
        return runtime.integrations.list_status()

    @app.get("/v1/learning", dependencies=[auth_dep])
    def recall_learning(q: str = "", category: str | None = None, top_k: int = 8) -> dict[str, Any]:
        return runtime.learning.recall(q, category=category, top_k=top_k)

    @app.post("/v1/learning", dependencies=[auth_dep])
    def capture_learning(body: LearnBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_learning",
            step_id="s1",
            correlation_id="api",
            tool_name="learn_knowledge",
            arguments=body.model_dump(),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.error.message if res.error else str(out))
        return out

    @app.get("/v1/hermes/skills", dependencies=[auth_dep])
    def list_hermes_skills() -> dict[str, Any]:
        return {"skills": runtime.hermes.list_skills()}

    @app.post("/v1/hermes/skills", dependencies=[auth_dep])
    def manage_hermes_skill(body: SkillManageBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_hermes_skill",
            step_id="s1",
            correlation_id="api",
            tool_name="skill_manage",
            arguments=body.model_dump(),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok or not out.get("ok"):
            raise HTTPException(status_code=400, detail=(res.error.message if res.error else str(out.get("error") or out)))
        return out

    @app.get("/v1/hermes/profile", dependencies=[auth_dep])
    def get_hermes_profile() -> dict[str, Any]:
        return runtime.hermes.profile.snapshot()

    @app.post("/v1/hermes/profile", dependencies=[auth_dep])
    def update_hermes_profile(body: ProfileUpdateBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_hermes_profile",
            step_id="s1",
            correlation_id="api",
            tool_name="user_profile_model",
            arguments=body.model_dump(),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok or not out.get("ok"):
            raise HTTPException(status_code=400, detail=(res.error.message if res.error else str(out.get("error") or out)))
        return out

    @app.get("/v1/hermes/sessions", dependencies=[auth_dep])
    def search_hermes_sessions(q: str = "", limit: int = 8) -> dict[str, Any]:
        return runtime.hermes.search_sessions(q, limit=limit)

    @app.post("/v1/meetings/join", dependencies=[auth_dep])
    def join_meeting(body: MeetingJoinBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_meeting_join",
            step_id="s1",
            correlation_id="api",
            tool_name="join_video_meeting",
            arguments=body.model_dump(exclude_none=True),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.error.message if res.error else str(out))
        return out

    @app.post("/v1/meetings/control", dependencies=[auth_dep])
    def control_meeting(body: MeetingControlBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_meeting_ctrl",
            step_id="s1",
            correlation_id="api",
            tool_name="control_video_meeting",
            arguments=body.model_dump(exclude_none=True),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.error.message if res.error else str(out))
        return out

    @app.post("/v1/meetings/agent-account", dependencies=[auth_dep])
    def setup_agent_meeting_account(body: AgentMeetAccountBody) -> dict[str, Any]:
        res, _, _ = runtime.executor.execute_step(
            task_id="api_meeting_agent_account",
            step_id="s1",
            correlation_id="api",
            tool_name="setup_agent_meeting_account",
            arguments=body.model_dump(),
            mode=OperatingMode.OPERATOR,
        )
        out = res.output if isinstance(res.output, dict) else {"ok": res.ok, "output": res.output}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.error.message if res.error else str(out))
        return out

    @app.get("/v1/meetings/participant-status", dependencies=[auth_dep])
    def get_meeting_participant_status() -> dict[str, Any]:
        return runtime.meet_participant.status()

    @app.get("/v1/conversations", dependencies=[auth_dep])
    def get_conversations(limit: int = 30, q: str = "") -> dict[str, Any]:
        turns = (
            runtime.store.search_conversation_turns(q, limit=limit)
            if q.strip()
            else runtime.store.get_recent_conversation_turns(limit=limit)
        )
        return {"turns": turns}

    return app
