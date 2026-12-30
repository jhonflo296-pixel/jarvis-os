from __future__ import annotations

import base64
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis.core.contracts import (
    DataSensitivity,
    Intent,
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskStatus,
    ToolSpec,
    UserRequest,
    VerificationResult,
)
from jarvis.core.orchestrator import MissionOrchestrator
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.core.state import BoundedEventBus, ResourceLockManager, SessionState
from jarvis.execution.executor import SafeToolExecutor
from jarvis.observability.metrics import MetricsRegistry
from jarvis.providers.llm import LocalHeuristicPlannerProvider
from jarvis.security.approvals import ApprovalManager
from jarvis.security.audit import AuditLog
from jarvis.security.policy import DeterministicPolicyEngine
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

# Valid minimal 1x1 JPEG bytes for synthetic screenshot tests (no real capture ever needed)
_TINY_JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_TINY_JPEG_B64 = base64.b64encode(_TINY_JPEG_BYTES).decode("ascii")


class _MockVisionAnalyzeProvider:
    """Mock multimodal provider implementing `VisionProvider.analyze_image`."""

    name = "mock_vision"
    kind = "cloud"
    supports_vision = True

    def __init__(self, reply_text: str = "En el botón rojo de la parte superior aparece el texto «STOP».") -> None:
        self.reply_text = reply_text
        self.vision_calls: list[dict[str, Any]] = []
        self.text_calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def analyze_image(
        self,
        image_bytes: bytes,
        prompt: str,
        *,
        system: str = "",
        mime_type: str = "image/jpeg",
        timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        self.vision_calls.append(
            {
                "image_bytes": image_bytes,
                "prompt": prompt,
                "system": system,
                "mime_type": mime_type,
                "timeout_s": timeout_s,
            }
        )
        return {"ok": True, "provider": self.name, "text": self.reply_text}

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.text_calls.append({"prompt": prompt, "system": system, "json_schema": json_schema})
        if json_schema is not None:
            return {"ok": True, "provider": self.name, "json": {"goal": "chat", "steps": []}, "text": '{"steps": []}'}
        return {"ok": True, "provider": self.name, "text": "Respuesta conversacional directa."}


class _MockGenerateImageProvider:
    """Mock provider accepting `image_b64` directly in `generate(...)`."""

    name = "mock_gen_vision"
    kind = "cloud"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        image_b64: str = "",
        mime_type: str = "image/jpeg",
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "system": system, "image_b64": image_b64, "mime_type": mime_type})
        return {"ok": True, "provider": self.name, "text": "Botón rojo superior detectado: STOP."}


class _FixedPlanPlanner(CognitivePlanner):
    """Test double that returns a deterministic Intent and Plan without invoking external LLMs."""

    def __init__(
        self,
        router: ModelRouter,
        registry: InMemoryToolRegistry,
        *,
        fixed_intent: Intent | None = None,
        fixed_steps: list[PlanStep] | None = None,
    ) -> None:
        super().__init__(router, registry)
        self._fixed_intent = fixed_intent
        self._fixed_steps = fixed_steps

    def classify_intent(self, text: str) -> Intent:
        if self._fixed_intent is not None:
            return self._fixed_intent
        return super().classify_intent(text)

    def try_fast_build_plan(self, task_id: str, goal: str) -> Plan | None:
        if self._fixed_steps is not None:
            return Plan(task_id=task_id, goal=goal, steps=list(self._fixed_steps))
        return super().try_fast_build_plan(task_id, goal)

    def build_plan(
        self,
        task_id: str,
        goal: str,
        context: dict[str, Any],
        *,
        sensitivity: DataSensitivity = DataSensitivity.WORKSPACE,
    ) -> Plan:
        if self._fixed_steps is not None:
            return Plan(task_id=task_id, goal=goal, steps=list(self._fixed_steps))
        return super().build_plan(task_id, goal, context, sensitivity=sensitivity)


def _make_orchestrator(
    tmp_path: Path,
    *,
    providers: dict[str, Any] | None = None,
    priority: list[str] | None = None,
    offline_only: bool = True,
    screen_consent: ScreenShareConsent | None = None,
    fixed_intent: Intent | None = None,
    fixed_steps: list[PlanStep] | None = None,
) -> tuple[MissionOrchestrator, InMemoryToolRegistry, ApprovalManager, ModelRouter]:
    sb = PathSandbox(allowed_roots=[tmp_path])
    approvals = ApprovalManager(ttl_seconds=60)
    policy = DeterministicPolicyEngine(sandbox=sb, approvals=approvals)
    registry = InMemoryToolRegistry()
    locks = ResourceLockManager()
    audit = AuditLog()
    bus = BoundedEventBus()
    metrics = MetricsRegistry()
    executor = SafeToolExecutor(
        registry=registry,
        policy=policy,
        locks=locks,
        audit=audit,
        event_bus=bus,
        metrics=metrics,
    )
    provs = dict(providers or {"local_offline": LocalHeuristicPlannerProvider()})
    if "local_offline" not in provs:
        provs["local_offline"] = LocalHeuristicPlannerProvider()
    prio = list(priority or list(provs.keys()))
    router = ModelRouter(
        provs,
        priority=prio,
        offline_only=offline_only,
        allow_cloud_for_private=False,
        screen_consent=screen_consent,
    )
    if fixed_intent is not None or fixed_steps is not None:
        planner: CognitivePlanner = _FixedPlanPlanner(
            router,
            registry,
            fixed_intent=fixed_intent,
            fixed_steps=fixed_steps,
        )
    else:
        planner = CognitivePlanner(router, registry)
    session = SessionState(mode=OperatingMode.OPERATOR)
    orch = MissionOrchestrator(
        session=session,
        router=router,
        planner=planner,
        executor=executor,
        event_bus=bus,
    )
    return orch, registry, approvals, router


def _sample_screen_payload(*, include_screenshot: bool, consent_active: bool) -> dict[str, Any]:
    return {
        "ok": True,
        "blocked": False,
        "reason": "",
        "window_title": "NOVA — Panel Principal",
        "ocr_text": "NOVA LIVE\nSTOP\nPausar\nEnviar mensaje",
        "screen_size": {"width": 1920, "height": 1080},
        "uia_elements": [
            {
                "name": "STOP",
                "automation_id": "btnStop",
                "control_type": "ControlType.Button",
                "role": "Button",
                "rect": {"x": 910, "y": 14, "w": 92, "h": 34},
                "v_region": "top",
                "h_region": "center",
                "region": "top-center",
                "is_interactive": True,
                "is_password": False,
            },
            {
                "name": "ClaveSecreta123",
                "automation_id": "txtPass",
                "control_type": "ControlType.Edit",
                "role": "Edit",
                "rect": {"x": 500, "y": 20, "w": 200, "h": 30},
                "v_region": "top",
                "h_region": "left",
                "region": "top-left",
                "is_interactive": True,
                "is_password": True,
            },
            {
                "name": "Enviar",
                "automation_id": "btnSend",
                "control_type": "ControlType.Button",
                "role": "Button",
                "rect": {"x": 1750, "y": 1010, "w": 110, "h": 40},
                "v_region": "bottom",
                "h_region": "right",
                "region": "bottom-right",
                "is_interactive": True,
                "is_password": False,
            },
        ],
        "screen_consent_active": consent_active,
        "screenshot_included": include_screenshot,
        "screenshot_b64": _TINY_JPEG_B64 if include_screenshot else "",
        "screenshot_mime": "image/jpeg",
        "capture_path": "",
        "capture_meta": {
            "ok": True,
            "width": 1920,
            "height": 1080,
            "window_title": "NOVA — Panel Principal",
            "ocr_text": "NOVA LIVE\nSTOP\nPausar\nEnviar mensaje",
        },
        "uia": {
            "found": True,
            "window_title": "NOVA — Panel Principal",
            "controls": [
                {
                    "name": "STOP",
                    "automation_id": "btnStop",
                    "control_type": "ControlType.Button",
                    "rect": {"x": 910, "y": 14, "w": 92, "h": 34},
                }
            ],
        },
    }


# ---------------------------------------------------------------------------
# 1. Multimodal Screen Q&A + Screen Consent Privacy Enforcement
# ---------------------------------------------------------------------------


def test_multimodal_screen_qa_uses_screenshot_and_returns_direct_grounded_answer(tmp_path: Path) -> None:
    consent = ScreenShareConsent()
    consent.grant()
    vision = _MockVisionAnalyzeProvider(
        reply_text="El botón rojo en la parte superior muestra el texto «STOP»."
    )
    orch, reg, _apr, _router = _make_orchestrator(
        tmp_path,
        providers={"mock_vision": vision},
        priority=["mock_vision", "local_offline"],
        offline_only=False,
        screen_consent=consent,
        fixed_steps=[
            PlanStep(
                step_id="s1",
                title="Analizar pantalla actual",
                tool_name="analyze_screen_and_uia",
                arguments={"with_ocr": True},
            )
        ],
    )
    try:
        reg.register(
            ToolSpec(name="analyze_screen_and_uia", description="screen", risk_level=RiskLevel.R0),
            lambda _a: _sample_screen_payload(include_screenshot=True, consent_active=True),
            lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="uia_or_capture_ocr"),
        )
        goal = "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior."
        task = orch.run_mission(UserRequest(text=goal))

        assert task.status == TaskStatus.SUCCEEDED
        assert "STOP" in task.response_text
        assert "Misión completada" not in task.response_text
        assert len(vision.vision_calls) == 1
        assert vision.vision_calls[0]["image_bytes"] == _TINY_JPEG_BYTES
        assert "STOP" in vision.vision_calls[0]["prompt"]
        # Password element must never be leaked into multimodal prompt
        assert "ClaveSecreta123" not in vision.vision_calls[0]["prompt"]
    finally:
        orch.shutdown()


def test_router_screen_qa_enforces_consent_revocation_and_supports_generate_and_gemini_http(tmp_path: Path) -> None:
    # 1) Consent OFF -> cloud provider NEVER invoked
    consent = ScreenShareConsent()
    gen_vision = _MockGenerateImageProvider()
    router = ModelRouter(
        {"mock_gen_vision": gen_vision, "local_offline": LocalHeuristicPlannerProvider()},
        priority=["mock_gen_vision", "local_offline"],
        offline_only=False,
        screen_consent=consent,
    )
    res_denied = router.route_screen_qa("¿Qué dice el botón rojo?", image_b64=_TINY_JPEG_B64)
    assert res_denied["ok"] is False
    assert res_denied.get("consent_required") is True
    assert len(gen_vision.calls) == 0

    # 2) Consent ON -> generate(..., image_b64=...) succeeds
    consent.grant()
    res_ok = router.route_screen_qa("¿Qué dice el botón rojo?", image_b64=_TINY_JPEG_B64)
    assert res_ok["ok"] is True
    assert res_ok["multimodal"] is True
    assert "STOP" in res_ok["text"]
    assert len(gen_vision.calls) == 1

    # 3) Mid-call revocation -> response discarded!
    class _RevokingProvider:
        name = "revoker"
        kind = "cloud"

        def is_available(self) -> bool:
            return True

        def analyze_image(self, _img: bytes, _prompt: str) -> dict[str, Any]:
            consent.revoke()
            return {"ok": True, "text": "No debería devolverse"}

    r_rev = ModelRouter(
        {"revoker": _RevokingProvider()},
        priority=["revoker"],
        offline_only=False,
        screen_consent=consent,
    )
    res_rev = r_rev.route_screen_qa("¿Qué ves?", image_bytes=_TINY_JPEG_BYTES)
    assert res_rev["ok"] is False
    assert res_rev.get("consent_required") is True

    # 4) Built-in Gemini Interactions inline-image adapter via capture_path
    img_file = tmp_path / "shot.jpg"
    img_file.write_bytes(_TINY_JPEG_BYTES)
    captured_posts: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "El botón rojo superior dice STOP."}],
                    }
                ]
            }

    class _FakeHttp:
        def post(self, url: str, headers: dict[str, str], json: dict[str, Any], timeout: float) -> _FakeResp:
            captured_posts.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return _FakeResp()

    class _FakeSecrets:
        def get_secret(self, name: str) -> str | None:
            return "fake-key" if name == "GEMINI_API_KEY" else None

    class _StubGemini:
        name = "gemini"
        kind = "cloud"
        api_base = "https://generativelanguage.googleapis.com"
        model = "gemini-2.5-flash"
        _secrets = _FakeSecrets()
        _http = _FakeHttp()

        def is_available(self) -> bool:
            return True

        def generate(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            raise AssertionError("Text-only generate should not be called for multimodal screen Q&A")

    consent.grant()
    r_gem = ModelRouter(
        {"gemini": _StubGemini()},
        priority=["gemini"],
        offline_only=False,
        screen_consent=consent,
    )
    res_gem = r_gem.route_screen_qa("¿Qué dice el botón rojo?", image_path=img_file)
    assert res_gem["ok"] is True
    assert "STOP" in res_gem["text"]
    assert len(captured_posts) == 1
    content_blocks = captured_posts[0]["json"]["input"][0]["content"]
    assert content_blocks[0]["type"] == "image"
    assert content_blocks[0]["mime_type"] == "image/jpeg"
    assert content_blocks[0]["data"] == _TINY_JPEG_B64


# ---------------------------------------------------------------------------
# 2. Offline Grounded UIA/OCR Q&A (Enriched + Legacy Formats) & Privacy Block
# ---------------------------------------------------------------------------


def test_offline_uia_ocr_screen_qa_grounds_top_button_and_notes_color_limit_honestly(tmp_path: Path) -> None:
    orch, reg, _apr, _router = _make_orchestrator(
        tmp_path,
        offline_only=True,
        fixed_steps=[
            PlanStep(
                step_id="s1",
                title="Analizar pantalla",
                tool_name="analyze_screen_and_uia",
                arguments={"with_ocr": True},
            )
        ],
    )
    try:
        reg.register(
            ToolSpec(name="analyze_screen_and_uia", description="screen", risk_level=RiskLevel.R0),
            lambda _a: _sample_screen_payload(include_screenshot=False, consent_active=False),
            lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="uia_or_capture_ocr"),
        )
        goal = "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior."
        task = orch.run_mission(UserRequest(text=goal))

        assert task.status == TaskStatus.SUCCEEDED
        assert "Misión completada" not in task.response_text
        # Must ground the top button STOP and exclude bottom Enviar & masked password
        assert "STOP" in task.response_text
        assert "Enviar" not in task.response_text.split("Texto OCR")[0]
        assert "ClaveSecreta123" not in task.response_text
        # Must honestly note that color 'rojo' cannot be visually confirmed from UIA/OCR alone
        low = task.response_text.lower()
        assert "rojo" in low
        assert "no puedo confirmar" in low
    finally:
        orch.shutdown()


def test_offline_screen_qa_computes_regions_from_legacy_capture_meta_and_uia_rects(tmp_path: Path) -> None:
    orch, reg, _apr, _router = _make_orchestrator(
        tmp_path,
        offline_only=True,
        fixed_steps=[
            PlanStep(
                step_id="s1",
                title="Analizar pantalla legacy",
                tool_name="analyze_screen_and_uia",
                arguments={"with_ocr": True},
            )
        ],
    )
    try:
        legacy_out = {
            "ok": True,
            "capture_meta": {
                "ok": True,
                "width": 1920,
                "height": 1080,
                "window_title": "Consola NOVA",
                "ocr_text": "DETENER\nAceptar",
            },
            "uia": {
                "found": True,
                "window_title": "Consola NOVA",
                "controls": [
                    {
                        "name": "DETENER",
                        "automation_id": "stopBtn",
                        "control_type": "ControlType.Button",
                        "rect": {"x": 880, "y": 16, "w": 110, "h": 32},
                    },
                    {
                        "name": "Aceptar",
                        "automation_id": "okBtn",
                        "control_type": "ControlType.Button",
                        "rect": {"x": 1700, "y": 980, "w": 100, "h": 36},
                    },
                ],
            },
        }
        reg.register(
            ToolSpec(name="analyze_screen_and_uia", description="screen", risk_level=RiskLevel.R0),
            lambda _a: legacy_out,
            lambda _a, out: VerificationResult(verified=bool(out.get("ok")), strategy="uia_or_capture_ocr"),
        )
        task = orch.run_mission(
            UserRequest(text="Mira la pantalla y dime qué texto tiene el botón de la parte superior.")
        )
        assert task.status == TaskStatus.SUCCEEDED
        assert "DETENER" in task.response_text
        assert "Misión completada" not in task.response_text
    finally:
        orch.shutdown()


def test_blocked_or_empty_screen_observation_reports_failure_truthfully(tmp_path: Path) -> None:
    orch, reg, _apr, _router = _make_orchestrator(
        tmp_path,
        offline_only=True,
        fixed_steps=[
            PlanStep(
                step_id="s1",
                title="Analizar pantalla bloqueada",
                tool_name="analyze_screen_and_uia",
                arguments={"with_ocr": True},
            )
        ],
    )
    try:
        reg.register(
            ToolSpec(name="analyze_screen_and_uia", description="screen", risk_level=RiskLevel.R0),
            lambda _a: {"ok": False, "blocked": True, "reason": "Ventana privada KeePass visible."},
            lambda _a, out: VerificationResult(
                verified=not bool(out.get("blocked")),
                strategy="privacy_gate",
                message=str(out.get("reason") or ""),
            ),
        )
        t_blocked = orch.run_mission(UserRequest(text="¿Qué ves en mi pantalla?"))
        assert t_blocked.status == TaskStatus.FAILED
        assert t_blocked.error is not None
        assert t_blocked.error.code == "OBSERVATION_BLOCKED"
        assert "KeePass" in t_blocked.response_text

        # Empty failed observation even without a verifier must still fail truthfully
        reg.register(
            ToolSpec(name="capture_screen", description="capture", risk_level=RiskLevel.R0),
            lambda _a: {"capture_ok": False, "window_title": "", "ocr_text": "", "uia_elements": [], "reason": "Sin monitor"},
        )
        orch_empty, reg_empty, _a2, _r2 = _make_orchestrator(
            tmp_path / "empty",
            offline_only=True,
            fixed_steps=[PlanStep(step_id="s1", title="Capturar pantalla", tool_name="capture_screen")],
        )
        try:
            reg_empty.register(
                ToolSpec(name="capture_screen", description="capture", risk_level=RiskLevel.R0),
                lambda _a: {
                    "capture_ok": False,
                    "window_title": "",
                    "ocr_text": "",
                    "uia_elements": [],
                    "reason": "Sin monitor activo",
                },
            )
            t_empty = orch_empty.run_mission(UserRequest(text="Mira la pantalla actual."))
            assert t_empty.status == TaskStatus.FAILED
            assert t_empty.error is not None
            assert t_empty.error.code == "EMPTY_SCREEN_OBSERVATION"
        finally:
            orch_empty.shutdown()
    finally:
        orch.shutdown()


# ---------------------------------------------------------------------------
# 3. Verified Calculator UI Response Formatting
# ---------------------------------------------------------------------------


def test_verified_calculator_operation_formats_grounded_result(tmp_path: Path) -> None:
    orch, reg, _apr, _router = _make_orchestrator(
        tmp_path,
        offline_only=True,
        fixed_steps=[
            PlanStep(
                step_id="s1",
                title="Calcular 17 * 23 en Calculadora",
                tool_name="operate_desktop_app",
                arguments={"app": "calculadora", "action": "calculate", "expression": "17 * 23"},
            )
        ],
    )
    try:
        calc_out = {
            "ok": True,
            "verified": True,
            "status": "completed",
            "app": "calculadora",
            "action": "calculate",
            "window_title": "Calculadora",
            "expression": "17 * 23",
            "display_raw": "La pantalla muestra 391",
            "display_value": "391",
            "verified_result": "391",
            "verification_method": "uia_readback",
            "summary_es": "Calculadora verificada: 17 * 23 = 391.",
        }
        reg.register(
            ToolSpec(name="operate_desktop_app", description="ui op", risk_level=RiskLevel.R1),
            lambda _a: calc_out,
            lambda _a, out: VerificationResult(
                verified=bool(out.get("ok") and out.get("verified")),
                strategy="uia_readback",
                evidence={"verified_result": out.get("verified_result")},
            ),
        )
        task = orch.run_mission(UserRequest(text="Usa la Calculadora para calcular 17 por 23."))
        assert task.status == TaskStatus.SUCCEEDED
        assert "391" in task.response_text
        assert "Calculadora de Windows" in task.response_text
        assert "verificado en pantalla" in task.response_text.lower()
        assert "Misión completada" not in task.response_text
    finally:
        orch.shutdown()


# ---------------------------------------------------------------------------
# 4. Truthful Status & Anti-False-Success Guards
# ---------------------------------------------------------------------------


def test_requires_tools_with_empty_plan_fails_truthfully_never_falls_back_to_chat(tmp_path: Path) -> None:
    vision_chat = _MockVisionAnalyzeProvider()
    orch, _reg, _apr, _router = _make_orchestrator(
        tmp_path,
        providers={"mock_vision": vision_chat},
        priority=["mock_vision", "local_offline"],
        offline_only=False,
        fixed_intent=Intent(
            name="task_execution",
            goal="Usa la Calculadora para calcular 17 por 23.",
            requires_tools=True,
        ),
        fixed_steps=[],
    )
    try:
        task = orch.run_mission(UserRequest(text="Usa la Calculadora para calcular 17 por 23."))
        assert task.status == TaskStatus.FAILED
        assert task.error is not None
        assert task.error.code == "NO_EXECUTABLE_PLAN"
        assert "no pude planificar ni ejecutar" in task.response_text.lower()
        # Must NOT have fallen back to chat LLM
        assert len(vision_chat.text_calls) == 0
    finally:
        orch.shutdown()


def test_explicit_app_action_with_empty_plan_fails_even_if_intent_marked_false(tmp_path: Path) -> None:
    vision_chat = _MockVisionAnalyzeProvider()
    orch, _reg, _apr, _router = _make_orchestrator(
        tmp_path,
        providers={"mock_vision": vision_chat},
        priority=["mock_vision", "local_offline"],
        offline_only=False,
        fixed_intent=Intent(
            name="conversation",
            goal="Usa la Calculadora para calcular 17 por 23.",
            requires_tools=False,
        ),
        fixed_steps=[],
    )
    try:
        task = orch.run_mission(UserRequest(text="Usa la Calculadora para calcular 17 por 23."))
        assert task.status == TaskStatus.FAILED
        assert task.error is not None
        assert task.error.code == "NO_EXECUTABLE_PLAN"
        assert len(vision_chat.text_calls) == 0
    finally:
        orch.shutdown()


@pytest.mark.parametrize(
    ("tool_output", "expected_status"),
    [
        (
            {
                "ok": False,
                "verified": False,
                "status": "focus_failed",
                "error": "No se pudo enfocar la ventana Calculadora.",
            },
            TaskStatus.FAILED,
        ),
        (
            {
                "ok": True,
                "verified": False,
                "status": "verification_failed",
                "error": "El display leyó 0 en vez de 391.",
            },
            TaskStatus.FAILED,
        ),
        (
            {
                "ok": True,
                "status": "completed",
                # Missing verified=True on strict UI tool without verifier must NOT falsely succeed
            },
            TaskStatus.FAILED,
        ),
        (
            {
                "ok": False,
                "verified": False,
                "status": "cancelled",
                "error": "Cancelado por señal STOP.",
            },
            TaskStatus.CANCELLED,
        ),
        (
            {
                "ok": False,
                "verified": False,
                "status": "paused_human_takeover",
                "error": "Usuario tomó el control del mouse.",
            },
            TaskStatus.INTERRUPTED,
        ),
    ],
)
def test_unverified_failed_cancelled_or_takeover_ui_step_never_marks_succeeded(
    tmp_path: Path,
    tool_output: dict[str, Any],
    expected_status: TaskStatus,
) -> None:
    orch, reg, _apr, _router = _make_orchestrator(
        tmp_path,
        offline_only=True,
        fixed_steps=[
            PlanStep(
                step_id="s1",
                title="Operar Calculadora",
                tool_name="operate_desktop_app",
                arguments={"app": "calculadora", "action": "calculate", "expression": "17 * 23"},
            )
        ],
    )
    try:
        # Register WITHOUT a verifier to prove orchestrator's own anti-false-success guard holds independently
        reg.register(
            ToolSpec(name="operate_desktop_app", description="ui op", risk_level=RiskLevel.R1),
            lambda _a: dict(tool_output),
        )
        task = orch.run_mission(UserRequest(text="Usa la Calculadora para calcular 17 por 23."))
        assert task.status == expected_status
        assert task.status != TaskStatus.SUCCEEDED
        assert "s1" not in task.completed_steps
    finally:
        orch.shutdown()


# ---------------------------------------------------------------------------
# 5. Preservation: Pure Conversation Fast-Path, STOP, Approvals & Modularity
# ---------------------------------------------------------------------------


def test_pure_conversation_fastpath_stop_approvals_and_modularity_preserved(tmp_path: Path) -> None:
    # Modularity invariant: run_mission <= 95 lines
    lines, _ = inspect.getsourcelines(MissionOrchestrator.run_mission)
    assert len(lines) <= 95, f"run_mission grew too large: {len(lines)} lines"

    chat_prov = _MockVisionAnalyzeProvider()
    orch, reg, approvals, _router = _make_orchestrator(
        tmp_path,
        providers={"mock_vision": chat_prov},
        priority=["mock_vision", "local_offline"],
        offline_only=False,
    )
    try:
        # 1) Pure conversational & negated screen prompts stay fast SUCCEEDED with 1 LLM call
        for prompt in (
            "Hola, ¿cómo estás?",
            "Solo responde: ¿qué ajustes recomiendas para mejorar tu conversación y tu control del escritorio?",
            "No mires la pantalla ni captures nada, solo responde: ¿qué es Python?",
        ):
            chat_prov.text_calls.clear()
            t = orch.run_mission(UserRequest(text=prompt))
            assert t.status == TaskStatus.SUCCEEDED, f"Failed for {prompt!r}: {t.response_text}"
            assert len(chat_prov.text_calls) == 1
            assert chat_prov.text_calls[0]["json_schema"] is None

        # 2) STOP command cancels immediately
        t_stop = orch.run_mission(UserRequest(text="detente"))
        assert t_stop.status == TaskStatus.CANCELLED
        assert t_stop.cancelled is True

        # 3) R2 approval gate preserved
        target = tmp_path / "protected.txt"
        target.write_text("hola", encoding="utf-8")
        reg.register(
            ToolSpec(name="delete_file", description="delete", risk_level=RiskLevel.R2),
            lambda a: Path(a["path"]).unlink() or {"deleted": a["path"]},
            lambda a, _o: VerificationResult(verified=not Path(a["path"]).exists(), strategy="file_absent"),
        )
        t_del = orch.run_mission(UserRequest(text=f"elimina '{target}'"))
        assert t_del.status == TaskStatus.AWAITING_APPROVAL
        assert target.exists()
        assert t_del.pending_approval is not None
        grant = approvals.decide(t_del.pending_approval.approval_id, approve=True)
        assert grant is not None
        t_done = orch.resume_with_approval(t_del.task_id, grant.approval_id)
        assert t_done is not None and t_done.status == TaskStatus.SUCCEEDED
        assert not target.exists()

        # Quick JSON sanity on persisted task state
        serialized = json.dumps(t_done.model_dump(mode="json"))
        assert '"status": "succeeded"' in serialized
    finally:
        orch.shutdown()
