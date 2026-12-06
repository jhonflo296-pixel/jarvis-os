from __future__ import annotations

from dataclasses import dataclass, field

from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.state import BoundedEventBus, ResourceLockManager
from jarvis.execution.executor import SafeToolExecutor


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
            "search_rag_memory",
            "recall_learned_knowledge",
            "session_search",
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
        self.executor = executor
        self.locks = locks
        self.event_bus = event_bus
        self.specialists = specialists or dict(DEFAULT_SPECIALISTS)
        self.max_depth = max_depth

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
        if depth > self.max_depth:
            raise RecursionError(f"Profundidad máxima de delegación excedida ({depth} > {self.max_depth})")

        spec = self.specialists.get(role)
        if spec is None:
            raise KeyError(f"Especialista no registrado: {role}")

        if tool_name not in spec.allowed_tools:
            raise PermissionError(
                f"El especialista '{role}' no tiene autorizada la herramienta '{tool_name}'."
            )

        self.event_bus.publish(
            "agent.delegated",
            {"role": role, "task_id": task_id, "tool_name": tool_name, "depth": depth},
        )
        return self.executor.execute_step(
            task_id=task_id,
            step_id=step_id,
            correlation_id=correlation_id,
            tool_name=tool_name,
            arguments=arguments,
            mode=mode,
            approval_id=approval_id,
        )
