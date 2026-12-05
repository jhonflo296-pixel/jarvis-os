from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def canonical_params_sha256(params: dict[str, Any]) -> str:
    serialized = json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class OperatingMode(str, Enum):
    CONVERSATION = "conversation"
    COPILOT = "copilot"
    OPERATOR = "operator"
    ROUTINE = "routine"


class RiskLevel(str, Enum):
    R0 = "R0"  # Lectura no sensible autorizada
    R1 = "R1"  # Cambio reversible en espacio autorizado
    R2 = "R2"  # Efecto externo, borrado o alto impacto -> aprobacion humana obligatoria
    R3 = "R3"  # Fuera de alcance o evasion de seguridad -> denegacion determinista


class DataSensitivity(str, Enum):
    PUBLIC = "public"
    WORKSPACE = "workspace"
    PRIVATE = "private"


class TaskStatus(str, Enum):
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class JarvisError(BaseModel):
    schema_version: str = "2.0"
    code: str
    message: str
    recoverable: bool = False
    context: dict[str, Any] = Field(default_factory=dict)


class UserRequest(BaseModel):
    schema_version: str = "2.0"
    request_id: str = Field(default_factory=lambda: new_id("req"))
    correlation_id: str = Field(default_factory=lambda: new_id("corr"))
    source: str = "cli"
    scope: str = "workspace"
    text: str
    language: str = "es"
    mode: OperatingMode = OperatingMode.OPERATOR
    sensitivity: DataSensitivity = DataSensitivity.WORKSPACE
    project_id: str | None = None
    deadline_seconds: float = 30.0
    created_at: datetime = Field(default_factory=utc_now)


class Intent(BaseModel):
    schema_version: str = "2.0"
    name: str
    goal: str
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)
    requires_tools: bool = True
    sensitivity: DataSensitivity = DataSensitivity.WORKSPACE
    entities: dict[str, Any] = Field(default_factory=dict)


class PlanStep(BaseModel):
    schema_version: str = "2.0"
    step_id: str = Field(default_factory=lambda: new_id("step"))
    title: str
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)
    preconditions: list[str] = Field(default_factory=list)
    expected_outcome: str = ""
    idempotent: bool = True
    idempotency_key: str = Field(default_factory=lambda: new_id("idem"))
    resource_key: str | None = None
    timeout_s: float = 20.0
    status: TaskStatus = TaskStatus.QUEUED


class Plan(BaseModel):
    schema_version: str = "2.0"
    plan_id: str = Field(default_factory=lambda: new_id("plan"))
    task_id: str
    goal: str
    steps: list[PlanStep] = Field(default_factory=list)
    max_actions: int = 12
    max_retries: int = 2
    max_tokens: int = 8192
    max_cost_usd: float = 0.25
    created_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_acyclic_dag(self) -> Plan:
        step_ids = {s.step_id for s in self.steps}
        adj: dict[str, list[str]] = {s.step_id: [] for s in self.steps}
        for s in self.steps:
            for dep in s.depends_on:
                if dep not in step_ids:
                    raise ValueError(f"Dependencia desconocida en DAG: {dep}")
                adj[dep].append(s.step_id)

        state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

        def dfs(node: str) -> None:
            st = state.get(node, 0)
            if st == 1:
                raise ValueError(f"Ciclo detectado en el plan DAG alrededor de {node}")
            if st == 2:
                return
            state[node] = 1
            for nxt in adj[node]:
                dfs(nxt)
            state[node] = 2

        for sid in step_ids:
            if state.get(sid, 0) == 0:
                dfs(sid)
        return self


class ToolSpec(BaseModel):
    schema_version: str = "2.0"
    name: str
    description: str
    risk_level: RiskLevel
    required_permissions: list[str] = Field(default_factory=list)
    side_effects: list[str] = Field(default_factory=list)
    reversible: bool = False
    timeout_s: float = 20.0
    verification_strategy: str = "none"
    rollback_strategy: str | None = None
    parameters_schema: dict[str, Any] = Field(default_factory=dict)


class ToolRequest(BaseModel):
    schema_version: str = "2.0"
    request_id: str = Field(default_factory=lambda: new_id("tr"))
    task_id: str
    step_id: str
    correlation_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    mode: OperatingMode = OperatingMode.OPERATOR
    approval_id: str | None = None
    requested_at: datetime = Field(default_factory=utc_now)


class ApprovalRequest(BaseModel):
    schema_version: str = "2.0"
    approval_id: str = Field(default_factory=lambda: new_id("apr"))
    task_id: str
    step_id: str
    tool_name: str
    risk_level: RiskLevel
    arguments_preview: dict[str, Any] = Field(default_factory=dict)
    params_sha256: str
    reason: str
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    status: str = "pending"  # pending | approved | rejected | expired


class ApprovalGrant(BaseModel):
    schema_version: str = "2.0"
    approval_id: str
    task_id: str
    tool_name: str
    params_sha256: str
    granted_by: str = "user"
    granted_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    used: bool = False


class PermissionDecision(BaseModel):
    schema_version: str = "2.0"
    allowed: bool
    requires_approval: bool = False
    risk_level: RiskLevel
    reason: str
    approval_request: ApprovalRequest | None = None


class VerificationResult(BaseModel):
    schema_version: str = "2.0"
    verified: bool
    strategy: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    message: str = ""
    checked_at: datetime = Field(default_factory=utc_now)


class ToolResult(BaseModel):
    schema_version: str = "2.0"
    request_id: str
    tool_name: str
    ok: bool
    output: Any = None
    untrusted: bool = False
    verified: bool = False
    verification: VerificationResult | None = None
    error: JarvisError | None = None
    duration_ms: float = 0.0


class TaskState(BaseModel):
    schema_version: str = "2.0"
    task_id: str = Field(default_factory=lambda: new_id("task"))
    correlation_id: str
    source: str
    scope: str
    goal: str
    mode: OperatingMode = OperatingMode.OPERATOR
    status: TaskStatus = TaskStatus.QUEUED
    plan: Plan | None = None
    completed_steps: list[str] = Field(default_factory=list)
    step_results: dict[str, Any] = Field(default_factory=dict)
    pending_approval: ApprovalRequest | None = None
    response_text: str = ""
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    error: JarvisError | None = None
    cancelled: bool = False
    deadline_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class WorldFact(BaseModel):
    schema_version: str = "2.0"
    key: str
    value: Any
    source: str
    observed_at: datetime = Field(default_factory=utc_now)
    ttl_seconds: float = 30.0
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    is_hypothesis: bool = False


class MemoryRecord(BaseModel):
    schema_version: str = "2.0"
    record_id: str = Field(default_factory=lambda: new_id("mem"))
    layer: str = "semantic"  # working | conversational | episodic | semantic | procedural | project
    key: str
    content: str
    source: str = "user"
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    is_fact: bool = True
    project_id: str | None = None
    acl: str = "owner"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime | None = None


class AuditEvent(BaseModel):
    schema_version: str = "2.0"
    event_id: str = Field(default_factory=lambda: new_id("aud"))
    timestamp: datetime = Field(default_factory=utc_now)
    correlation_id: str = ""
    task_id: str = ""
    category: str
    action: str
    risk_level: RiskLevel = RiskLevel.R0
    decision: str = "info"
    actor: str = "system"
    details: dict[str, Any] = Field(default_factory=dict)
