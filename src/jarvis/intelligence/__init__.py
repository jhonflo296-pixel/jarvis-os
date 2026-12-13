from __future__ import annotations

from pathlib import Path
from typing import Any

from jarvis.intelligence.adaptive_learning import AdaptivePolicyLearner, register_adaptive_learning_tool
from jarvis.intelligence.autonomous_inquiry import (
    AutonomousInquiryEngine,
    register_autonomous_inquiry_tool,
)
from jarvis.intelligence.autonomous_learner import AutonomousWebLearner, register_autonomous_learner_tool
from jarvis.intelligence.business_intel import register_business_intel_tool
from jarvis.intelligence.cognitive_engine import CognitiveReasoningEngine, register_cognitive_engine_tools
from jarvis.intelligence.cognitive_eval import register_cognitive_eval_tool
from jarvis.intelligence.data_analytics import register_data_analytics_tool
from jarvis.intelligence.metacognition import MetacognitiveVerifier, register_metacognition_tools
from jarvis.intelligence.neuro_symbolic import register_neuro_symbolic_tool
from jarvis.intelligence.quant_forecaster import register_quant_forecaster_tool
from jarvis.intelligence.realtime_adaptation import (
    EmotionalToneAdapter,
    ProactiveAnticipationCoordinator,
    RealtimeAdaptationEngine,
    ResilienceGuard,
    register_realtime_adaptation_tools,
)
from jarvis.intelligence.scientific_method import register_scientific_method_tool
from jarvis.intelligence.scientific_research import register_scientific_research_tool
from jarvis.intelligence.self_evolution import AutonomousEvolutionEngine, register_self_evolution_tools
from jarvis.intelligence.self_improvement import (
    SupervisedSelfImprovementEngine,
    register_self_improvement_tool,
)
from jarvis.intelligence.systems_solver import register_systems_solver_tool
from jarvis.intelligence.world_cognition import DeepWorldModelEngine, register_world_cognition_tools
from jarvis.memory.graph_lifecycle import MemoryLifecycleEngine, register_memory_lifecycle_tool
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.trading import PaperTradingEngine


def register_intelligence_suite(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    world_model: DeepWorldModelEngine,
    repo_root: Path | None = None,
    paper_engine: PaperTradingEngine | None = None,
    learning: Any = None,
    retriever: Any = None,
    router: Any = None,
    executor: Any = None,
    scheduler: Any = None,
    hermes: Any = None,
    supervisor: Any = None,
    store: Any = None,
    metrics: Any = None,
    governor: Any = None,
    memory_lifecycle: MemoryLifecycleEngine | None = None,
    adaptive_learner: AdaptivePolicyLearner | None = None,
    capture_service: Any = None,
    voice: Any = None,
    cancel_token: Any = None,
    event_bus: Any = None,
    offline_only: bool = False,
    realtime_adapter: RealtimeAdaptationEngine | None = None,
) -> AutonomousInquiryEngine:
    """Registers all 13 JARVIS v3.0 + v4.0 cognitive, quant, big-data, science, RL, BI, and evaluation tools."""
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
    register_neuro_symbolic_tool(registry, rag_retriever=retriever)
    register_scientific_method_tool(registry, sandbox=sandbox, learning=learning, retriever=retriever)
    register_business_intel_tool(registry, sandbox=sandbox)
    if memory_lifecycle is not None:
        register_memory_lifecycle_tool(registry, engine=memory_lifecycle)
    if adaptive_learner is not None:
        register_adaptive_learning_tool(registry, engine=adaptive_learner)
    si_engine = SupervisedSelfImprovementEngine(
        repo_root=repo_root or Path.cwd(),
        router=router,
        metrics=metrics,
        governor=governor,
        data_dir=world_model.data_dir,
        learning=learning,
        adaptive_learner=adaptive_learner,
        event_bus=event_bus,
    )
    register_self_improvement_tool(registry, engine=si_engine)
    register_cognitive_eval_tool(
        registry,
        supervisor=supervisor,
        sandbox=sandbox,
        store=store,
        governor=governor,
        world_model=world_model,
    )
    auto_learner = register_autonomous_learner_tool(
        registry,
        learning=learning,
        world_model=world_model,
        hermes=hermes,
        adaptive_learner=adaptive_learner,
        event_bus=event_bus,
        data_dir=world_model.data_dir,
        offline_only=offline_only,
    )
    evo_engine = register_self_evolution_tools(
        registry,
        data_dir=world_model.data_dir,
        autonomous_learner=auto_learner,
        learning=learning,
        world_model=world_model,
        hermes=hermes,
        adaptive_learner=adaptive_learner,
        router=router,
        offline_only=offline_only,
    )
    evo_engine.load_persisted_modules()
    register_metacognition_tools(registry, retriever=retriever, store=store)
    register_cognitive_engine_tools(registry)
    if realtime_adapter is not None:
        register_realtime_adaptation_tools(registry, engine=realtime_adapter)
    inquiry_engine = AutonomousInquiryEngine(
        learning=learning,
        world_model=world_model,
        autonomous_learner=auto_learner,
        capture_service=capture_service,
        executor=executor,
        voice=voice,
        event_bus=event_bus,
        cancel_token=cancel_token,
        data_dir=world_model.data_dir,
    )
    register_autonomous_inquiry_tool(registry, engine=inquiry_engine)
    inquiry_engine.self_improver = si_engine  # type: ignore[attr-defined]
    return inquiry_engine


__all__ = [
    "AdaptivePolicyLearner",
    "AutonomousEvolutionEngine",
    "AutonomousInquiryEngine",
    "AutonomousWebLearner",
    "CognitiveReasoningEngine",
    "DeepWorldModelEngine",
    "EmotionalToneAdapter",
    "MemoryLifecycleEngine",
    "MetacognitiveVerifier",
    "ProactiveAnticipationCoordinator",
    "RealtimeAdaptationEngine",
    "ResilienceGuard",
    "SupervisedSelfImprovementEngine",
    "register_intelligence_suite",
    "register_realtime_adaptation_tools",
]
