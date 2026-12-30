from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import OperatingMode, RiskLevel
from jarvis.core.planner import CognitivePlanner
from jarvis.core.router import ModelRouter
from jarvis.providers.llm import LocalHeuristicPlannerProvider, _is_bare_skydive_escalation
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.visual_agent import (
    _DoubleEscapeTracker,
    _enforce_credential_and_captcha_guard,
    _format_uia_controls_hint,
    _resolve_guidance_color,
    decide_next_visual_step,
    locate_guidance_targets,
    parse_visual_operator_step,
)
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget, _safe_color
from jarvis.voice.live_session import (
    LIVE_FAST_TOOLS,
    VOICE_LIVE_COMPACT_INSTRUCTION,
    VOICE_SYSTEM_INSTRUCTION,
    VOICE_TOOLS,
    LiveVoiceBridge,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v86") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_fake_capture(
    monkeypatch: pytest.MonkeyPatch,
    rt: Any,
    *,
    window_title: str = "Facebook - Google Chrome",
    screen_changed: bool = True,
) -> None:
    def _cap(**_kw: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "blocked": False,
            "width": 1920,
            "height": 1080,
            "jpeg_bytes": b"fake-jpeg-1080p",
            "screen_changed": screen_changed,
            "window_title": window_title,
        }

    monkeypatch.setattr(rt.capture, "capture_screen", _cap)


def _sample_pixel_counts(pm: QPixmap) -> tuple[int, int, int]:
    img = pm.toImage()
    opaque = 0
    cyan = 0
    red = 0
    for y in range(0, img.height(), 2):
        for x in range(0, img.width(), 2):
            c = img.pixelColor(x, y)
            if c.alpha() > 140:
                opaque += 1
                if c.blue() > 200 and c.green() > 140:
                    cyan += 1
                if c.red() > 200 and c.blue() < 150:
                    red += 1
    return opaque, cyan, red


def test_handdrawn_overlay_draw_in_animation_and_custom_colors() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        assert overlay.TICK_MS == 60
        assert _safe_color("rojo").name() == "#f43f5e"
        assert _safe_color("AMARILLO").name() == "#facc15"
        assert _safe_color("no-existe").name() == "#38bdf8"

        overlay.show_annotations(
            [
                {
                    "kind": "circle",
                    "x": 640,
                    "y": 320,
                    "width": 72,
                    "height": 72,
                    "label": "Botón Messenger",
                    "note": "",
                    "step_number": 1,
                }
            ],
            ttl_seconds=12.0,
        )

        # Partial draw-in renders fewer opaque pixels than complete stroke
        pm_early = QPixmap(1280, 720)
        pm_early.fill(QColor(0, 0, 0, 0))
        p1 = QPainter(pm_early)
        overlay.render_annotations(p1, 1280, 720, dpr=1.0, phase=0.5, draw_progress=0.30)
        p1.end()

        pm_full = QPixmap(1280, 720)
        pm_full.fill(QColor(0, 0, 0, 0))
        p2 = QPainter(pm_full)
        overlay.render_annotations(p2, 1280, 720, dpr=1.0, phase=0.5, draw_progress=1.0)
        p2.end()

        early_op, early_cy, _ = _sample_pixel_counts(pm_early)
        full_op, full_cy, _ = _sample_pixel_counts(pm_full)
        assert early_op > 20
        assert full_op > early_op
        assert full_cy > early_cy

        # Custom Spanish color name renders vivid red ink
        overlay.show_annotations(
            [
                {
                    "kind": "circle",
                    "x": 600,
                    "y": 300,
                    "width": 76,
                    "height": 76,
                    "label": "Suscripciones",
                    "note": "Abre aquí",
                    "color": "rojo",
                    "step_number": 1,
                }
            ]
        )
        pm_red = QPixmap(1280, 720)
        pm_red.fill(QColor(0, 0, 0, 0))
        p3 = QPainter(pm_red)
        overlay.render_annotations(p3, 1280, 720, dpr=1.0, phase=0.8)
        p3.end()
        _, _, red_px = _sample_pixel_counts(pm_red)
        assert red_px > 40

        # Multi-step renders smoothly at both DPR 1.0 and 1.5
        overlay.show_annotations(
            [
                {"kind": "circle", "x": 300, "y": 220, "label": "Menú", "note": "Paso 1", "step_number": 1},
                {"kind": "box", "x": 850, "y": 460, "width": 180, "height": 64, "label": "Pagos y pedidos", "note": "Paso 2", "step_number": 2, "color": "verde"},
            ]
        )
        for dpr_val in (1.0, 1.5):
            pm_multi = QPixmap(1280, 720)
            pm_multi.fill(QColor(0, 0, 0, 0))
            pm_p = QPainter(pm_multi)
            overlay.render_annotations(pm_p, 1280, 720, dpr=dpr_val, phase=0.6)
            pm_p.end()
            op_m, _, _ = _sample_pixel_counts(pm_multi)
            assert op_m > 120
    finally:
        overlay.close()


def test_color_resolver_uia_hints_and_double_escape_tracker() -> None:
    assert _resolve_guidance_color("rojo") == "#f43f5e"
    assert _resolve_guidance_color("amarillo") == "#facc15"
    assert _resolve_guidance_color("verde") == "#22c55e"
    assert _resolve_guidance_color("#22d3ee") == "#22d3ee"
    assert _resolve_guidance_color("color-raro") == "#38bdf8"

    hint = _format_uia_controls_hint(
        [
            {"role": "Button", "name": "Messenger", "x_norm": 845, "y_norm": 36},
            {"role": "Hyperlink", "name": "Configuración y privacidad", "x_norm": 790, "y_norm": 240},
        ]
    )
    assert "[Button] 'Messenger' @(845, 36)" in hint
    assert "[Hyperlink] 'Configuración y privacidad' @(790, 240)" in hint

    det = _DoubleEscapeTracker(window_s=0.50)
    assert det.record_escape(now=10.0) is False
    assert det.record_escape(now=10.35) is True
    assert det.record_escape(now=10.45) is False
    assert det.record_escape(now=11.20) is False


def test_vision_prompts_include_uia_and_readonly_account_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts_seen: list[str] = []

    def _fake_post(_url: str, *, headers: Any = None, json: Any = None) -> Any:
        text_part = json["input"][0]["content"][1]["text"]
        prompts_seen.append(text_part)
        if "REGLAS DE GUÍA SKYDIVE" in text_part:
            payload = '{"found": true, "confidence":0.99, "summary_es": "Aquí está Messenger.", "annotations": [{"kind": "circle", "confidence":0.99, "w_norm":30, "h_norm":32, "x_norm": 845, "y_norm": 36, "label": "Botón Messenger", "note": ""}]}'
        else:
            payload = '{"status": "completed", "blocker_type": "none", "action": "done", "thought": "No tienes suscripciones activas en Facebook."}'
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"steps": [{"type": "model_output", "content": [{"type": "text", "text": payload}]}]},
        )

    monkeypatch.setattr(vis_mod._VISION_HTTP, "post", _fake_post)
    controls = [{"role": "Button", "name": "Messenger", "x_norm": 845, "y_norm": 36}]

    g_res = locate_guidance_targets(
        b"fake",
        1920,
        1080,
        "Botón de Messenger",
        api_key="test-key",
        window_title="Facebook - Google Chrome",
        uia_controls=controls,
    )
    assert g_res["ok"] is True
    assert g_res["annotations"][0]["kind"] == "circle"
    assert "Controles de accesibilidad UIA detectados:" in prompts_seen[0]
    assert "[Button] 'Messenger' @(845, 36)" in prompts_seen[0]
    assert "IGNORA cualquier posición o ubicación supuesta" in prompts_seen[0]
    assert "EXACTAMENTE 1 anotación con kind='circle'" in prompts_seen[0]

    op_res = decide_next_visual_step(
        b"fake",
        1920,
        1080,
        "Ver qué suscripción tengo en Facebook",
        api_key="test-key",
        window_title="Facebook - Google Chrome",
        uia_controls=controls,
    )
    assert op_res["ok"] is True
    assert op_res["status"] == "completed"
    assert "Pagos" in prompts_seen[1] and "Suscripciones" in prompts_seen[1]
    assert "ESTÁS AUTORIZADO" in prompts_seen[1]
    assert "[Button] 'Messenger' @(845, 36)" in prompts_seen[1]


def test_guard_allows_readonly_subscriptions_but_blocks_secrets_and_captcha() -> None:
    click_subs = parse_visual_operator_step(
        {
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 400,
            "y_norm": 300,
            "element_label": "Pagos y Suscripciones",
            "thought": "Entrando en Pagos y Suscripciones para revisar planes activos.",
        },
        1920,
        1080,
    )
    checked = _enforce_credential_and_captcha_guard(click_subs, window_title="Facebook - Google Chrome")
    assert checked["status"] == "continue"
    assert checked["blocker_type"] == "none"

    done_subs = parse_visual_operator_step(
        {
            "status": "completed",
            "blocker_type": "none",
            "action": "done",
            "thought": "No hay suscripciones activas ni cargos recurrentes en tu cuenta de Facebook.",
        },
        1920,
        1080,
    )
    checked_done = _enforce_credential_and_captcha_guard(done_subs, window_title="Facebook - Google Chrome")
    assert checked_done["status"] == "completed"
    assert checked_done["action"] == "done"

    type_pw = parse_visual_operator_step(
        {
            "status": "continue",
            "blocker_type": "none",
            "action": "type_text",
            "x_norm": 500,
            "y_norm": 400,
            "element_label": "Campo contraseña",
            "text": "1234",
        },
        1920,
        1080,
    )
    assert _enforce_credential_and_captcha_guard(type_pw)["blocker_type"] == "credentials_required"

    type_cvv = parse_visual_operator_step(
        {
            "status": "continue",
            "blocker_type": "none",
            "action": "type_text",
            "x_norm": 500,
            "y_norm": 400,
            "element_label": "Código CVC",
            "text": "999",
        },
        1920,
        1080,
    )
    assert _enforce_credential_and_captcha_guard(type_cvv)["blocker_type"] == "credentials_required"

    captcha_step = parse_visual_operator_step(
        {
            "status": "continue",
            "blocker_type": "none",
            "action": "click",
            "x_norm": 500,
            "y_norm": 400,
            "element_label": "No soy un robot reCAPTCHA",
        },
        1920,
        1080,
    )
    assert _enforce_credential_and_captcha_guard(captcha_step)["blocker_type"] == "captcha_required"


def test_guide_never_auto_focuses_browser_from_nova_and_applies_color(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v86_guide"), offline=True)
    guidance_events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(p))
    focused_calls: list[str] = []
    try:
        _make_fake_capture(monkeypatch, rt, window_title="Facebook - Google Chrome")
        monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "NOVA v4.0 — Agente Autónomo")
        monkeypatch.setattr(
            vis_mod,
            "_focus_any_browser_or_previous_window",
            lambda *, title_hint="", dry_run=False: focused_calls.append(title_hint) or {"ok": True, "focused": True},
        )
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: [])

        res, _, _ = rt.executor.execute_step(
            task_id="t_v86_g1",
            step_id="s1",
            correlation_id="c1",
            tool_name="guide_on_screen",
            arguments={
                "goal": "botón de Messenger",
                "color": "rojo",
                "dry_run": False,
                "override_guidance": {
                    "summary_es": "Aquí está Messenger.",
                    "annotations": [{"kind": "circle", "x_norm": 850, "y_norm": 40, "label": "Botón Messenger"}],
                },
            },
            mode=OperatingMode.COPILOT,
        )
        assert res.ok and res.verified
        assert focused_calls == []
        assert res.output["annotations"][0]["color"] == "#f43f5e"
        assert guidance_events[-1]["annotations"][0]["color"] == "#f43f5e"
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_operate_live_overlay_callout_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt = build_runtime(_isolated_repo(tmp_path, "v86_live_ov"), offline=True)
    guidance_events: list[dict[str, Any]] = []
    sub = rt.event_bus.subscribe("agent.guidance", lambda _t, p: guidance_events.append(p))
    try:
        spec = rt.registry.get_spec("operate_screen_and_web")
        assert spec is not None and spec.risk_level == RiskLevel.R1
        assert spec.parameters_schema.get("live_overlay") == "boolean"
        guide_spec = rt.registry.get_spec("guide_on_screen")
        assert guide_spec is not None and guide_spec.parameters_schema.get("color") == "string"

        _make_fake_capture(monkeypatch, rt, window_title="Facebook - Google Chrome")
        res, _, _ = rt.executor.execute_step(
            task_id="t_v86_lo",
            step_id="s1",
            correlation_id="c2",
            tool_name="operate_screen_and_web",
            arguments={
                "goal": "Ver suscripciones en Facebook",
                "dry_run": True,
                "live_overlay": True,
                "override_steps": [
                    {
                        "status": "continue",
                        "action": "click",
                        "x_norm": 900,
                        "y_norm": 45,
                        "element_label": "Foto de perfil",
                        "thought": "Abriendo menú de cuenta",
                    },
                    {
                        "status": "completed",
                        "action": "done",
                        "thought": "No tienes suscripciones activas.",
                    },
                ],
            },
            mode=OperatingMode.OPERATOR,
        )
        assert res.ok and res.output["status"] == "completed"
        assert "No tienes suscripciones activas." in res.output["summary_es"]
        show_evs = [e for e in guidance_events if e.get("action") == "show"]
        assert len(show_evs) == 1
        assert show_evs[0]["annotations"][0]["label"] == "Foto de perfil"
        assert guidance_events[-1] == {"action": "clear"}
    finally:
        rt.event_bus.unsubscribe(sub)
        rt.shutdown()


def test_routing_distinguishes_bare_escalation_from_facebook_and_portal_tasks() -> None:
    router = ModelRouter(
        {"local_offline": LocalHeuristicPlannerProvider()},
        priority=["local_offline"],
        offline_only=True,
    )
    planner = CognitivePlanner(router, InMemoryToolRegistry())
    heuristic = LocalHeuristicPlannerProvider()

    assert _is_bare_skydive_escalation("hazlo por mi") is True
    assert _is_bare_skydive_escalation("hazlo tu por mi") is True
    assert _is_bare_skydive_escalation("clicalo tu") is True
    assert _is_bare_skydive_escalation("puedes ver hazlo por mi eso de ver que suscripcion tengo en facebook") is False

    for goal in (
        "Puedes ver hazlo por mí eso de ver qué suscripción tengo en Facebook",
        "Mira si tengo una suscripción en mi Facebook",
        "Revisa mis suscripciones en YouTube",
        "Entra a mi cuenta de Netflix y mira mi plan",
    ):
        intent = planner.classify_intent(goal)
        assert intent.requires_tools is True, goal
        steps, complete = heuristic._plan_clauses(goal)
        assert complete is True and len(steps) == 1, (goal, steps)
        assert steps[0]["tool_name"] == "operate_screen_and_web", (goal, steps)
        assert steps[0]["arguments"]["action"] == "run", (goal, steps)

    # Bare escalation still preserved
    bare_steps, bare_ok = heuristic._plan_clauses("Hazlo por mí")
    assert bare_ok is True
    assert bare_steps[0]["tool_name"] == "operate_screen_and_web"
    assert bare_steps[0]["arguments"]["action"] == "escalate_last_guide"

    # Casual conversation still does not require tools
    assert planner.classify_intent("¿Cómo van las cosas hoy?").requires_tools is False


def test_live_voice_skydive_identity_universal_action_and_color_forwarding() -> None:
    assert len(LIVE_FAST_TOOLS) <= 8
    raw_compact = json.dumps([t.model_dump(exclude_none=True) for t in LIVE_FAST_TOOLS], ensure_ascii=False)
    raw_legacy = json.dumps([t.model_dump(exclude_none=True) for t in VOICE_TOOLS], ensure_ascii=False)
    assert len(raw_compact) < 3940
    assert len(raw_compact) * 4 < len(raw_legacy)
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) < 3970
    assert len(VOICE_LIVE_COMPACT_INSTRUCTION) * 3 < len(VOICE_SYSTEM_INSTRUCTION)

    for instr in (VOICE_LIVE_COMPACT_INSTRUCTION, VOICE_SYSTEM_INSTRUCTION):
        assert "Skydive" in instr
        assert "SkyDrive" in instr
        assert "OneDrive" in instr
        assert "web_search" in instr
        assert "no puedo acceder" in instr
        assert "suscripciones" in instr
        assert "guide_on_screen" in instr
        assert "operate_screen_and_web" in instr

    forwarded = LiveVoiceBridge._extract_run_jarvis_tool_args(
        "guide_on_screen",
        {
            "tool_name": "guide_on_screen",
            "query": "botón Messenger",
            "color": "rojo",
        },
    )
    assert forwarded["goal"] == "botón Messenger"
    assert forwarded["color"] == "rojo"
