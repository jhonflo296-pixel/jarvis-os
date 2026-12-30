from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor

_RISK_RANK: dict[RiskLevel, int] = {
    RiskLevel.R0: 0,
    RiskLevel.R1: 1,
    RiskLevel.R2: 2,
    RiskLevel.R3: 3,
}


@dataclass(frozen=True)
class SpecialistSpec:
    role: str
    description: str
    allowed_tools: frozenset[str]
    max_risk: RiskLevel = RiskLevel.R1
    capabilities: list[str] = field(default_factory=list)


DEFAULT_SPECIALISTS: dict[str, SpecialistSpec] = {
    "coding": SpecialistSpec(
        role="coding",
        description="Inspección de código, diffs reversibles y ejecución aislada de pruebas.",
        allowed_tools=frozenset({"list_directory", "read_text_file", "patch_file_diff", "write_text_file", "run_code_checks"}),
        max_risk=RiskLevel.R1,
    ),
    "system": SpecialistSpec(
        role="system",
        description="Gestión de aplicaciones, procesos y diagnóstico real de hardware Windows.",
        allowed_tools=frozenset({"open_application", "list_processes", "get_hardware_telemetry", "terminate_process"}),
        max_risk=RiskLevel.R2,
    ),
    "memory": SpecialistSpec(
        role="memory",
        description="Consulta RAG híbrida con citas, aprendizaje continuo, skills y recuerdo cross-session.",
        allowed_tools=frozenset({
            "search_rag_memory",
            "recall_learned_knowledge",
            "skill_view",
            "session_search",
            "deep_reason_world_model",
            "read_text_file",
            "list_directory",
        }),
        max_risk=RiskLevel.R0,
    ),
    "vision": SpecialistSpec(
        role="vision",
        description="Inspección segura de ventanas UIA, pestaña activa y captura de pantalla con puertas de privacidad.",
        allowed_tools=frozenset({
            "analyze_screen_and_uia",
            "inspect_window_uia",
            "get_active_window",
            "get_instant_active_tab",
            "summarize_live_meeting",
        }),
        max_risk=RiskLevel.R0,
    ),
    "trading": SpecialistSpec(
        role="trading",
        description="Análisis cuantitativo de mercados, riesgo, backtesting y simulación predictiva Monte Carlo.",
        allowed_tools=frozenset({
            "analyze_market_ticker",
            "calculate_trading_risk",
            "backtest_strategy",
            "evaluate_investment_decision",
            "scan_market_opportunities",
            "evaluate_financial_scenario",
            "simulate_future_scenarios",
            "forecast_market_regime_and_risk",
        }),
        max_risk=RiskLevel.R1,
    ),
    "browser": SpecialistSpec(
        role="browser",
        description="Navegación Chrome con perfiles, control de pestañas, videollamadas y análisis DOM Playwright.",
        allowed_tools=frozenset({
            "get_chrome_profiles",
            "open_browser_url",
            "analyze_web_page",
            "web_search",
            "control_chrome_tabs",
            "get_instant_active_tab",
            "join_video_meeting",
            "control_video_meeting",
            "setup_agent_meeting_account",
            "interact_with_meeting_participants",
        }),
        max_risk=RiskLevel.R1,
    ),
    "security": SpecialistSpec(
        role="security",
        description="Revisión de riesgo (sin capacidad de aprobar R2/R3 ni ejecutar efectos).",
        allowed_tools=frozenset({"list_directory", "read_text_file"}),
        max_risk=RiskLevel.R0,
    ),
    "quant": SpecialistSpec(
        role="quant",
        description="Modelado cuantitativo institucional (Hurst, EWMA, CVaR 95/99%, Half-Kelly y escenarios ponderados).",
        allowed_tools=frozenset({
            "analyze_market_ticker",
            "forecast_market_regime_and_risk",
            "evaluate_investment_decision",
            "simulate_future_scenarios",
            "scan_market_opportunities",
        }),
        max_risk=RiskLevel.R1,
    ),
    "data_science": SpecialistSpec(
        role="data_science",
        description="Análisis estadístico multivariable, detección de anomalías y regresión sobre grandes volúmenes de datos.",
        allowed_tools=frozenset({
            "analyze_complex_dataset",
            "read_text_file",
            "list_directory",
            "search_files",
        }),
        max_risk=RiskLevel.R0,
    ),
    "research": SpecialistSpec(
        role="research",
        description="Investigación académica avanzada, síntesis de textos científicos y razonamiento causal profundo.",
        allowed_tools=frozenset({
            "synthesize_scientific_research",
            "deep_reason_world_model",
            "neuro_symbolic_reason_and_verify",
            "search_rag_memory",
            "recall_learned_knowledge",
            "session_search",
        }),
        max_risk=RiskLevel.R1,
    ),
    "master_orchestrator": SpecialistSpec(
        role="master_orchestrator",
        description="Coordinación global de misiones paralelas y evaluación de madurez cognitiva.",
        allowed_tools=frozenset({"execute_parallel_batch", "evaluate_cognitive_maturity", "solve_and_automate_complex_workflow"}),
        max_risk=RiskLevel.R1,
    ),
    "reasoning": SpecialistSpec(
        role="reasoning",
        description="Razonamiento lógico, causal, abstracto, matemático, bayesiano y detección de alucinaciones.",
        allowed_tools=frozenset({"deep_reason_world_model", "neuro_symbolic_reason_and_verify", "evaluate_cognitive_maturity"}),
        max_risk=RiskLevel.R0,
    ),
    "planning": SpecialistSpec(
        role="planning",
        description="Descomposición estratégica de objetivos y diseño de pipelines DAG.",
        allowed_tools=frozenset({"solve_and_automate_complex_workflow", "deep_reason_world_model", "manage_memory_lifecycle"}),
        max_risk=RiskLevel.R1,
    ),
    "voice": SpecialistSpec(
        role="voice",
        description="Gestión conversacional adaptativa por voz y presencia en Google Meet.",
        allowed_tools=frozenset({"join_video_meeting", "control_video_meeting", "interact_with_meeting_participants", "type_instant_message"}),
        max_risk=RiskLevel.R1,
    ),
    "learning": SpecialistSpec(
        role="learning",
        description="Aprendizaje continuo, RL contextual, few-shot, aprendizaje de errores y skills Hermes.",
        allowed_tools=frozenset({"learn_knowledge", "deep_self_learn", "adapt_from_feedback_and_rl", "skill_manage", "skill_view"}),
        max_risk=RiskLevel.R1,
    ),
    "finance": SpecialistSpec(
        role="finance",
        description="Finanzas corporativas, VAN/TIR, detección de fraude (Benford) y BI comercial.",
        allowed_tools=frozenset({"evaluate_financial_scenario", "run_business_and_fraud_intel", "evaluate_investment_decision"}),
        max_risk=RiskLevel.R1,
    ),
    "automation": SpecialistSpec(
        role="automation",
        description="Automatización de escritorio, navegador, flujos multi-etapa y tareas programadas.",
        allowed_tools=frozenset({"solve_and_automate_complex_workflow", "execute_parallel_batch", "playwright_multi_step", "keyboard_mouse_action"}),
        max_risk=RiskLevel.R1,
    ),
    "data": SpecialistSpec(
        role="data",
        description="Procesamiento vectorizado de grandes volúmenes de datos, outliers y regresión.",
        allowed_tools=frozenset({"analyze_complex_dataset", "run_business_and_fraud_intel", "read_text_file"}),
        max_risk=RiskLevel.R0,
    ),
    "creative": SpecialistSpec(
        role="creative",
        description="Generación de propuestas originales, síntesis y redacción técnica.",
        allowed_tools=frozenset({"write_text_file", "deep_reason_world_model", "user_profile_model"}),
        max_risk=RiskLevel.R1,
    ),
    "critic": SpecialistSpec(
        role="critic",
        description="Auditoría crítica de alucinaciones, contradicciones, revisión cruzada y sesgos experimentales.",
        allowed_tools=frozenset({
            "neuro_symbolic_reason_and_verify",
            "evaluate_cognitive_maturity",
            "evaluate_calibrated_decision",
            "diagnose_system_errors",
        }),
        max_risk=RiskLevel.R0,
    ),
    "verification": SpecialistSpec(
        role="verification",
        description="Comprobación post-acción basada en evidencia, decisiones calibradas y pruebas automatizadas.",
        allowed_tools=frozenset({
            "neuro_symbolic_reason_and_verify",
            "evaluate_calibrated_decision",
            "run_code_checks",
            "get_instant_active_tab",
        }),
        max_risk=RiskLevel.R0,
    ),
    "debugging": SpecialistSpec(
        role="debugging",
        description="Diagnóstico de errores en código, eventos Windows y autoauditoría supervisada.",
        allowed_tools=frozenset({"diagnose_system_errors", "run_code_checks", "supervised_self_improve", "read_text_file"}),
        max_risk=RiskLevel.R1,
    ),
    "communication": SpecialistSpec(
        role="communication",
        description="Interacción en chats, correos y reuniones con adaptación social y de tono.",
        allowed_tools=frozenset({"type_instant_message", "join_video_meeting", "control_video_meeting", "interact_with_meeting_participants"}),
        max_risk=RiskLevel.R1,
    ),
    "resource": SpecialistSpec(
        role="resource",
        description="Gobernanza de CPU, RAM, batería, procesos y costos de APIs.",
        allowed_tools=frozenset({"get_hardware_telemetry", "list_processes", "supervised_self_improve"}),
        max_risk=RiskLevel.R1,
    ),
    "knowledge": SpecialistSpec(
        role="knowledge",
        description="Organización de grafos de conocimiento, GraphRAG, consolidación y corrección de recuerdos.",
        allowed_tools=frozenset({"manage_memory_lifecycle", "search_rag_memory", "recall_learned_knowledge", "synthesize_scientific_research"}),
        max_risk=RiskLevel.R1,
    ),
    "simulation": SpecialistSpec(
        role="simulation",
        description="Simulación estocástica Monte Carlo, Block-Bootstrap CVaR y pronóstico de demanda.",
        allowed_tools=frozenset({"simulate_future_scenarios", "forecast_market_regime_and_risk", "run_business_and_fraud_intel"}),
        max_risk=RiskLevel.R1,
    ),
    "scientific": SpecialistSpec(
        role="scientific",
        description="Método científico de 10 pasos: hipótesis, experimento controlado, Welch t/Cohen d y reproducibilidad.",
        allowed_tools=frozenset({"run_scientific_experiment_cycle", "synthesize_scientific_research", "neuro_symbolic_reason_and_verify"}),
        max_risk=RiskLevel.R1,
    ),
    "safety": SpecialistSpec(
        role="safety",
        description="Control estricto de riesgos, permisos, alucinaciones y núcleo inmutable de seguridad.",
        allowed_tools=frozenset({"neuro_symbolic_reason_and_verify", "diagnose_system_errors", "list_processes"}),
        max_risk=RiskLevel.R0,
    ),
    "google_flow_director": SpecialistSpec(
        role="google_flow_director",
        description=(
            "Agente director cinematográfico especializado en Google Flow (Veo 3/3.1, Ingredients to Video, "
            "Frames to Video, Scenebuilder Extend y Jump to) para crear películas y videos consistentes con transiciones impecables."
        ),
        allowed_tools=frozenset({
            "produce_cinema_film_google_flow",
            "produce_anime_video_google_flow",
            "google_flow_chrome_action",
            "google_flow_project_control",
            "web_search",
            "read_text_file",
            "write_text_file",
        }),
        max_risk=RiskLevel.R1,
    ),
}


class SupervisorAgent:
    """
    Coordinates bounded multi-agent delegation (`max_depth=2`), preventing privilege escalation:
    - Specialists can NEVER call tools outside their `allowed_tools` set.
    - All calls still pass through `SafeToolExecutor` -> `DeterministicPolicyEngine`.
    """

    def __init__(
        self,
        *,
        executor: SafeToolExecutor,
        locks: ResourceLockManager,
        event_bus: BoundedEventBus,
        specialists: dict[str, SpecialistSpec] | None = None,
        max_depth: int = 2,
    ) -> None:
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1 or max_depth > 5:
            raise ValueError("`max_depth` debe ser un entero entre 1 y 5.")
        self.executor = executor
        self.locks = locks
        self.event_bus = event_bus
        self.specialists = specialists or dict(DEFAULT_SPECIALISTS)
        self.max_depth = max_depth

    def list_roles(self) -> list[dict[str, Any]]:
        return [
            {
                "role": sp.role,
                "description": sp.description,
                "max_risk": sp.max_risk.value,
                "allowed_tools": sorted(sp.allowed_tools),
            }
            for sp in self.specialists.values()
        ]

    def delegate_action(
        self,
        *,
        role: str,
        task_id: str,
        step_id: str,
        correlation_id: str,
        tool_name: str,
        arguments: dict,
        mode: OperatingMode,
        depth: int = 1,
        approval_id: str | None = None,
    ):
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
            raise ValueError(f"Profundidad de delegación inválida: {depth} (debe ser un entero >= 1).")
        if depth > self.max_depth:
            raise RecursionError(f"Profundidad máxima de delegación excedida ({depth} > {self.max_depth})")

        clean_role = (role or "").strip()
        spec = self.specialists.get(clean_role)
        if spec is None:
            raise KeyError(f"Especialista no registrado: {role}")

        clean_tool = (tool_name or "").strip()
        if not clean_tool or clean_tool == "delegate_subagent_task":
            raise PermissionError(f"Herramienta no delegable para '{clean_role}': '{tool_name}'.")

        if clean_tool not in spec.allowed_tools:
            raise PermissionError(
                f"El especialista '{clean_role}' no tiene autorizada la herramienta '{clean_tool}'."
            )

        if not isinstance(arguments, dict):
            raise ValueError("Los argumentos de delegación deben ser un diccionario.")

        registry = getattr(self.executor, "registry", None)
        if registry is not None and hasattr(registry, "get_spec"):
            tool_spec = registry.get_spec(clean_tool)
            if tool_spec is not None:
                tool_rank = _RISK_RANK.get(tool_spec.risk_level, 3)
                max_rank = _RISK_RANK.get(spec.max_risk, 0)
                if tool_rank > max_rank:
                    raise PermissionError(
                        f"La herramienta '{clean_tool}' ({tool_spec.risk_level.value}) excede el riesgo máximo "
                        f"permitido ({spec.max_risk.value}) para el especialista '{clean_role}'."
                    )

        self.event_bus.publish(
            "agent.delegated",
            {"role": clean_role, "task_id": task_id, "tool_name": clean_tool, "depth": depth},
        )
        return self.executor.execute_step(
            task_id=task_id,
            step_id=step_id,
            correlation_id=correlation_id,
            tool_name=clean_tool,
            arguments=arguments,
            mode=mode,
            approval_id=approval_id,
        )
