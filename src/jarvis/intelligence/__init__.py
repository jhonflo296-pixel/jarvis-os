from __future__ import annotations

from typing import Any

from jarvis.intelligence.data_analytics import register_data_analytics_tool
from jarvis.intelligence.quant_forecaster import register_quant_forecaster_tool
from jarvis.intelligence.scientific_research import register_scientific_research_tool
from jarvis.intelligence.systems_solver import register_systems_solver_tool
from jarvis.intelligence.world_cognition import DeepWorldModelEngine, register_world_cognition_tools
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.trading import PaperTradingEngine


def register_intelligence_suite(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    world_model: DeepWorldModelEngine,
    paper_engine: PaperTradingEngine | None = None,
    learning: Any = None,
    router: Any = None,
    executor: Any = None,
    scheduler: Any = None,
    hermes: Any = None,
    offline_only: bool = False,
) -> None:
    """Registers all 6 JARVIS v3.0 cognitive, quantitative, big-data, scientific, and systems tools."""
    register_world_cognition_tools(registry, engine=world_model)
    register_quant_forecaster_tool(registry, paper_engine=paper_engine)
    register_data_analytics_tool(registry, sandbox=sandbox)
    register_scientific_research_tool(
        registry,
        sandbox=sandbox,
        learning=learning,
        router=router,
        offline_only=offline_only,
    )
    register_systems_solver_tool(
        registry,
        sandbox=sandbox,
        executor=executor,
        scheduler=scheduler,
        hermes=hermes,
    )


__all__ = ["DeepWorldModelEngine", "register_intelligence_suite"]
