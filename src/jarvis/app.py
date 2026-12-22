from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

from jarvis.agents.hermes import HermesCoreEngine, register_hermes_tools
from jarvis.agents.supervisor import SupervisorAgent
from jarvis.automation.scheduler import PersistentScheduler
from jarvis.core.config import JarvisConfig, load_config
from jarvis.core.contracts import WorldFact
from jarvis.core.orchestrator import MissionOrchestrator
from jarvis.core.planner import CognitivePlanner
from jarvis.core.resource_governor import HardwareAndCostGovernor
from jarvis.core.router import ModelRouter
from jarvis.core.state import BoundedEventBus, CancellationToken, ResourceLockManager, SessionState
from jarvis.execution.batch import register_batch_tools
from jarvis.execution.executor import SafeToolExecutor
from jarvis.integrations.hub import IntegrationHub
from jarvis.intelligence import (
    AdaptivePolicyLearner,
    DeepWorldModelEngine,
    MemoryLifecycleEngine,
    RealtimeAdaptationEngine,
    register_intelligence_suite,
)
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.learning import ContinuousLearningEngine, register_learning_tools
from jarvis.memory.retrieval import HybridRagRetriever, register_memory_tools
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.logging import configure_logging
from jarvis.observability.metrics import MetricsRegistry
from jarvis.perception import PerceptionSupervisor, register_perception_tools
from jarvis.providers.llm import (
    AnthropicProvider,
    GeminiProvider,
    LocalHeuristicPlannerProvider,
    OpenAICompatibleProvider,
    OpenCodeProvider,
)
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.persistent_permissions import PersistentPermissionManager
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.security.secrets import DPAPISecretStore
from jarvis.tools.browser import register_browser_tools
from jarvis.tools.coding import register_coding_tools
from jarvis.tools.documents import register_document_tools
from jarvis.tools.files import register_file_tools
from jarvis.tools.google_flow_anime import register_google_flow_tools
from jarvis.tools.hardware import (
    collect_fast_world_facts,
    collect_real_hardware_telemetry,
    register_hardware_tools,
)
from jarvis.tools.meet_participant import MeetParticipantBridge
from jarvis.tools.meetings import register_meeting_tools
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.research_solver import register_research_solver_tools
from jarvis.tools.system_control import register_system_control_tools
from jarvis.tools.trading import PaperTradingEngine, register_trading_tools
from jarvis.tools.visual_agent import register_visual_agent_tools
from jarvis.tools.windows import register_windows_tools
from jarvis.tools.windows_control import register_advanced_windows_tools
from jarvis.vision.analysis import register_vision_tools
from jarvis.vision.capture import ScreenCaptureService
from jarvis.voice.audio import VoiceSubsystem


class JarvisRuntime:
    """Complete assembled JARVIS v2.0 runtime container with clean startup and graceful shutdown."""

    def __init__(self, config: JarvisConfig) -> None:
        self.config = config
        self.data_dir = config.repo_root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logger = configure_logging(config.repo_root / "logs" / "jarvis.jsonl")
        self.metrics = MetricsRegistry()
        self.event_bus = BoundedEventBus()
        self.locks = ResourceLockManager()
        self.cancel_token = CancellationToken()

        self.secrets = DPAPISecretStore(self.data_dir / "secrets.dpapi")
        self.api_token = self._ensure_api_token()

        self.store = SQLiteMemoryStore(self.data_dir / "jarvis.db")
        self.store.import_legacy_v1_memory(config.repo_root / "jarvis_memory.json")
        self.audit = AuditLog(persist_fn=self.store.append_audit)

        self.sandbox = PathSandbox(
            allowed_roots=config.allowed_roots,
            excluded_roots=config.excluded_roots,
        )
        self.persistent_permissions = PersistentPermissionManager(
            self.data_dir / "permissions_state.json",
            default_apps=config.allowed_applications,
        )
        self.approvals = ApprovalManager(ttl_seconds=config.approval_ttl_seconds)
        self.policy = DeterministicPolicyEngine(
            sandbox=self.sandbox,
            approvals=self.approvals,
            protected_processes=config.protected_processes,
            risk_overrides=config.tool_risk_overrides,
            persistent_permissions=self.persistent_permissions,
        )

        self.registry = InMemoryToolRegistry()
        self.rag_ingestion = RagIngestionPipeline(self.store, self.sandbox)
        self.rag_retriever = HybridRagRetriever(self.store)
        self.learning = ContinuousLearningEngine(
            store=self.store,
            ingestion=self.rag_ingestion,
            retriever=self.rag_retriever,
        )
        self.paper_trading = PaperTradingEngine(self.data_dir / "paper_trading.json")
        self.integrations = IntegrationHub(self.secrets)
        self.capture = ScreenCaptureService(
            excluded_titles=config.excluded_window_titles,
            screen_enabled=self.persistent_permissions.is_resource_enabled("screen") and config.screen_capture_enabled,
            camera_enabled=config.camera_enabled,
        )
        gem_voice = str(config.providers_raw.get("providers", {}).get("gemini", {}).get("voice_name") or "Kore")
        self.voice = VoiceSubsystem(
            language=config.language,
            save_raw_audio=config.save_raw_audio,
            voice_name=gem_voice,
            prefs_path=self.data_dir / "voice_preferences.json",
            pronunciation_path=self.data_dir / "pronunciation_dict.json",
        )
        self.live_voice: Any = None

        # Register all typed tools
        register_file_tools(self.registry, sandbox=self.sandbox, versions_dir=self.data_dir / "versions")
        register_hardware_tools(self.registry)
        register_windows_tools(
            self.registry,
            allowed_applications=self.persistent_permissions.snapshot()["allowed_applications"],
            protected_processes=config.protected_processes,
            cancel_token=self.cancel_token,
            permission_checker=self.persistent_permissions.is_application_allowed,
        )
        register_advanced_windows_tools(
            self.registry,
            workspace_root=config.repo_root,
            event_bus=self.event_bus,
        )
        register_visual_agent_tools(
            self.registry,
            capture_service=self.capture,
            secrets=self.secrets,
            event_bus=self.event_bus,
            data_dir=self.data_dir,
            voice=self.voice,
        )
        register_browser_tools(self.registry, sandbox=self.sandbox)
        register_research_solver_tools(self.registry, event_bus=self.event_bus)
        self.meet_participant = MeetParticipantBridge(
            data_dir=self.data_dir,
            learning=self.learning,
            store=self.store,
            event_bus=self.event_bus,
        )
        register_meeting_tools(
            self.registry,
            capture_service=self.capture,
            secrets=self.secrets,
            learning=self.learning,
            event_bus=self.event_bus,
            meet_participant=self.meet_participant,
        )
        register_memory_tools(self.registry, store=self.store, retriever=self.rag_retriever)
        register_learning_tools(self.registry, engine=self.learning)
        register_vision_tools(self.registry, capture_service=self.capture)
        self.perception = PerceptionSupervisor(
            capture_service=self.capture,
            event_bus=self.event_bus,
            cancel_token=self.cancel_token,
            logger=self.logger,
        )
        register_perception_tools(self.registry, supervisor=self.perception)
        register_system_control_tools(
            self.registry,
            protected_processes=config.protected_processes,
            perception=self.perception,
        )
        register_coding_tools(self.registry, sandbox=self.sandbox, versions_dir=self.data_dir / "versions")
        register_trading_tools(self.registry, paper_engine=self.paper_trading)

        # Configure model providers & router
        p_cfg = config.providers_raw.get("providers", {})
        providers = {
            "gemini": GeminiProvider(
                secrets=self.secrets,
                model=p_cfg.get("gemini", {}).get("fast_model", "gemini-3.1-flash-lite"),
                metrics=self.metrics,
            ),
            "openai_compatible": OpenAICompatibleProvider(
                secrets=self.secrets,
                api_base=p_cfg.get("openai_compatible", {}).get("api_base", "http://127.0.0.1:11434/v1"),
                model=p_cfg.get("openai_compatible", {}).get("fast_model", "local-default"),
            ),
            "anthropic": AnthropicProvider(
                secrets=self.secrets,
                model=p_cfg.get("anthropic", {}).get("fast_model", "claude-haiku-4-5"),
            ),
            "opencode": OpenCodeProvider(
                workdir=config.repo_root,
                model=p_cfg.get("opencode", {}).get("fast_model", "opencode/seaglass-alpha-free#low"),
            ),
            "local_offline": LocalHeuristicPlannerProvider(),
        }
        cb_cfg = config.providers_raw.get("circuit_breaker", {})
        self.governor = HardwareAndCostGovernor(data_dir=self.data_dir)
        self.router = ModelRouter(
            providers,
            priority=list(config.providers_raw.get("default_priority", ["gemini", "openai_compatible", "opencode", "local_offline"])),
            offline_only=config.offline_only,
            allow_cloud_for_private=config.allow_cloud_for_private_data,
            failure_threshold=int(cb_cfg.get("failure_threshold", 3)),
            cooldown_seconds=float(cb_cfg.get("cooldown_seconds", 30.0)),
            governor=self.governor,
        )
        register_document_tools(
            self.registry,
            sandbox=self.sandbox,
            learning=self.learning,
            retriever=self.rag_retriever,
            router=self.router,
        )

        self.planner = CognitivePlanner(self.router, self.registry)
        self.executor = SafeToolExecutor(
            registry=self.registry,
            policy=self.policy,
            locks=self.locks,
            audit=self.audit,
            event_bus=self.event_bus,
            metrics=self.metrics,
        )
        self.session = SessionState(mode=config.operating_mode)
        self.supervisor = SupervisorAgent(executor=self.executor, locks=self.locks, event_bus=self.event_bus)
        self.hermes = HermesCoreEngine(
            store=self.store,
            ingestion=self.rag_ingestion,
            retriever=self.rag_retriever,
            supervisor=self.supervisor,
            profile_path=self.data_dir / "user_profile.json",
            seed_defaults=True,
        )
        self.world_model = DeepWorldModelEngine(
            data_dir=self.data_dir,
            learning=self.learning,
            retriever=self.rag_retriever,
            hermes=self.hermes,
            router=self.router,
        )
        register_hermes_tools(self.registry, engine=self.hermes)
        register_batch_tools(self.registry, executor=self.executor)
        self.google_flow_manager = register_google_flow_tools(
            self.registry,
            sandbox=self.sandbox,
            capture_service=self.capture,
            secrets=self.secrets,
            router=self.router,
            hermes=self.hermes,
            learning=self.learning,
            event_bus=self.event_bus,
            cancel_token=self.cancel_token,
        )

        def _facts() -> list[WorldFact]:
            hw = collect_fast_world_facts()
            return [
                WorldFact(key="ram_used_pct", value=hw["ram_used_pct"], source="psutil"),
                WorldFact(key="disk_free_gb", value=hw["disk_free_gb"], source="shutil"),
                WorldFact(key="offline_only", value=self.router.offline_only, source="config"),
            ]

        self.orchestrator = MissionOrchestrator(
            session=self.session,
            router=self.router,
            planner=self.planner,
            executor=self.executor,
            event_bus=self.event_bus,
            fact_provider=_facts,
            task_persister=self.store.save_task,
            learning=self.learning,
            hermes=self.hermes,
            store=self.store,
            world_model=self.world_model,
            voice=self.voice,
        )
        self.scheduler = PersistentScheduler(
            store=self.store,
            event_bus=self.event_bus,
            quiet_hours=config.quiet_hours,
            rule_evaluator=self._eval_health_rule,
        )
        self.memory_lifecycle = MemoryLifecycleEngine(
            store=self.store,
            retriever=self.rag_retriever,
            world_model=self.world_model,
            scheduler=self.scheduler,
        )
        self.adaptive_learner = AdaptivePolicyLearner(
            data_dir=self.data_dir,
            learning=self.learning,
            world_model=self.world_model,
        )
        self.realtime_adapter = RealtimeAdaptationEngine(
            data_dir=self.data_dir,
            adaptive_learner=self.adaptive_learner,
            learning=self.learning,
            hermes=self.hermes,
            voice=self.voice,
            event_bus=self.event_bus,
            audit=self.audit,
        )
        self.orchestrator.governor = self.governor
        self.orchestrator.adaptive_learner = self.adaptive_learner
        self.inquiry_engine = register_intelligence_suite(
            self.registry,
            sandbox=self.sandbox,
            world_model=self.world_model,
            repo_root=config.repo_root,
            paper_engine=self.paper_trading,
            learning=self.learning,
            retriever=self.rag_retriever,
            router=self.router,
            executor=self.executor,
            scheduler=self.scheduler,
            hermes=self.hermes,
            supervisor=self.supervisor,
            store=self.store,
            metrics=self.metrics,
            governor=self.governor,
            memory_lifecycle=self.memory_lifecycle,
            adaptive_learner=self.adaptive_learner,
            capture_service=self.capture,
            voice=self.voice,
            cancel_token=self.cancel_token,
            event_bus=self.event_bus,
            offline_only=config.offline_only,
            realtime_adapter=self.realtime_adapter,
        )
        self.self_improver = getattr(self.inquiry_engine, "self_improver", None)
        self.orchestrator.self_improver = self.self_improver
        self.reconcile_report = self.orchestrator.startup_reconcile(self.store.load_tasks())

    def _ensure_api_token(self) -> str:
        tok = self.secrets.get_secret("JARVIS_LOCAL_API_TOKEN")
        if not tok:
            tok = secrets.token_urlsafe(32)
            try:
                self.secrets.set_secret("JARVIS_LOCAL_API_TOKEN", tok)
            except Exception:
                pass
        return tok

    def _eval_health_rule(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        hw = collect_real_hardware_telemetry()
        min_free = float(payload.get("min_free_gb", 5.0))
        if hw["disk_c"]["free_gb"] < min_free:
            return {"severity": "warning", "disk_free_gb": hw["disk_c"]["free_gb"], "min_free_gb": min_free}
        return None

    def run_doctor(self) -> dict[str, Any]:
        hw = collect_real_hardware_telemetry()
        return {
            "version": "2.0.0",
            "mode": self.session.mode.value,
            "offline_only": self.config.offline_only,
            "sqlite_schema": self.store.schema_version,
            "tools_registered": len(self.registry.list_specs()),
            "specialists_count": len(self.supervisor.specialists),
            "providers": self.router.circuit_status(),
            "voice": self.voice.status(),
            "async_performance": self.voice.async_profiler.snapshot(),
            "hardware": hw,
            "resource_governor": self.governor.snapshot(),
            "perception_health": self.perception.health_snapshot(),
            "reconciled_tasks": self.reconcile_report,
        }

    def start_live_voice(self) -> bool:
        if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            self.perception.start_background()
        if (
            not self.config.voice_enabled
            or self.config.offline_only
            or os.environ.get("QT_QPA_PLATFORM") == "offscreen"
        ):
            return False
        if not self.voice.devices.get("available"):
            return False
        if getattr(self, "google_flow_manager", None) is not None:
            try:
                self.google_flow_manager.shutdown()
            except Exception:
                pass
        if self.live_voice is not None:
            return True
        from jarvis.voice.live_session import LiveVoiceBridge

        p_cfg = self.config.providers_raw.get("providers", {})
        gem_cfg = p_cfg.get("gemini", {})
        live_model = gem_cfg.get("live_model", "gemini-3.8-live")
        thinking_level = gem_cfg.get("thinking_level", "low")
        self.live_voice = LiveVoiceBridge(self, model=live_model, thinking_level=thinking_level)
        self.live_voice.start()
        return True

    def shutdown(self) -> None:
        if getattr(self, "google_flow_manager", None) is not None:
            try:
                self.google_flow_manager.shutdown()
            except Exception:
                pass
        if self.live_voice is not None:
            try:
                self.live_voice.stop()
            except Exception:
                pass
        try:
            self.perception.stop()
        except Exception:
            pass
        try:
            self.meet_participant.close()
        except Exception:
            pass
        if getattr(self, "inquiry_engine", None) is not None and self.inquiry_engine.active:
            try:
                self.inquiry_engine.stop_session("Apagado limpio del sistema")
            except Exception:
                pass
        self.orchestrator.stop_all("Apagado limpio del sistema")
        self.orchestrator.shutdown()
        self.scheduler.stop()
        oc = self.router.providers.get("opencode")
        if isinstance(oc, OpenCodeProvider):
            oc.shutdown()
        for prov in self.router.providers.values():
            if hasattr(prov, "close"):
                try:
                    prov.close()
                except Exception:
                    pass
        self.store.close()


def build_runtime(repo_root: Path | None = None, *, offline: bool | None = None) -> JarvisRuntime:
    cfg = load_config(repo_root, offline_override=offline)
    return JarvisRuntime(cfg)
