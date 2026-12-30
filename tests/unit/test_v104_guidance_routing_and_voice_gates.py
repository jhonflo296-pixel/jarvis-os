from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.app import build_runtime
from jarvis.core.contracts import PlanStep, RiskLevel, ToolSpec
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.core.screen_consent import ScreenShareConsent
from jarvis.providers.llm import (
    LocalHeuristicPlannerProvider,
    _filter_negated_steps,
    extract_negated_action_categories,
    infer_guidance_preferred_shape,
    is_pure_consultation_request,
    parse_screen_guidance_request,
)
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.voice.audio import VoiceSubsystem
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    (root / "configs").mkdir(parents=True, exist_ok=True)
    for fname in ("defaults.json", "permissions.json", "providers.json"):
        shutil.copy2(REPO_ROOT / "configs" / fname, root / "configs" / fname)
    return root


class _CountingRouter(ModelRouter):
    """Spy router verifying 0 planner LLM round-trips on deterministic fast-paths."""

    def __init__(self) -> None:
        super().__init__({}, priority=[], offline_only=True)
        self.llm_calls: list[str] = []

    def route_and_generate(self, prompt: str, **_kwargs: Any) -> dict[str, Any]:
        self.llm_calls.append(prompt)
        return {"ok": False, "error": "should_not_call_llm"}


def _make_planner(*tool_names: str) -> tuple[CognitivePlanner, _CountingRouter, LocalHeuristicPlannerProvider]:
    reg = InMemoryToolRegistry()
    for tname in tool_names:
        reg.register(
            ToolSpec(
                name=tname,
                description=f"Stub {tname}",
                risk_level=RiskLevel.R0,
                parameters_schema={},
            ),
            lambda _args: {"ok": True},
        )
    router = _CountingRouter()
    planner = CognitivePlanner(router, reg)
    return planner, router, LocalHeuristicPlannerProvider()


class _EventCollector:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> None:
        self.events.append({"topic": topic, **(payload or {})})

    def subscribe(self, _topic: str, _cb: Any) -> int:
        return 1

    def unsubscribe(self, _sub_id: int) -> None:
        return None


def _make_stub_voice_runtime(
    tmp_path: Path,
    *,
    guide_handler: Any = None,
    screen_enabled: bool = True,
    grant_screen_consent: bool = True,
) -> tuple[SimpleNamespace, _EventCollector, list[dict[str, Any]]]:
    bus = _EventCollector()
    guide_calls: list[dict[str, Any]] = []
    reg = InMemoryToolRegistry()

    def _default_guide(args: dict[str, Any]) -> dict[str, Any]:
        guide_calls.append(dict(args))
        if str(args.get("action") or "show").lower() == "clear":
            return {
                "ok": True,
                "mode": "guide_cleared",
                "cleared": True,
                "marks_drawn": 0,
                "summary_es": "Listo, quité las marcas de la pantalla.",
            }
        return {
            "ok": True,
            "mode": "guide",
            "found": True,
            "uncertain": False,
            "marks_drawn": 1,
            "count": 1,
            "annotations": [{"shape": args.get("preferred_shape", "circle"), "x": 100, "y": 100}],
            "summary_es": "Marqué el elemento en pantalla.",
        }

    reg.register(
        ToolSpec(
            name="guide_on_screen",
            description="Read-only whiteboard guidance",
            risk_level=RiskLevel.R0,
            parameters_schema={},
        ),
        guide_handler or _default_guide,
    )
    voice = VoiceSubsystem(language="es", prefs_path=tmp_path / "voice_prefs.json")
    consent = ScreenShareConsent()
    if grant_screen_consent:
        consent.grant()
    capture = SimpleNamespace(screen_enabled=screen_enabled, is_window_excluded=lambda _t: False)
    perc = SimpleNamespace(
        context_store=SimpleNamespace(paused=False),
        pause=lambda: None,
        emergency_stop=lambda: None,
        resume=lambda: None,
    )
    rt = SimpleNamespace(
        data_dir=tmp_path,
        config=SimpleNamespace(data_dir=tmp_path),
        event_bus=bus,
        voice=voice,
        screen_consent=consent,
        perception=perc,
        capture=capture,
        router=SimpleNamespace(
            offline_only=True,
            allow_cloud_for_private=False,
            screen_cloud_allowed=lambda gen=None: consent.is_active(gen) and capture.screen_enabled,
            screen_share_generation=lambda: consent.generation,
            governor=None,
        ),
        persistent_permissions=SimpleNamespace(is_resource_enabled=lambda _r: True),
        orchestrator=SimpleNamespace(
            planner=CognitivePlanner(_CountingRouter(), reg),
            stop_all=lambda _reason="": {"stopped": True},
        ),
        session=SimpleNamespace(mode="operator"),
        registry=reg,
        store=None,
        logger=None,
        secrets=SimpleNamespace(get_secret=lambda _k: ""),
    )
    return rt, bus, guide_calls


# ---------------------------------------------------------------------------
# 1. Deterministic Zero-LLM Routing: Spanish & English "Where is X" + Shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("goal", "expected_shape"),
    [
        ("¿Dónde está el botón de guardar?", "circle"),
        ("Dónde está la barra de búsqueda", "circle"),
        ("Señálame dónde está Configuración", "circle"),
        ("Muéstrame con una flecha el botón de enviar", "arrow"),
        ("Marca con un círculo el icono de imprimir", "circle"),
        ("Rodea el botón Guardar", "circle"),
        ("Apunta al botón Enviar", "arrow"),
        ("Pon una etiqueta en el menú Archivo", "label"),
        ("Rotula la barra de búsqueda", "label"),
        ("Señala el botón Guardar sin hacer clic", "circle"),
        ("Marca con un recuadro el panel de ajustes", "box"),
        ("Where is the Save button?", "circle"),
        ("Where is the search bar?", "circle"),
        ("Point to the Settings icon", "arrow"),
        ("Point with an arrow to the Send button", "arrow"),
        ("Circle the print icon", "circle"),
        ("Put a label on the File menu", "label"),
        ("Highlight the Save button without clicking", "circle"),
    ],
)
def test_v104_where_is_and_point_prompts_route_zero_llm_to_guide_on_screen_never_clicking(
    goal: str,
    expected_shape: str,
) -> None:
    planner, router, _ = _make_planner(
        "guide_on_screen",
        "interact_with_screen",
        "operate_screen_and_web",
        "operate_desktop_app",
        "analyze_screen_and_uia",
        "send_social_message",
    )

    assert is_pure_consultation_request(goal) is False
    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution", (goal, intent)
    assert intent.requires_tools is True, (goal, intent)

    plan = planner.build_plan("t_guide", goal, {})
    assert router.llm_calls == [], f"Expected 0 planner LLM round-trips for: {goal}"
    assert len(plan.steps) == 1, (goal, plan.steps)
    step = plan.steps[0]
    assert step.tool_name == "guide_on_screen"
    assert step.tool_name not in (
        "interact_with_screen",
        "operate_screen_and_web",
        "operate_desktop_app",
        "keyboard_mouse_action",
        "send_social_message",
    )
    assert step.idempotent is True
    assert step.arguments["action"] == "show"
    assert step.arguments["preferred_shape"] == expected_shape
    assert step.arguments["goal"]


def test_v104_guidance_mark_color_inference_does_not_confuse_target_button_color() -> None:
    req_mark_color = parse_screen_guidance_request("Marca con una flecha roja el botón de guardar")
    assert req_mark_color is not None
    assert req_mark_color["action"] == "show"
    assert req_mark_color["preferred_shape"] == "arrow"
    assert req_mark_color["color"] == "roja"

    req_en_color = parse_screen_guidance_request("Point with a yellow arrow to the Save button")
    assert req_en_color is not None
    assert req_en_color["preferred_shape"] == "arrow"
    assert req_en_color["color"] == "yellow"

    # Color of the UI button itself must NOT be treated as annotation mark color
    req_btn_color = parse_screen_guidance_request("¿Dónde está el botón rojo de guardar?")
    assert req_btn_color is not None
    assert req_btn_color["preferred_shape"] == "circle"
    assert "color" not in req_btn_color

    assert infer_guidance_preferred_shape("rodea el boton") == "circle"
    assert infer_guidance_preferred_shape("apunta con una flecha") == "arrow"
    assert infer_guidance_preferred_shape("rotula el menu") == "label"


# ---------------------------------------------------------------------------
# 2. Clear-Marks Deterministic Zero-LLM Routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "goal",
    [
        "Quita las marcas",
        "Borra las marcas de la pantalla",
        "Limpia la pizarra",
        "Quita los dibujos",
        "Borra las anotaciones",
        "Oculta las marcas",
        "Clear the marks",
        "Remove the annotations",
        "Clear whiteboard",
    ],
)
def test_v104_clear_marks_prompts_route_zero_llm_to_guide_on_screen_clear(goal: str) -> None:
    planner, router, _ = _make_planner("guide_on_screen", "delete_file", "operate_screen_and_web")

    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution", (goal, intent)
    assert intent.requires_tools is True

    plan = planner.build_plan("t_clear", goal, {})
    assert router.llm_calls == []
    assert len(plan.steps) == 1
    assert plan.steps[0].tool_name == "guide_on_screen"
    assert plan.steps[0].arguments == {"action": "clear"}
    assert plan.steps[0].idempotent is True


# ---------------------------------------------------------------------------
# 3. Separation: Visual Q&A, Pure Consultations, Geography, and Negations
# ---------------------------------------------------------------------------


def test_v104_visual_qa_stays_analyze_screen_and_uia_never_guide_on_screen() -> None:
    planner, router, _ = _make_planner("guide_on_screen", "analyze_screen_and_uia")
    goal = "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior."

    assert parse_screen_guidance_request(goal) is None
    intent = planner.classify_intent(goal)
    assert intent.name == "task_execution"
    assert intent.requires_tools is True

    plan = planner.build_plan("t_qa", goal, {})
    assert router.llm_calls == []
    assert len(plan.steps) == 1
    assert plan.steps[0].tool_name == "analyze_screen_and_uia"
    assert plan.steps[0].arguments["with_ocr"] is True
    assert plan.steps[0].arguments["include_screenshot"] is True


@pytest.mark.parametrize(
    "goal",
    [
        "¿Qué capacidades tienes para señalar en pantalla? Responde sin cambiar nada.",
        "No mires la pantalla ni señales nada, solo dime dónde suele estar Guardar",
        "No mires la pantalla ni señales nada, dime dónde suele estar Guardar",
        "¿Dónde está París?",
    ],
)
def test_v104_consultations_screen_negations_and_geography_stay_conversation_zero_steps(goal: str) -> None:
    planner, router, _ = _make_planner("guide_on_screen", "analyze_screen_and_uia", "interact_with_screen")

    assert parse_screen_guidance_request(goal) is None
    intent = planner.classify_intent(goal)
    assert intent.name == "conversation", (goal, intent)
    assert intent.requires_tools is False, (goal, intent)

    plan = planner.build_plan("t_consult", goal, {})
    if is_pure_consultation_request(goal):
        assert router.llm_calls == []
    assert plan.steps == []


def test_v104_negations_allow_readonly_guidance_but_block_clicks_and_preserve_app_negations() -> None:
    planner, router, _ = _make_planner(
        "guide_on_screen",
        "interact_with_screen",
        "operate_screen_and_web",
        "operate_desktop_app",
        "open_application",
        "write_text_file",
    )

    # 1) Read-only guidance allowed while clicks & touching are strictly forbidden
    g_safe = "Señálame dónde está Guardar sin hacer clic ni tocar nada"
    cats = extract_negated_action_categories(g_safe)
    assert "ui_operate" in cats
    assert "screen" not in cats
    assert "any_action" not in cats

    plan_safe = planner.build_plan("t_safe_guide", g_safe, {})
    assert router.llm_calls == []
    assert len(plan_safe.steps) == 1
    assert plan_safe.steps[0].tool_name == "guide_on_screen"
    assert plan_safe.steps[0].arguments["action"] == "show"
    assert "sin hacer clic" not in plan_safe.steps[0].arguments["goal"].lower()

    # Post-plan filter still strips clicking tools if any model proposed them
    mixed = [
        PlanStep(step_id="s1", title="guide", tool_name="guide_on_screen", arguments={"action": "show", "goal": "Guardar"}),
        PlanStep(step_id="s2", title="click", tool_name="interact_with_screen", arguments={"action": "click"}),
        PlanStep(step_id="s3", title="op", tool_name="operate_screen_and_web", arguments={"action": "run"}),
    ]
    filtered = _filter_negated_steps(g_safe, mixed)
    assert [s.tool_name for s in filtered] == ["guide_on_screen"]

    # 2) v100-v101 app open-only negations preserved 100%
    p_np = planner.build_plan("t_np", "Abre Bloc de notas, sin escribir ni guardar nada.", {})
    assert [s.tool_name for s in p_np.steps] == ["open_application"]
    assert "bloc" in str(p_np.steps[0].arguments).lower()

    p_calc = planner.build_plan("t_calc", "Abre la Calculadora, sin pulsar nada ni calcular nada.", {})
    assert [s.tool_name for s in p_calc.steps] == ["open_application"]
    assert "calc" in str(p_calc.steps[0].arguments).lower()

    # 3) Paint drawing stays desktop app operation, NOT screen whiteboard guidance
    p_paint = planner.build_plan("t_paint", "En Paint dibuja un círculo", {})
    assert len(p_paint.steps) == 1
    assert p_paint.steps[0].tool_name == "operate_screen_and_web"
    assert p_paint.steps[0].arguments["target_app"] == "Paint"

    # 4) Checkbox-toggle Spanish grammar ("Marca la casilla ...") must NOT be hijacked by guide_on_screen
    assert parse_screen_guidance_request("Marca la casilla Activar prueba.") is None
    assert parse_screen_guidance_request("marca la casilla «Vista previa»") is None


# ---------------------------------------------------------------------------
# 4. Structural & Performance Budgets
# ---------------------------------------------------------------------------


def test_v104_planner_function_size_latency_and_live_voice_budgets() -> None:
    lines, _ = inspect.getsourcelines(LocalHeuristicPlannerProvider._plan_single_clause)
    assert len(lines) <= 40, f"_plan_single_clause has {len(lines)} lines (>40)"

    planner, _, _ = _make_planner("guide_on_screen", "analyze_screen_and_uia", "open_application")
    samples = [
        "¿Dónde está el botón de guardar?",
        "Muéstrame con una flecha el botón de enviar",
        "Quita las marcas",
        "Mira la pantalla actual y dime qué texto aparece en el botón rojo de la parte superior.",
        "¿Qué capacidades tienes para señalar en pantalla? Responde sin cambiar nada.",
        "Señálame dónde está Guardar sin hacer clic ni tocar nada",
        "No mires la pantalla ni señales nada, solo dime dónde suele estar Guardar",
    ]
    # Warm caches once
    for s in samples:
        planner.classify_intent(s)
    t0 = time.perf_counter()
    iters = 50
    for _ in range(iters):
        for s in samples:
            planner.classify_intent(s)
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / (iters * len(samples))
    assert avg_ms < 1.0, f"classify_intent average latency {avg_ms:.3f}ms >= 1.0ms"

    # Preserve strict v100-v103 Live Voice tool & instruction budgets
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) <= 3920
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    # guide_on_screen declaration in VOICE_TOOLS includes preferred_shape
    g_decl = next(t for t in VOICE_TOOLS if t.name == "guide_on_screen")
    g_props = getattr(g_decl.parameters, "properties", None) or {}
    assert "preferred_shape" in g_props


# ---------------------------------------------------------------------------
# 5. Voice & Skydive Overlay Fast-Path, Pause/STOP Gates & Uncertainty Truthfulness
# ---------------------------------------------------------------------------


def test_v104_submit_text_command_fast_routes_guidance_bypassing_gemini_live(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt = build_runtime(_isolated_repo(tmp_path, "v104_fast_guide"), offline=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    sent_to_live: list[dict[str, Any]] = []
    guide_calls: list[dict[str, Any]] = []
    guide_done = threading.Event()

    g_spec = rt.registry.get("guide_on_screen")
    assert g_spec is not None

    def _spy_guide(args: dict[str, Any]) -> dict[str, Any]:
        guide_calls.append(dict(args))
        if str(args.get("action") or "show") == "clear":
            return {"ok": True, "mode": "guide_cleared", "cleared": True, "marks_drawn": 0, "summary_es": "Listo, quité las marcas de la pantalla."}
        guide_done.set()
        return {
            "ok": True,
            "mode": "guide",
            "found": True,
            "uncertain": False,
            "marks_drawn": 1,
            "count": 1,
            "annotations": [{"shape": args.get("preferred_shape", "circle"), "x": 320, "y": 240}],
            "summary_es": "Señalé el botón de enviar con una flecha.",
        }

    monkeypatch.setattr(g_spec, "handler", _spy_guide)

    class _FakeLive:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            sent_to_live.append(kwargs)

    async def _run() -> None:
        bridge._loop = asyncio.get_running_loop()
        bridge._send_lock = asyncio.Lock()
        bridge._session = _FakeLive()

        # 1) "Muéstrame con una flecha el botón de enviar" -> direct guide_on_screen (0 gemini-live-1 RTT!)
        res_show = bridge.submit_text_command("Muéstrame con una flecha el botón de enviar")
        assert res_show["ok"] is True
        assert res_show["route"] == "guide_on_screen"
        assert res_show["preferred_shape"] == "arrow"
        assert guide_done.wait(timeout=4.0)
        assert len(guide_calls) == 1
        assert guide_calls[0]["action"] == "show"
        assert guide_calls[0]["preferred_shape"] == "arrow"
        assert sent_to_live == []

        # 2) "Quita las marcas" -> instant synchronous clear (0 gemini-live-1 RTT!)
        res_clear = bridge.submit_text_command("Quita las marcas")
        assert res_clear["ok"] is True
        assert res_clear["route"] == "guide_on_screen"
        assert res_clear["action"] == "clear"
        assert res_clear["cleared"] is True
        assert res_clear["capture_performed"] is False
        assert guide_calls[-1]["action"] == "clear"
        assert sent_to_live == []

    try:
        asyncio.run(_run())
    finally:
        bridge._session = None
        bridge.stop()
        rt.shutdown()


@pytest.mark.asyncio
async def test_v104_pause_and_stop_clear_marks_and_block_guide_show_with_zero_capture(
    tmp_path: Path,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    rt, bus, guide_calls = _make_stub_voice_runtime(tmp_path, screen_enabled=True, grant_screen_consent=True)
    bridge = LiveVoiceBridge(rt, model="synthetic-only")  # type: ignore[arg-type]
    try:
        # 1) pause_session() publishes {"action": "clear"} on agent.guidance immediately
        p_res = bridge.pause_session(source="ui")
        assert p_res["state"] == "paused"
        assert any(e["topic"] == "agent.guidance" and e.get("action") == "clear" for e in bus.events)

        # While paused, asking "¿Dónde está Guardar?" is strictly blocked: 0 tool calls, 0 capture, stays paused
        blocked_p = bridge.submit_text_command("¿Dónde está el botón de guardar?")
        assert blocked_p["ok"] is False
        assert blocked_p["action"] == "ignored_while_paused"
        assert blocked_p["marks_drawn"] == 0
        assert blocked_p["capture_performed"] is False
        assert bridge.voice_control_state == "paused"
        assert guide_calls == []

        # Direct tool body call while paused is also strictly blocked
        tool_p = await bridge._run_voice_tool_body("guide_on_screen", {"action": "show", "goal": "Guardar"})
        assert tool_p["ok"] is False
        assert tool_p["blocked"] is True
        assert tool_p["marks_drawn"] == 0
        assert tool_p["capture_performed"] is False
        assert tool_p["must_report_failure_honestly"] is True
        assert "PROHIBIDO" in tool_p["verification_directive"]
        assert guide_calls == []

        # Explicit clear while paused is allowed safely WITHOUT unpausing or capturing
        clr_p = bridge.submit_text_command("Quita las marcas")
        assert clr_p["ok"] is True
        assert clr_p["cleared"] is True
        assert clr_p["capture_performed"] is False
        assert bridge.voice_control_state == "paused"
        assert guide_calls[-1]["action"] == "clear"

        # 2) stop_session() clears marks, revokes Screen AI, and enters stopped
        bus.events.clear()
        guide_calls.clear()
        s_res = bridge.stop_session(reason="STOP test", source="ui")
        assert s_res["state"] == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert any(e["topic"] == "agent.guidance" and e.get("action") == "clear" for e in bus.events)

        # After STOP, asking "¿Dónde está Guardar?" performs ZERO capture, draws ZERO marks, NEVER self-reactivates!
        blocked_s = bridge.submit_text_command("¿Dónde está Guardar?")
        assert blocked_s["ok"] is False
        assert blocked_s["blocked"] is True
        assert blocked_s["state"] == "stopped"
        assert blocked_s["marks_drawn"] == 0
        assert blocked_s["capture_performed"] is False
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert guide_calls == []

        # Direct run_jarvis_tool -> guide_on_screen(show) while stopped is also blocked
        tool_s = await bridge._run_voice_tool_body(
            "run_jarvis_tool",
            {"tool_name": "guide_on_screen", "query": "botón Guardar", "action": "show"},
        )
        assert tool_s["ok"] is False
        assert tool_s["blocked"] is True
        assert tool_s["marks_drawn"] == 0
        assert tool_s["capture_performed"] is False
        assert bridge.voice_control_state == "stopped"
        assert guide_calls == []

        # Explicit clear while stopped clears safely WITHOUT un-stopping or reactivating Screen AI
        clr_s = bridge.submit_text_command("Limpia la pizarra")
        assert clr_s["ok"] is True
        assert clr_s["cleared"] is True
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
    finally:
        bridge.stop()


def test_v104_truthful_uncertainty_gate_forbids_claiming_element_was_marked() -> None:
    # 1) Uncertain / not found / 0 marks -> explicit PROHIBIDO directive
    uncertain_res = {
        "ok": True,
        "found": False,
        "uncertain": True,
        "marks_drawn": 0,
        "status": "uncertain",
        "confidence": 0.31,
        "summary_es": "No encontré «Imprimir» con suficiente certeza en la pantalla actual, así que no marqué ningún elemento.",
    }
    gated = LiveVoiceBridge._apply_truthful_verification_gate("guide_on_screen", uncertain_res)
    assert gated["found"] is False
    assert gated["uncertain"] is True
    assert gated["marks_drawn"] == 0
    assert gated["must_report_failure_honestly"] is True
    assert gated["already_done_do_not_repeat"] is False
    assert "PROHIBIDO" in gated["verification_directive"]
    assert "NO se dibujó ninguna marca" in gated["verification_directive"]

    # 2) Blocked (screen_disabled / privacy_blocked / stopped) -> ok=False + PROHIBIDO directive
    blocked_res = {
        "ok": False,
        "blocked": True,
        "status": "screen_disabled",
        "marks_drawn": 0,
        "capture_performed": False,
    }
    gated_b = LiveVoiceBridge._apply_truthful_verification_gate("guide_on_screen", blocked_res)
    assert gated_b["ok"] is False
    assert gated_b["found"] is False
    assert gated_b["marks_drawn"] == 0
    assert gated_b["must_report_failure_honestly"] is True
    assert "PROHIBIDO" in gated_b["verification_directive"]

    # 3) High-certainty found with 1 mark -> passes cleanly without failure directive
    found_res = {
        "ok": True,
        "found": True,
        "uncertain": False,
        "marks_drawn": 1,
        "status": "shown",
        "annotations": [{"shape": "arrow", "x": 450, "y": 220}],
        "summary_es": "Señalé el botón Enviar con una flecha.",
    }
    gated_ok = LiveVoiceBridge._apply_truthful_verification_gate("guide_on_screen", found_res)
    assert gated_ok["ok"] is True
    assert gated_ok["marks_drawn"] == 1
    assert "must_report_failure_honestly" not in gated_ok

    # 4) Clear-marks result -> passes cleanly without false uncertainty warning
    cleared_res = {
        "ok": True,
        "mode": "guide_cleared",
        "cleared": True,
        "marks_drawn": 0,
        "summary_es": "Listo, quité las marcas de la pantalla.",
    }
    gated_clr = LiveVoiceBridge._apply_truthful_verification_gate("guide_on_screen", cleared_res)
    assert gated_clr["ok"] is True
    assert gated_clr["cleared"] is True
    assert "must_report_failure_honestly" not in gated_clr

    # 5) _extract_run_jarvis_tool_args forwards preferred_shape, color, window_hint, monitor_index
    extracted = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "guide_on_screen",
        {
            "tool_name": "guide_on_screen",
            "query": "Botón Guardar",
            "action": "show",
            "preferred_shape": "arrow",
            "color": "yellow",
            "window_hint": "Bloc de notas",
            "monitor_index": 2,
        },
    )
    assert extracted["goal"] == "Botón Guardar"
    assert extracted["action"] == "show"
    assert extracted["preferred_shape"] == "arrow"
    assert extracted["color"] == "yellow"
    assert extracted["window_hint"] == "Bloc de notas"
    assert extracted["monitor_index"] == 2
