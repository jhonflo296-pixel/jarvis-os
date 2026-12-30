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
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.security.sandbox import PathSandbox, SandboxViolation


class DeterministicPolicyEngine:
    """
    Deny-by-default deterministic authorization gate independent of LLM reasoning.
    Evaluates:
    - Technical sandbox & protected processes (R3 deterministic block)
    - Resource-level toggles (screen, microphone, files, keyboard_mouse, shell_commands, browser)
    - Persistent & temporary tool/app grants from `PersistentPermissionManager`
    - Single-use cryptographic `ApprovalGrant`s for irreversible / financial R2 actions
    """

    TOOL_TO_RESOURCE: dict[str, str] = {
        "read_text_file": "files",
        "write_text_file": "files",
        "list_directory": "files",
        "delete_file": "files",
        "search_files": "files",
        "organize_directory": "files",
        "keyboard_mouse_action": "keyboard_mouse",
        "local_draft_sequence": "keyboard_mouse",
        "local_edit_text": "keyboard_mouse",
        "focus_window_by_query": "keyboard_mouse",
        "guide_on_screen": "screen",
        "find_on_screen": "screen",
        "operate_screen_and_web": "screen",
        "local_approved_action": "keyboard_mouse",
        "local_approved_form": "keyboard_mouse",
        "local_approved_dialog": "keyboard_mouse",
        "run_approved_shell": "shell_commands",
        "analyze_screen_and_uia": "screen",
        "open_browser_url": "browser",
        "analyze_web_page": "browser",
        "web_search": "browser",
        "playwright_multi_step": "browser",
        "evaluate_investment_decision": "trading_paper",
        "paper_trade_simulator": "trading_paper",
        "interact_with_screen": "keyboard_mouse",
        "type_instant_message": "keyboard_mouse",
        "learn_knowledge": "files",
        "skill_manage": "files",
        "user_profile_model": "files",
        "switch_trading_chart": "keyboard_mouse",
        "join_video_meeting": "browser",
        "control_video_meeting": "keyboard_mouse",
        "summarize_live_meeting": "screen",
        "setup_agent_meeting_account": "browser",
        "interact_with_meeting_participants": "browser",
        "deep_self_learn": "files",
        "forecast_market_regime_and_risk": "trading_paper",
        "analyze_complex_dataset": "files",
        "synthesize_scientific_research": "files",
        "solve_and_automate_complex_workflow": "files",
        "manage_memory_lifecycle": "files",
        "adapt_from_feedback_and_rl": "files",
        "run_scientific_experiment_cycle": "files",
        "run_business_and_fraud_intel": "files",
        "supervised_self_improve": "files",
        "control_chrome_tabs": "browser",
        "simulate_future_scenarios": "trading_paper",
        "android_device_control": "android",
        "manage_clipboard": "keyboard_mouse",
        "control_perception_service": "screen",
        "autonomous_web_self_learn": "browser",
        "send_social_message": "keyboard_mouse",
        "send_whatsapp_voice_note": "keyboard_mouse",
        "open_or_focus_app": "keyboard_mouse",
        "evolve_new_capability": "files",
    }

    def __init__(
        self,
        *,
        sandbox: PathSandbox,
        approvals: ApprovalManager,
        protected_processes: set[str] | None = None,
        risk_overrides: dict[str, RiskLevel] | None = None,
        persistent_permissions: PersistentPermissionManager | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.approvals = approvals
        self.protected_processes = {p.lower() for p in (protected_processes or set())}
        self.risk_overrides = risk_overrides or {}
        self.persistent = persistent_permissions

    def effective_risk(self, spec: ToolSpec, request: ToolRequest) -> RiskLevel:
        risk = self.risk_overrides.get(spec.name, spec.risk_level)
        # Overrides can tighten a registered R2/R3 action, but cannot downgrade it.
        if spec.risk_level == RiskLevel.R3 or (spec.risk_level == RiskLevel.R2 and risk != RiskLevel.R3):
            risk = spec.risk_level

        for key in (
            "path",
            "target_path",
            "repo_path",
            "file_path",
            "directory",
            "root_path",
            "export_report_path",
            "export_path",
            "output_report_path",
        ):
            val = request.arguments.get(key)
            if isinstance(val, str) and val.strip():
                try:
                    self.sandbox.validate(val)
                except SandboxViolation:
                    return RiskLevel.R3

        if spec.name in ("terminate_process", "terminate_own_or_approved_process"):
            pname = str(request.arguments.get("process_name") or "").strip().lower()
            if pname in self.protected_processes:
                return RiskLevel.R3

        if spec.name == "run_approved_shell":
            cmd_low = str(request.arguments.get("command") or "").lower()
            if any(bad in cmd_low for bad in ("format ", "diskpart", "cipher /w", "shutdown /s", "rd /s /q c:\\", "rm -rf /")):
                return RiskLevel.R3

        if spec.name == "supervised_self_improve":
            act_low = str(request.arguments.get("action") or "audit_codebase").strip().lower()
            tgt_low = str(request.arguments.get("target_file") or "").replace("\\", "/").lower()
            # Solo lectura (`read_own_source`) permitida para comprender la arquitectura completa; mutaciones o propuestas sobre seguridad siguen R3.
            if act_low != "read_own_source" and ("src/jarvis/security" in tgt_low or "configs/permissions" in tgt_low):
                return RiskLevel.R3

        if spec.name == "android_device_control":
            act_low = str(request.arguments.get("action") or "").strip().lower()
            if act_low in ("install", "install_apk", "purchase", "install_app"):
                return RiskLevel.R2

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
                reason="Causa técnica: acción fuera del sandbox autorizado o sobre proceso/comando crítico del sistema (R3).",
            )

        # Check explicit resource-level toggle if configured
        if self.persistent is not None:
            res_key = self.TOOL_TO_RESOURCE.get(spec.name)
            if res_key and not self.persistent.is_resource_enabled(res_key):
                return PermissionDecision(
                    allowed=False,
                    requires_approval=False,
                    risk_level=risk,
                    reason=f"Causa técnica: el permiso de recurso '{res_key}' está desactivado en el Administrador de Permisos.",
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
                reason=f"Causa técnica: el modo Conversación es solo lectura y bloquea acciones {risk.value}.",
            )

        # Check persistent / temporary grant BEFORE prompting for ordinary non-irreversible actions
        has_persistent_grant = bool(self.persistent and self.persistent.has_tool_grant(spec.name))
        is_irreversible = bool(
            self.persistent and spec.name in self.persistent.IRREVERSIBLE_OR_FINANCIAL_TOOLS
        )

        if is_irreversible or risk == RiskLevel.R2:
            needs_human = True
        elif has_persistent_grant:
            return PermissionDecision(
                allowed=True,
                requires_approval=False,
                risk_level=risk,
                reason=f"Permiso persistente o temporal vigente para '{spec.name}'.",
            )
        else:
            needs_human = risk == RiskLevel.R2 or (request.mode == OperatingMode.COPILOT and risk == RiskLevel.R1)

        if not needs_human:
            return PermissionDecision(
                allowed=True,
                requires_approval=False,
                risk_level=risk,
                reason=f"Acción {risk.value} autorizada en modo {request.mode.value} dentro del alcance.",
            )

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
