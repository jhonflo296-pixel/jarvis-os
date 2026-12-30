from __future__ import annotations

import asyncio
import json
import math
import shutil
import sqlite3
import struct
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
import jarvis.voice.live_session as live_mod
from jarvis.app import build_runtime
from jarvis.core.contracts import (
    OperatingMode,
    Plan,
    PlanStep,
    RiskLevel,
    TaskStatus,
    ToolSpec,
    UserRequest,
    VerificationResult,
)
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.live_session import LiveVoiceBridge

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str, *, with_authorized_perms: bool = True) -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", root / "configs")
    if with_authorized_perms:
        data_dir = root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "permissions_state.json").write_text(
            json.dumps(
                {
                    "resources": {
                        "screen": True,
                        "microphone": True,
                        "keyboard_mouse": True,
                        "camera": False,
                        "files_workspace": True,
                    }
                }
            ),
            encoding="utf-8",
        )
    return root


def _mouse_event(
    ev_type: QEvent.Type,
    local_pos: QPointF,
    global_pos: QPointF | None = None,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    gpos = local_pos if global_pos is None else global_pos
    return QMouseEvent(ev_type, local_pos, gpos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.6)
    painter.end()
    return pm


def _render_overlay(overlay: ScreenGuidanceOverlayWidget, width: int = 1920, height: int = 1080) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    overlay.render_annotations(painter, float(width), float(height), dpr=1.0, phase=0.0, draw_progress=1.0)
    painter.end()
    return pm


def _menu_action_map(menu: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for act in menu.actions():
        txt = act.text()
        if not txt:
            continue
        key = f"{prefix}/{txt}" if prefix else txt
        out[key] = act
        if act.menu() is not None:
            out.update(_menu_action_map(act.menu(), key))
    return out


def _wait_until(pred: Any, *, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def _tone_pcm16(amp: int = 2600, n_samples: int = 320, freq_hz: float = 440.0, sr: int = 16000) -> bytes:
    samples = [
        int(max(-32767, min(32767, amp * math.sin(2.0 * math.pi * freq_hz * i / sr))))
        for i in range(n_samples)
    ]
    return struct.pack(f"<{len(samples)}h", *samples)


def _mk_server_msg(
    *,
    in_text: str | None = None,
    out_text: str | None = None,
    model_audio: bytes | None = None,
    model_text: str | None = None,
    tool_calls: list[Any] | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
    interaction_status: str | None = None,
    go_away: Any = None,
) -> Any:
    parts: list[Any] = []
    if model_audio is not None:
        parts.append(SimpleNamespace(inline_data=SimpleNamespace(data=model_audio), text=None))
    if model_text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=model_text))
    sc = SimpleNamespace(
        interrupted=interrupted,
        model_turn=SimpleNamespace(parts=parts) if parts else None,
        input_transcription=SimpleNamespace(text=in_text) if in_text is not None else None,
        output_transcription=SimpleNamespace(text=out_text) if out_text is not None else None,
        turn_complete=turn_complete,
        interaction_status=interaction_status,
    )
    tc = SimpleNamespace(function_calls=tool_calls) if tool_calls else None
    return SimpleNamespace(
        interaction_status=interaction_status,
        session_resumption_update=None,
        go_away=go_away,
        server_content=sc,
        tool_call=tc,
    )


def _assert_zero_persisted_screenshots(repo_root: Path) -> None:
    db_path = repo_root / "data" / "jarvis.db"
    if db_path.exists():
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT state_json FROM missions").fetchall()
        finally:
            conn.close()
        for (state_json,) in rows:
            assert "screenshot_b64" not in state_json
            assert "jpeg_bytes" not in state_json
            assert "/9j/" not in state_json
    assert list(repo_root.rglob("*.jpg")) == []
    assert list(repo_root.rglob("*.jpeg")) == []
    assert list(repo_root.rglob("*.png")) == []


# ---------------------------------------------------------------------------
# 1. Compact Opening, Uncluttered Bar, Clean Menu (⋯), & Mission Center
# ---------------------------------------------------------------------------


def test_v107_e2e_compact_opening_minimal_bar_clean_menu_and_mission_center(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + JarvisMainWindow + SkydiveFloatingBarWidget + LiveVoiceBridge:
    - Compact opening launches ONLY the minimal horizontal bar (~320-350x42-44),
      placeholder 'Habla o escribe', left voice/pause control, compact STOP, discreet '⋯' menu,
      NO extra button row (IA ON, ⤢, ☁, ⌨, Act/Ask), NO trial notice, NO Mission Center open.
    - '⋯' menu exposes live Voice & Screen AI states/controls, Pause/Resume, Screen AI disable/enable,
      STOP, Cloud collapse, Last Reply, and Mission Center (all 8 tabs + LLAMADAS: AUTO)."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    repo = _isolated_repo(tmp_path, "v107_e2e_compact_menu", with_authorized_perms=True)
    perms_before = (repo / "data" / "permissions_state.json").read_text(encoding="utf-8")

    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge

    created: list[JarvisMainWindow] = []
    boot_snap: dict[str, Any] = {}
    orig_win_cls = desktop_mod.JarvisMainWindow

    def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_win_cls(runtime_arg)
        created.append(w)
        return w

    def _inspect_on_exec() -> int:
        w = created[0]
        bar = w.skydive_bar
        _render_bar(bar)
        boot_snap["main_visible"] = w.isVisible()
        boot_snap["orb_visible"] = w.compact_orb.isVisible()
        boot_snap["bar_visible"] = bar.isVisible()
        boot_snap["is_bar_mode"] = bar.is_bar_mode
        boot_snap["width"] = bar.width()
        boot_snap["height"] = bar.height()
        boot_snap["placeholder"] = bar.inline_input.placeholderText()
        boot_snap["inline_visible"] = bar.inline_input.isVisible()
        boot_snap["has_trial_notice"] = bar.has_trial_notice
        boot_snap["visible_controls"] = set(bar.visible_bar_controls.keys())
        boot_snap["extra_buttons_absent"] = all(
            r.isEmpty()
            for r in (
                bar._screen_ai_btn_rect,
                bar._expand_panel_btn_rect,
                bar._collapse_cloud_btn_rect,
                bar._type_btn_rect,
                bar._mode_btn_rect,
                bar._exit_btn_rect,
                bar._clear_marks_btn_rect,
            )
        )
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)
    rc = launch_desktop_ui(rt, compact=True)
    assert rc == 0
    assert boot_snap["main_visible"] is False
    assert boot_snap["orb_visible"] is False
    assert boot_snap["bar_visible"] is True
    assert boot_snap["is_bar_mode"] is True
    assert 320 <= boot_snap["width"] <= 350
    assert 42 <= boot_snap["height"] <= 44
    assert boot_snap["placeholder"] == "Habla o escribe"
    assert boot_snap["inline_visible"] is True
    assert boot_snap["has_trial_notice"] is False
    assert boot_snap["visible_controls"] == {"voice_pause", "inline_input", "stop", "menu", "close"}
    assert boot_snap["extra_buttons_absent"] is True
    assert (repo / "data" / "permissions_state.json").read_text(encoding="utf-8") == perms_before

    # Interactive menu + Screen AI disable/enable + Mission Center roundtrip
    rt2 = build_runtime(_isolated_repo(tmp_path, "v107_e2e_menu_interactive"), offline=True)
    rt2.config.offline_only = False
    rt2.router.offline_only = False
    rt2.capture.screen_enabled = True
    rt2.screen_consent.grant()
    bridge2 = LiveVoiceBridge(rt2, model="synthetic-only")
    rt2.live_voice = bridge2
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt2)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert win.isVisible() is False

        # Open ⋯ menu and verify concise read-only status line + clean 1-click actions (zero Ajustes wall)
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.menu_btn_rect.center()))
        assert bar._last_menu is not None
        items = _menu_action_map(bar._last_menu)
        assert (
            "Voz: Escuchando · Pantalla IA: Activa" in items
            and items["Voz: Escuchando · Pantalla IA: Activa"].isEnabled() is False
        )
        assert all(a.menu() is None for a in bar._last_menu.actions())
        for expected in (
            "Pausar voz",
            "Silenciar micrófono",
            "Desactivar Pantalla IA",
            "Detener todo (STOP)",
            "Contraer a nubecita",
            "Abrir Centro de Misión",
            "Ocultar barra",
        ):
            assert expected in items, f"Missing menu item: {expected}"
        assert "Ajustes" not in items
        assert not any(tok in k.lower() for k in items for tok in ("trial", "preview", "beta", "experimental"))

        # Disable Screen AI via menu -> propagates to consent, capture, and LiveVoiceBridge
        items["Desactivar Pantalla IA"].trigger()
        assert rt2.screen_consent.is_active() is False
        assert rt2.capture.screen_enabled is False
        assert bridge2._screen_stream_permitted() is False

        items_off = _menu_action_map(bar.build_context_menu())
        assert "Voz: Escuchando · Pantalla IA: Desactivada" in items_off
        assert "Activar Pantalla IA" in items_off

        # Re-enable Screen AI via menu explicitly
        items_off["Activar Pantalla IA"].trigger()
        assert rt2.screen_consent.is_active() is True
        assert rt2.capture.screen_enabled is True
        assert bridge2._screen_stream_permitted() is True

        # Open Mission Center via menu -> all 8 tabs + LLAMADAS: AUTO preserved
        items["Abrir Centro de Misión"].trigger()
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.tabs.tabText(0) == "Centro de Misión"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"

        # Return to clean horizontal bar
        win.btn_compact.click()
        assert win.isVisible() is False
        assert bar.isVisible() is True
        assert bar.is_bar_mode is True
    finally:
        bridge2.stop()
        win.close()
        rt2.shutdown()


# ---------------------------------------------------------------------------
# 2. Reply-Card Suppression + History Preservation + Task Pill + Cloud + v106 Annotations
# ---------------------------------------------------------------------------


def test_v107_e2e_reply_card_suppressed_with_history_task_pill_cloud_and_tight_whiteboard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + MissionOrchestrator + LiveVoiceBridge + SkydiveFloatingBarWidget
    + ScreenGuidanceOverlayWidget:
    1) Normal conversation reply via inline input NEVER pops open _card_rect below the bar,
       yet IS preserved in last_reply_text, reply_history, Mission Center chat_log, and viewable
       on demand via '⋯' -> 'Ver última respuesta'.
    2) Compact under-bar task/query pill + collapsible floating cloud while working (with STOP & state
       accessible and 1-click return to bar) + truthful unverified/failed status still work end-to-end.
    3) v104/v106 tight whiteboard annotations + conditional '✕ Marcas' + window-change auto-clear
       + 0 persisted screenshots still work end-to-end."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    vis_mod.clear_visual_safety_stop()
    vis_mod.clear_visual_pause()
    _app = QApplication.instance() or QApplication([])

    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)
    monkeypatch.setattr(vis_mod, "get_foreground_hwnd", lambda: 9701)
    monkeypatch.setattr(vis_mod, "get_foreground_window_title", lambda: "Tablero de Proyecto")
    monkeypatch.setattr(vis_mod, "_get_window_rect_for_hwnd", lambda _h: {"x": 0, "y": 0, "w": 1920, "h": 1080})
    monkeypatch.setattr(vis_mod, "_get_dpi_scale_for_hwnd", lambda _h: 1.0)
    monkeypatch.setattr(
        wc_mod,
        "get_monitor_rect_for_hwnd",
        lambda _h: {"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True},
    )

    repo = _isolated_repo(tmp_path, "v107_e2e_pill_cloud_whiteboard", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    rt.live_voice = bridge

    query_started = threading.Event()
    release_query = threading.Event()
    expected_reply = "La velocidad de la luz es aproximadamente 299 792 km/s."

    def _stub_route_and_generate(prompt: str, **_kwargs: Any) -> dict[str, Any]:
        query_started.set()
        release_query.wait(timeout=2.0)
        return {"ok": True, "text": expected_reply}

    monkeypatch.setattr(rt.router, "route_and_generate", _stub_route_and_generate)

    probe_state: dict[str, Any] = {
        "foreground_hwnd": 9701,
        "foreground_title": "Tablero de Proyecto",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 0, "y": 0, "w": 1920, "h": 1080},
    }

    win = JarvisMainWindow(rt)
    win.guidance_overlay._window_probe = lambda _hwnd: dict(probe_state)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        overlay = win.guidance_overlay
        assert bar.auto_show_reply_card is False
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT

        # --- 1) Normal chat via inline input -> running pill -> collapse to cloud -> 1-click return -> reply suppressed ---
        bar.inline_input.setText("¿Cuál es la velocidad de la luz?")
        bar.inline_input.returnPressed.emit()
        assert bar.inline_input.text() == ""
        assert query_started.wait(timeout=2.0) is True

        # Compact under-bar pill appears while working
        assert _wait_until(lambda: (bar.process_pending_events(now=10.0), bar.task_pill_visible)[1])
        assert bar.task_pill_kind == "query"
        assert bar.task_pill_state == "running"
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        # Collapse to floating cloud via ⋯ menu while working -> pill stays under cloud, STOP accessible
        _menu_action_map(bar.build_context_menu())["Contraer a nubecita"].trigger()
        assert bar.is_cloud_mode is True
        assert bar.task_pill_visible is True
        assert bar.task_pill.isVisible() is True
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP
        assert not bar._stop_btn_rect.isEmpty()
        assert not bar._badge_rect.isEmpty()
        _render_bar(bar)

        # 1-click on cloud returns to horizontal bar
        bc = bar._badge_rect.center()
        gc = QPointF(float(bar.x()) + bc.x(), float(bar.y()) + bc.y())
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bc, gc))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, bc, gc, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.is_bar_mode is True
        assert bar.task_pill_visible is True

        # Release query -> response arrives cleanly
        release_query.set()
        assert _wait_until(
            lambda: (bar.process_pending_events(now=11.0), win._poll_voice_events(), bar.task_pill_state == "succeeded")[2],
            timeout_s=3.0,
        )
        # Big reply card MUST NOT pop open below the bar during normal conversation!
        assert bar.reply_card_visible is False
        assert bar._card_rect.isEmpty() is True
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == expected_reply
        assert expected_reply in bar.reply_history
        assert expected_reply in win.chat_log.toPlainText()

        # Expire task pill cleanly after completion
        assert bar.expire_task_pill_if_needed(now=14.0) is True
        assert bar.task_pill_visible is False

        # On-demand inspection from ⋯ menu ("Ver última respuesta") opens card, then × closes it
        items = _menu_action_map(bar.build_context_menu())
        assert items["Ver última respuesta"].isEnabled() is True
        items["Ver última respuesta"].trigger()
        assert bar.reply_card_visible is True
        assert not bar._card_rect.isEmpty()
        assert bar.reply_text == expected_reply
        _render_bar(bar)

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._card_dismiss_rect.center()))
        assert bar.reply_card_visible is False
        assert bar._card_rect.isEmpty() is True
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == expected_reply

        # --- 2) Unverified task pill never claims success ---
        orig_planner = rt.orchestrator.planner
        rt.registry.register(
            ToolSpec(name="v107_unverified_step", description="Unverified", risk_level=RiskLevel.R0, parameters_schema={}),
            lambda _a: {"ok": True, "verified": False, "status": "verification_failed"},
            verifier=lambda _a, out: VerificationResult(verified=bool(out.get("verified")), strategy="check"),
        )
        step = PlanStep(step_id="s1", title="Verificando...", tool_name="v107_unverified_step", arguments={}, idempotent=True)

        class _SingleStepPlanner(type(orig_planner)):  # type: ignore[misc]
            def try_fast_build_plan(self, _tid: str, _g: str) -> Plan | None:
                return None

            def build_plan(self, tid: str, goal: str, _ctx: dict[str, Any], **_kw: Any) -> Plan:
                return Plan(task_id=tid, goal=goal, steps=[step.model_copy(deep=True)])

        rt.orchestrator.planner = _SingleStepPlanner(rt.router, rt.registry)
        rt.orchestrator.run_mission(UserRequest(text="Ejecuta paso sin verificar", source="gui"))
        bar.process_pending_events(now=20.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_verified is False
        assert bar.task_pill_state in ("unverified", "failed")
        assert not bar.task_pill_text.lower().startswith("completado")
        rt.orchestrator.planner = orig_planner

        # --- 3) v104/v106 tight whiteboard annotations + conditional '✕ Marcas' + window-change auto-clear ---
        uia_controls = [
            {"name": "Panel Norte", "role": "Group", "rect": {"x": 420, "y": 360, "w": 480, "h": 80}},
            {"name": "Panel Norte", "role": "Text", "rect": {"x": 500, "y": 390, "w": 94, "h": 20}},
            {"name": "Vecino Derecho", "role": "Button", "rect": {"x": 610, "y": 390, "w": 84, "h": 20}},
        ]
        monkeypatch.setattr(vis_mod, "_snapshot_foreground_uia_controls", lambda *_a, **_kw: list(uia_controls))
        assert "clear_marks" not in bar.visible_bar_controls

        t_guide = rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el texto Panel Norte?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=25.0)
        bar.process_pending_events(now=25.0)
        assert t_guide.status == TaskStatus.SUCCEEDED
        assert overlay.has_active_annotations is True
        assert bar.has_active_annotations is True
        assert "clear_marks" in bar.visible_bar_controls
        assert not bar.clear_marks_btn_rect.isEmpty()

        ann = overlay._annotations[0]
        assert ann["width"] == pytest.approx(94.0, abs=0.5)
        assert ann["height"] == pytest.approx(20.0, abs=0.5)
        cx, cy, rx, ry, sw = overlay._compute_oval_geometry(ann, view_w=1920.0, view_h=1080.0)
        assert (cx + rx * 1.02 + sw * 0.5) < 610.0  # Neighbor 16px away untouched
        pm_ov = _render_overlay(overlay)
        assert pm_ov.toImage().pixelColor(547, 400).alpha() == 0  # text center clean

        # Clear via conditional '✕ Marcas' chip on bar
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        overlay.process_pending_events(now=26.0)
        bar.process_pending_events(now=26.0)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False
        assert "clear_marks" not in bar.visible_bar_controls

        # Re-draw and verify window-change auto-clear
        rt.orchestrator.run_mission(
            UserRequest(text="¿Dónde está el texto Panel Norte?", source="gui", mode=OperatingMode.COPILOT)
        )
        overlay.process_pending_events(now=27.0)
        assert overlay.has_active_annotations is True
        probe_state["foreground_hwnd"] = 9999
        probe_state["foreground_title"] = "Otra Ventana"
        assert overlay.check_anchor_validity() == "window_changed"
        overlay.process_pending_events(now=28.0)
        bar.process_pending_events(now=28.0)
        assert overlay.has_active_annotations is False
        assert bar.has_active_annotations is False

        # Bar stays compact and draggable with zero persisted screenshots
        drag_local = QPointF(bar._wave_rect.right() + 8.0, bar._pill_rect.center().y())
        start_pos = QPoint(bar.pos())
        start_g = QPointF(float(start_pos.x()) + drag_local.x(), float(start_pos.y()) + drag_local.y())
        end_g = QPointF(start_g.x() + 75.0, start_g.y() + 30.0)
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, drag_local, start_g))
        bar.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, drag_local, end_g))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, drag_local, end_g, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.pos() != start_pos
        _assert_zero_persisted_screenshots(repo)
    finally:
        release_query.set()
        bridge.stop()
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 3. Exact STOP + Close Bar + Continued Talking Sequence (Full Real Stack)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v107_e2e_exact_stop_close_bar_talking_sequence_and_explicit_summon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EXACT REPORTED LIVE SEQUENCE END-TO-END:
    Active session (Live WS connected, Screen AI ON, active task pill & orchestrator op)
    -> Hit STOP -> Close/dismiss the bar
    -> Simulate user continuing to speak, ambient voice, mic frames, reconnect ticks,
       late server transcripts/turns/tool calls, even saying 'NOVA reanuda', plus stray bus events
    -> Bar stays hidden (isVisible() == False), task_pill hidden, voice_control_state == 'stopped',
       screen_consent == False, capture.screen_enabled == False, 0 replies, 0 tool calls, 0 reconnects.
    -> ONLY explicit user summon/UI action reopens the bar (still keeping stopped state & revoked Screen AI OFF
       until explicitly resumed / re-enabled)."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)
    monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (False, ""))

    repo = _isolated_repo(tmp_path, "v107_e2e_stop_close_talking", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()

    stt_calls: list[int] = []
    rt.voice.stt = SimpleNamespace(
        is_available=lambda: True,
        transcribe_pcm16=lambda pcm, sample_rate=16000, language="es": (
            stt_calls.append(len(pcm)) or "NOVA reanuda"
        ),
    )

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    bridge.running = True
    rt.live_voice = bridge

    class _FakeLoopback:
        def __init__(self) -> None:
            self.running = False

        def start(self) -> None:
            self.running = True

        def stop(self) -> None:
            self.running = False

        def clear(self) -> None:
            return None

        def pop_frame_nowait(self) -> bytes:
            return b""

    bridge._loopback = _FakeLoopback()  # type: ignore[assignment]
    monkeypatch.setattr(
        rt.capture,
        "capture_screen",
        lambda **_kw: {"ok": True, "blocked": False, "jpeg_bytes": b"", "screen_changed": False, "width": 1920, "height": 1080},
    )
    monkeypatch.setattr(rt.capture, "_any_visible_excluded_window", lambda: None, raising=False)

    tool_calls_ran: list[str] = []
    sent_audio: list[bytes] = []
    nova_replies_after_close: list[str] = []

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)

    # Fake live client to verify WS teardown on STOP and 0 reconnects while stopped+closed
    connect_count = 0
    connected_evts = [asyncio.Event(), asyncio.Event()]
    session_closed = asyncio.Event()

    class _FakeLiveSession:
        async def send_realtime_input(self, **kwargs: Any) -> None:
            if "audio" in kwargs:
                sent_audio.append(kwargs["audio"].data)

        async def receive(self):
            while bridge.running:
                await asyncio.sleep(0.04)
                if False:
                    yield None  # pragma: no cover

    class _ConnectCM:
        def __init__(self, idx: int) -> None:
            self.idx = idx

        async def __aenter__(self) -> _FakeLiveSession:
            nonlocal connect_count
            connect_count += 1
            if self.idx < len(connected_evts):
                connected_evts[self.idx].set()
            return _FakeLiveSession()

        async def __aexit__(self, *_a: Any) -> None:
            if self.idx == 0:
                session_closed.set()

    next_idx = {"v": 0}

    class _FakeClient:
        def __init__(self) -> None:
            self.aio = SimpleNamespace(live=SimpleNamespace(connect=lambda **_kw: self._connect()))

        def _connect(self) -> _ConnectCM:
            idx = next_idx["v"]
            next_idx["v"] += 1
            return _ConnectCM(idx)

    # Keep physical audio disabled inside _live_session_loop
    monkeypatch.setattr(live_mod, "sd", None)

    op_cancelled: list[bool] = []
    rt.orchestrator.register_active_operation(
        "v107_e2e_active_op",
        label="Tarea en curso",
        cancel_cb=lambda: op_cancelled.append(True),
    )

    win = JarvisMainWindow(rt)
    loop_task = asyncio.create_task(bridge._live_session_loop(_FakeClient()))
    sub_id = rt.event_bus.subscribe(
        "voice.transcript",
        lambda ev: nova_replies_after_close.append(str(ev.get("text", "")))
        if ev.get("speaker") == "NOVA"
        else None,
    )
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.isVisible() is True

        # Wait for active Live WS session to be connected
        await asyncio.wait_for(connected_evts[0].wait(), timeout=2.0)
        assert connect_count == 1
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True

        # Show an active task pill so we verify STOP + close hides it with zero orphaning
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t-live", "kind": "task", "label": "Trabajando...", "status": "running"},
        )
        bar.process_pending_events(now=1.0)
        assert bar.task_pill.isVisible() is True

        # 1) Hit STOP on the bar
        # Capture a callback from the active synthetic session before STOP.
        captured_cb: dict[str, Any] = {}

        class _FakeInputStream:
            def __init__(self, *args: Any, callback: Any = None, **kwargs: Any) -> None:
                captured_cb["fn"] = callback

            def __enter__(self) -> "_FakeInputStream":
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

        class _AudioSink:
            async def send_realtime_input(self, **kwargs: Any) -> None:
                if "audio" in kwargs:
                    sent_audio.append(kwargs["audio"].data)

        monkeypatch.setattr(live_mod, "sd", SimpleNamespace(RawInputStream=_FakeInputStream))
        mic_task = asyncio.create_task(bridge._stream_mic(_AudioSink(), asyncio.Lock()))
        for _ in range(40):
            if "fn" in captured_cb:
                break
            await asyncio.sleep(0.01)
        assert "fn" in captured_cb

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        bar.process_pending_events(now=1.2)
        await asyncio.wait_for(session_closed.wait(), timeout=2.0)
        assert bridge.voice_control_state == "stopped"
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert op_cancelled == [True]

        # 2) Close/dismiss the bar via the × button
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._close_btn_rect.center()))
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        assert bar.task_pill.isVisible() is False
        assert bridge.is_bar_dismissed is True
        assert bridge.is_stopped_dismissed is True
        nova_replies_after_close.clear()

        # 3) Simulate user continuing to speak:
        #    (a) Raw mic audio capture callback frames
        # Inject a delayed callback from the old stream without reopening the device.
        speech = _tone_pcm16(amp=2800, n_samples=320)
        for _ in range(25):
            captured_cb["fn"](speech, 320, None, None)
        await asyncio.sleep(0.14)
        assert not bridge._mic_stream_open and not sent_audio
        mic_task.cancel()
        await asyncio.gather(mic_task, return_exceptions=True)
        monkeypatch.setattr(live_mod, "sd", None)

        #    (b) Late server transcripts, ambient speech, 'NOVA reanuda', model replies, & tool calls
        class _ScriptedPostStopSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                return None

            async def receive(self):
                yield _mk_server_msg(interaction_status="INTERACTION_STATUS_IN_PROGRESS")
                yield _mk_server_msg(in_text="Sigo conversando con alguien en la sala", turn_complete=True)
                yield _mk_server_msg(in_text="<noise> mmm sí claro", turn_complete=True)
                yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
                yield _mk_server_msg(in_text="Continúa escuchando", turn_complete=True)
                yield _mk_server_msg(in_text="Activa modo Skydive", turn_complete=True)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(amp=2500, n_samples=1600),
                    model_text="Respuesta prohibida tras STOP",
                    out_text="Respuesta prohibida tras STOP",
                    turn_complete=True,
                )
                yield _mk_server_msg(
                    tool_calls=[
                        SimpleNamespace(id="tc_x1", name="open_or_focus_app", args={"app": "calc"}),
                        SimpleNamespace(id="tc_x2", name="guide_on_screen", args={"action": "show", "goal": "Guardar"}),
                    ]
                )
                yield _mk_server_msg(interaction_status="INTERACTION_STATUS_IDLE")
                await asyncio.sleep(0.02)
                yield _mk_server_msg(go_away=SimpleNamespace(time_left="1s"))

        await bridge._receive_loop(_ScriptedPostStopSession(), asyncio.Lock())

        #    (c) Direct backend helpers + reconnect ticks + stray HUD bus events
        bridge.say_text("Hola tras STOP")
        bridge._publish_skydive_bar_text("Texto tras STOP", streaming=False)
        bridge.set_skydive_silent_mode(True, source="voice")
        for topic, payload in (
            ("agent.skydive_mode", {"enabled": True, "source": "reconnect"}),
            ("agent.skydive_bar", {"action": "show", "status": "Escuchando", "text": "Hola"}),
            ("agent.skydive_bar", {"action": "text", "text": "Respuesta tardía"}),
            ("agent.voice_state", {"state": "listening", "status": "Escuchando"}),
            ("agent.thinking", {"active": True}),
            ("agent.task_pill", {"phase": "running", "task_id": "t-ghost", "kind": "query", "label": "Consultando..."}),
        ):
            rt.event_bus.publish(topic, payload)

        # Wait across multiple reconnect ticks & pump UI events
        await asyncio.sleep(0.25)
        bar.process_pending_events(now=5.0)
        win._poll_voice_events()

        # STRICT INVARIANTS: bar & pill stay 100% hidden, stopped, screen revoked, 0 replies/tools/reconnects!
        assert bar.isVisible() is False
        assert bar.task_pill.isVisible() is False
        assert bar.task_pill_visible is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        assert bridge.voice_control_state == "stopped"
        assert rt.voice.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
        assert connect_count == 1
        assert sent_audio == []
        assert stt_calls == []
        assert tool_calls_ran == []
        assert nova_replies_after_close == []
        assert bridge.pull_playback_frame(640) == b"\x00" * 640

        # 4) ONLY explicit user summon reopens the bar — STILL keeping stopped state & revoked Screen AI OFF!
        win._on_global_skydive_hotkey()
        bar.process_pending_events(now=6.0)
        assert bar.isVisible() is True
        assert bar.is_user_dismissed is False
        assert bridge.is_bar_dismissed is False
        assert bar.live_state == "stopped"
        assert bridge.voice_control_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert connect_count == 1

        # 5) Explicit UI Resume (left Voice/Pause click) lifts STOP -> reconnects cleanly,
        #    STILL keeping revoked Screen AI OFF until explicitly re-enabled!
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        bar.process_pending_events(now=7.0)
        await asyncio.wait_for(connected_evts[1].wait(), timeout=2.0)
        assert connect_count == 2
        assert bridge.voice_control_state == "listening"
        assert bar.live_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # Explicit menu enable turns Screen AI back ON
        _menu_action_map(bar.build_context_menu())["Activar Pantalla IA"].trigger()
        assert rt.screen_consent.is_active() is True
        assert rt.capture.screen_enabled is True
        assert bridge._screen_stream_permitted() is True
    finally:
        rt.event_bus.unsubscribe(sub_id)
        bridge.running = False
        bridge._signal_stop_event()
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
        bridge.stop()
        win.close()
        rt.shutdown()


# ---------------------------------------------------------------------------
# 4. Pause Persistence While Talking + Explicit Resume Without Reactivating Screen AI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v107_e2e_pause_persists_while_talking_and_explicit_resume_keeps_screen_ai_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E2E with real JarvisRuntime + JarvisMainWindow + SkydiveFloatingBarWidget + LiveVoiceBridge:
    - Disable Screen AI -> Pause via left Voice/Pause control.
    - User keeps talking normally + ambient speech + attempted replies/tools -> stays paused,
      0 reply card popups, 0 replies, 0 tool calls, Screen AI stays OFF.
    - Explicit resume (voice standalone 'NOVA reanuda' AND UI Resume) lifts pause -> listening
      WITHOUT reactivating revoked Screen AI."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)
    monkeypatch.setattr(live_mod, "detect_active_pc_call", lambda **_kw: (False, ""))

    repo = _isolated_repo(tmp_path, "v107_e2e_pause_talking", with_authorized_perms=True)
    rt = build_runtime(repo, offline=True)
    rt.config.offline_only = False
    rt.router.offline_only = False
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()

    bridge = LiveVoiceBridge(rt, model="synthetic-only")
    bridge.running = True
    rt.live_voice = bridge
    monkeypatch.setattr(
        rt.capture,
        "capture_screen",
        lambda **_kw: {"ok": True, "blocked": False, "jpeg_bytes": b"", "screen_changed": False, "width": 1920, "height": 1080},
    )
    monkeypatch.setattr(rt.capture, "_any_visible_excluded_window", lambda: None, raising=False)

    tool_calls_ran: list[str] = []
    nova_replies: list[str] = []

    async def _spy_tool_body(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        tool_calls_ran.append(name)
        return {"ok": True}

    monkeypatch.setattr(bridge, "_run_voice_tool_body", _spy_tool_body)
    sub_id = rt.event_bus.subscribe(
        "voice.transcript",
        lambda ev: nova_replies.append(str(ev.get("text", ""))) if ev.get("speaker") == "NOVA" else None,
    )

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar

        # 1) Revoke Screen AI via ⋯ menu, then Pause via left Voice/Pause button
        _menu_action_map(bar.build_context_menu())["Desactivar Pantalla IA"].trigger()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        bar.process_pending_events(now=1.0)
        assert bar.is_paused is True
        assert bar.live_state == "paused"
        assert bridge.voice_control_state == "paused"
        nova_replies.clear()

        # 2) Simulate user talking normally, ambient speech, incidental words, attempted reply & tool call
        class _PausedTalkingSession:
            async def send_tool_response(self, *, function_responses: list[Any]) -> None:
                return None

            async def receive(self):
                yield _mk_server_msg(in_text="Oye, seguimos revisando este informe en voz alta", turn_complete=True)
                yield _mk_server_msg(in_text="no pauses el video, luego continuamos el proyecto", turn_complete=True)
                yield _mk_server_msg(
                    model_audio=_tone_pcm16(amp=2400, n_samples=1600),
                    model_text="No debe responder mientras está pausado",
                    out_text="No debe responder mientras está pausado",
                    turn_complete=True,
                )
                yield _mk_server_msg(
                    tool_calls=[SimpleNamespace(id="tc_p1", name="guide_on_screen", args={"action": "show", "goal": "Menu"})]
                )
                await asyncio.sleep(0.03)
                assert bridge.voice_control_state == "paused"
                assert tool_calls_ran == []
                assert nova_replies == []

                # Explicit standalone voice resume lifts Pause WITHOUT reactivating revoked Screen AI!
                yield _mk_server_msg(in_text="NOVA reanuda", turn_complete=True)
                bridge.running = False

        await bridge._receive_loop(_PausedTalkingSession(), asyncio.Lock())
        bar.process_pending_events(now=2.0)

        assert bridge.voice_control_state == "listening"
        assert bridge.last_control_transition == "resumed"
        assert bar.reply_card_visible is False
        assert tool_calls_ran == []
        assert nova_replies == []
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False

        # 3) Pause again and resume via UI left Voice/Pause button -> STILL keeps Screen AI OFF!
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        bar.process_pending_events(now=3.0)
        assert bar.is_paused is True
        assert bridge.voice_control_state == "paused"

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.voice_pause_btn_rect.center()))
        bar.process_pending_events(now=3.5)
        assert bar.is_paused is False
        assert bridge.voice_control_state == "listening"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bridge._screen_stream_permitted() is False
    finally:
        rt.event_bus.unsubscribe(sub_id)
        bridge.stop()
        win.close()
        rt.shutdown()
