from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from jarvis.api.authentication import make_auth_dependency
from jarvis.app import JarvisRuntime
from jarvis.core.contracts import MemoryRecord, OperatingMode, UserRequest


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


def create_api_app(runtime: JarvisRuntime) -> FastAPI:
    app = FastAPI(title="JARVIS v2.0 Local Control API", version="2.0.0")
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

    return app
