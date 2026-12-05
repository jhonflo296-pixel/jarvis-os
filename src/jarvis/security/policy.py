from __future__ import annotations

from datetime import datetime, timezone

from jarvis.core.contracts import (
    ApprovalGrant,
    OperatingMode,
    PermissionDecision,
    RiskLevel,
    ToolRequest,
    ToolSpec,
    canonical_params_sha256,
)
from jarvis.security.approvals import ApprovalManager
from jarvis.security.sandbox import PathSandbox, SandboxViolation


class DeterministicPolicyEngine:
    """
    Deny-by-default deterministic authorization gate independent of LLM reasoning.
    Evaluates: OperatingMode, RiskLevel, PathSandbox, ProtectedProcesses, and single-use ApprovalGrants.
    """

    def __init__(
        self,
        *,
        sandbox: PathSandbox,
        approvals: ApprovalManager,
        protected_processes: set[str] | None = None,
        risk_overrides: dict[str, RiskLevel] | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.approvals = approvals
        self.protected_processes = {p.lower() for p in (protected_processes or set())}
        self.risk_overrides = risk_overrides or {}

    def effective_risk(self, spec: ToolSpec, request: ToolRequest) -> RiskLevel:
        risk = self.risk_overrides.get(spec.name, spec.risk_level)

        # Path check on any path-bearing argument
        for key in ("path", "target_path", "repo_path", "file_path", "directory"):
            val = request.arguments.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    self.sandbox.validate(val)
                except SandboxViolation:
                    return RiskLevel.R3

        # Critical Windows system process termination is always R3
        if spec.name in ("terminate_process", "terminate_own_or_approved_process"):
            pname = str(request.arguments.get("process_name") or "").strip().lower()
            if pname in self.protected_processes:
                return RiskLevel.R3

        return risk

    def _validate_grant(self, request: ToolRequest, grant: ApprovalGrant | None) -> tuple[bool, str]:
        if grant is None:
            return False, "Se requiere aprobación humana explícita vinculada a esta tarea y parámetros."
        if grant.used:
            return False, "Aprobación ya consumida (replay bloqueado)."
        if datetime.now(timezone.utc) > grant.expires_at:
            return False, "La aprobación ha expirado."
        if grant.task_id != request.task_id or grant.tool_name != request.tool_name:
            return False, "La aprobación pertenece a otra tarea o herramienta."
        req_hash = canonical_params_sha256(request.arguments)
        if grant.params_sha256 != req_hash:
            return False, "Los parámetros difieren del hash criptográfico aprobado."
        return True, "Aprobación criptográfica verificada."

    def evaluate(
        self,
        spec: ToolSpec,
        request: ToolRequest,
        grant: ApprovalGrant | None = None,
    ) -> PermissionDecision:
        risk = self.effective_risk(spec, request)

        if risk == RiskLevel.R3:
            return PermissionDecision(
                allowed=False,
                requires_approval=False,
                risk_level=RiskLevel.R3,
                reason="Acción denegada deterministamente (R3: fuera de alcance o riesgo crítico del sistema).",
            )

        if risk == RiskLevel.R0:
            return PermissionDecision(
                allowed=True,
                requires_approval=False,
                risk_level=RiskLevel.R0,
                reason="Lectura autorizada (R0).",
            )

        if request.mode == OperatingMode.CONVERSATION:
            return PermissionDecision(
                allowed=False,
                requires_approval=False,
                risk_level=risk,
                reason=f"Modo conversación es de solo lectura: acción {risk.value} bloqueada.",
            )

        needs_human = risk == RiskLevel.R2 or (request.mode == OperatingMode.COPILOT and risk == RiskLevel.R1)
        if not needs_human:
            return PermissionDecision(
                allowed=True,
                requires_approval=False,
                risk_level=risk,
                reason=f"Acción {risk.value} autorizada en modo {request.mode.value} dentro del alcance.",
            )

        # Look up grant either passed directly or via request.approval_id
        resolved_grant = grant or self.approvals.get_grant(request.approval_id)
        ok, msg = self._validate_grant(request, resolved_grant)
        if ok:
            return PermissionDecision(
                allowed=True,
                requires_approval=False,
                risk_level=risk,
                reason=msg,
            )

        apr = self.approvals.create_request(
            task_id=request.task_id,
            step_id=request.step_id,
            tool_name=request.tool_name,
            risk_level=risk,
            arguments=request.arguments,
            reason=f"Autorización {risk.value} requerida para '{request.tool_name}': {msg}",
        )
        return PermissionDecision(
            allowed=False,
            requires_approval=True,
            risk_level=risk,
            reason=msg,
            approval_request=apr,
        )
