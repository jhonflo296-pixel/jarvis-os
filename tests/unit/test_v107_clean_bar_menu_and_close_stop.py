from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
import jarvis.ui.desktop as desktop_mod
from jarvis.app import build_runtime
from jarvis.ui.desktop import JarvisMainWindow, launch_desktop_ui
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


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
    p = QPainter(pm)
    bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.6)
    p.end()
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


class _FakeLiveVoice:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.voice_control_state = "listening"
        self._visual_paused = False
        self.pause_calls: list[str] = []
        self.resume_calls: list[dict[str, Any]] = []
        self.stop_calls: list[dict[str, Any]] = []
        self.submitted_texts: list[str] = []
        self.dismissed_calls: list[bool] = []
        self.shown_calls: int = 0

    def pause_session(self, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "paused"
        self._visual_paused = True
        self.pause_calls.append(source)
        return {"ok": True, "state": "paused"}

    def resume_session(self, *, reactivate_screen: bool = False, source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "listening"
        self._visual_paused = False
        self.resume_calls.append({"reactivate_screen": reactivate_screen, "source": source})
        return {"ok": True, "state": "listening", "reactivate_screen": reactivate_screen}

    def stop_session(self, reason: str = "", source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "stopped"
        self._visual_paused = False
        self.stop_calls.append({"reason": reason, "source": source})
        if self.runtime.screen_consent is not None:
            self.runtime.screen_consent.revoke()
        if self.runtime.capture is not None:
            self.runtime.capture.screen_enabled = False
        return {"ok": True, "state": "stopped"}

    def on_bar_dismissed(self, *, stopped: bool = False) -> None:
        self.dismissed_calls.append(bool(stopped))

    def on_bar_shown(self) -> None:
        self.shown_calls += 1

    def interrupt_audio(self) -> None:
        return None

    def submit_text_command(self, text: str) -> dict[str, Any]:
        self.submitted_texts.append(text)
        return {"ok": True, "route": "stub"}


def test_v107_clean_minimal_bar_dimensions_controls_and_inline_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compact opening shows ONLY the minimal uncluttered horizontal bar (~320-350x42-44),
    with 'Habla o escribe', left Voice/Pause control, STOP, discreet Menu, Close, and ZERO extra button row."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v107_clean_boot"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live

    created: list[JarvisMainWindow] = []
    snap: dict[str, Any] = {}
    orig_cls = desktop_mod.JarvisMainWindow

    def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_cls(runtime_arg)
        created.append(w)
        return w

    def _inspect_on_exec() -> int:
        w = created[0]
        bar = w.skydive_bar
        _render_bar(bar)
        snap["main_visible"] = w.isVisible()
        snap["orb_visible"] = w.compact_orb.isVisible()
        snap["bar_visible"] = bar.isVisible()
        snap["is_bar_mode"] = bar.is_bar_mode
        snap["width"] = bar.width()
        snap["height"] = bar.height()
        snap["placeholder"] = bar.inline_input.placeholderText()
        snap["inline_visible"] = bar.inline_input.isVisible()
        snap["has_trial_notice"] = bar.has_trial_notice
        snap["visible_controls"] = set(bar.visible_bar_controls.keys())
        snap["removed_empty"] = all(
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
        # Submit inline text directly
        bar.inline_input.setText("¿Qué hora es?")
        bar.inline_input.returnPressed.emit()
        snap["submitted"] = list(fake_live.submitted_texts)
        snap["input_after"] = bar.inline_input.text()
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)
    rc = launch_desktop_ui(rt, compact=True)
    assert rc == 0
    assert snap["main_visible"] is False
    assert snap["orb_visible"] is False
    assert snap["bar_visible"] is True
    assert snap["is_bar_mode"] is True
    assert 320 <= snap["width"] <= 350
    assert 42 <= snap["height"] <= 44
    assert snap["placeholder"] == "Habla o escribe"
    assert snap["inline_visible"] is True
    assert snap["has_trial_notice"] is False
    assert snap["visible_controls"] == {"voice_pause", "inline_input", "stop", "menu", "close"}
    assert snap["removed_empty"] is True
    assert snap["submitted"] == ["¿Qué hora es?"]
    assert snap["input_after"] == ""


def test_v107_left_voice_pause_control_and_conditional_whiteboard_marks_and_drag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Left Voice/Pause control toggles Pause/Resume without reactivating revoked Screen AI;
    '✕ Marcas' appears ONLY when annotations are active; bar drags smoothly with task_pill."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v107_voice_marks_drag"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = False
    rt.screen_consent.revoke()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        _render_bar(bar)

        # Clicking left Voice/Pause control pauses then resumes WITHOUT reactivating revoked Screen AI
        vp_center = bar.voice_pause_btn_rect.center()
        assert bar._hit_test_button(vp_center) == "voice_pause"
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, vp_center))
        assert bar.is_paused is True
        assert bar.live_state == "paused"
        assert len(fake_live.pause_calls) == 1
        assert rt.screen_consent.is_active() is False

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, vp_center))
        assert bar.is_paused is False
        assert bar.live_state == "listening"
        assert fake_live.resume_calls[-1]["reactivate_screen"] is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # '✕ Marcas' chip appears ONLY when annotations are active
        assert "clear_marks" not in bar.visible_bar_controls
        rt.event_bus.publish(
            "agent.guidance",
            {"action": "show", "annotations": [{"kind": "circle", "x": 100, "y": 100, "w": 40, "h": 20}]},
        )
        bar.process_pending_events(now=1.0)
        assert "clear_marks" in bar.visible_bar_controls
        assert not bar.clear_marks_btn_rect.isEmpty()
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        assert bar.has_active_annotations is False
        assert "clear_marks" not in bar.visible_bar_controls

        # Drag on bar handle moves bar + aligned task_pill without blocking inline input
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t1", "kind": "task", "label": "Procesando...", "status": "running"},
        )
        bar.process_pending_events(now=2.0)
        assert bar.task_pill.isVisible() is True
        assert bar._is_drag_zone(bar.inline_input_rect.center()) is False
        drag_local = QPointF(bar._wave_rect.right() + 8.0, bar._pill_rect.center().y())
        assert bar._is_drag_zone(drag_local) is True
        start_bar = QPoint(bar.pos())
        start_g = QPointF(float(start_bar.x()) + drag_local.x(), float(start_bar.y()) + drag_local.y())
        end_g = QPointF(start_g.x() + 90.0, start_g.y() + 40.0)
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, drag_local, start_g))
        bar.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, drag_local, end_g))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, drag_local, end_g, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.pos() != start_bar
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP
    finally:
        win.close()
        rt.shutdown()


def test_v107_clean_menu_live_status_rows_actions_and_settings_submenu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Menu (⋯) exposes live read-only Voice & Screen AI status rows, direct 1-click actions,
    on-demand last reply, Mission Center (8 tabs + LLAMADAS: AUTO), and clean Ajustes submenu."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v107_menu"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.menu_btn_rect.center()))
        assert bar._last_menu is not None
        items = _menu_action_map(bar._last_menu)

        # Concise read-only status line at top (v108 ultra-clean menu)
        assert "Voz: Escuchando · Pantalla IA: Activa" in items
        assert items["Voz: Escuchando · Pantalla IA: Activa"].isEnabled() is False
        assert all(a.menu() is None for a in bar._last_menu.actions())

        # Direct 1-click actions only (zero Ajustes configuration wall; dynamic reply/marks absent when empty)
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
        assert "Ver última respuesta" not in items
        assert "Quitar marcas" not in items

        # Dynamic 'Quitar marcas' appears when annotations are active
        rt.event_bus.publish(
            "agent.guidance",
            {"action": "show", "annotations": [{"kind": "oval", "x": 100, "y": 100, "w": 40, "h": 20}]},
        )
        bar.process_pending_events(now=1.0)
        items_marks = _menu_action_map(bar.build_context_menu())
        assert "Quitar marcas" in items_marks
        items_marks["Quitar marcas"].trigger()
        assert bar.has_active_annotations is False

        # No trial/preview text in menu
        assert not any(tok in k.lower() for k in items for tok in ("trial", "preview", "beta", "experimental"))

        # Open Mission Center via menu -> all 8 tabs + LLAMADAS: AUTO intact
        items["Abrir Centro de Misión"].trigger()
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"

        # Programmatic compatibility helpers still work cleanly
        win.switch_to_compact(force_skydive=True)
        assert bar._quick_toggle_screen_ai() is False
        assert rt.screen_consent.is_active() is False
        menu2 = bar.build_context_menu()
        items2 = _menu_action_map(menu2)
        assert "Voz: Escuchando · Pantalla IA: Desactivada" in items2
        assert "Activar Pantalla IA" in items2

        bar.collapse_to_cloud()
        assert bar.is_cloud_mode is True
        bar.expand_to_bar()
        assert bar.is_bar_mode is True
        assert bar.open_mission_center() is True
        assert win.isVisible() is True
    finally:
        win.close()
        rt.shutdown()


def test_v107_reply_card_suppressed_by_default_preserved_in_history_and_on_demand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal conversation NEVER pops open the detached big reply card below the bar;
    responses are preserved in last_reply_text, reply_history, Mission Center chat_log,
    and viewable on demand via menu 'Ver última respuesta' / show_reply_card_now()."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v107_reply_card"), offline=True)
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.auto_show_reply_card is False
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT

        # Normal conversation reply via agent.skydive_bar action="text" + voice.transcript
        reply = "La capital de Francia es París."
        rt.event_bus.publish("voice.transcript", {"speaker": "NOVA", "text": reply})
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": reply, "streaming": False})
        bar.process_pending_events(now=5.0)
        win._poll_voice_events()

        # Bar stays compact (44px) with ZERO detached reply card popped open!
        assert bar.reply_card_visible is False
        assert bar._card_rect.isEmpty() is True
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == reply
        assert reply in bar.reply_history
        assert reply in win.chat_log.toPlainText()

        # Also action="show" with text stores reply without popping open _card_rect
        reply2 = "El resultado verificado es 391."
        rt.event_bus.publish("agent.skydive_bar", {"action": "show", "status": "Listo", "text": reply2})
        bar.process_pending_events(now=6.0)
        assert bar.reply_card_visible is False
        assert bar._card_rect.isEmpty() is True
        assert bar.last_reply_text == reply2
        assert bar.reply_history[-2:] == [reply, reply2]

        # On-demand view via ⋯ menu -> "Ver última respuesta" opens the card cleanly
        menu = bar.build_context_menu()
        items = _menu_action_map(menu)
        assert items["Ver última respuesta"].isEnabled() is True
        items["Ver última respuesta"].trigger()
        assert bar.reply_card_visible is True
        assert not bar._card_rect.isEmpty()
        assert bar.reply_text == reply2
        _render_bar(bar)

        # Clicking card × dismisses it cleanly while preserving last_reply_text
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._card_dismiss_rect.center()))
        assert bar.reply_card_visible is False
        assert bar._card_rect.isEmpty() is True
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == reply2

        # Re-open programmatically and verify next user turn auto-dismisses it
        assert bar.show_reply_card_now(now=7.0) is True
        assert bar.reply_card_visible is True
        rt.event_bus.publish("agent.skydive_bar", {"action": "user", "text": "Siguiente pregunta"})
        bar.process_pending_events(now=7.5)
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT
    finally:
        win.close()
        rt.shutdown()


def test_v107_stop_then_close_bar_stays_hidden_across_talking_and_bus_events_until_explicit_summon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CRITICAL LIVE BUG FIX:
    Active session -> STOP -> Close bar -> incoming bus/voice/text/task_pill/skydive_mode events
    MUST NEVER re-show the bar or float an orphaned task_pill.
    ONLY explicit user summon reopens the bar (still keeping revoked Screen AI OFF and stopped state)."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v107_stop_close"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.isVisible() is True
        assert bar.is_user_dismissed is False

        # Start a task pill so we verify closing also hides task_pill without orphaning it
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t-stop", "kind": "task", "label": "Buscando...", "status": "running"},
        )
        bar.process_pending_events(now=1.0)
        assert bar.task_pill.isVisible() is True

        # 1) Hit STOP
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert fake_live.voice_control_state == "stopped"

        # 2) Close/dismiss the bar via the × button on the bar
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._close_btn_rect.center()))
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        assert bar.live_state == "stopped"
        assert bar.task_pill.isVisible() is False
        assert bar.composer.isVisible() is False
        assert fake_live.dismissed_calls == [True]

        # 3) Flood ALL background/voice/HUD bus events simulating user still talking & late events
        for topic, payload in (
            ("agent.skydive_mode", {"enabled": True, "source": "reconnect"}),
            ("agent.skydive_bar", {"action": "show", "status": "Escuchando", "text": "Hola"}),
            ("agent.skydive_bar", {"action": "text", "text": "Respuesta tardía mientras hablabas"}),
            ("agent.skydive_bar", {"action": "sources", "summary": "Fuentes", "sources": [{"title": "X", "url": "https://example.com"}]}),
            ("agent.skydive_bar", {"action": "user", "text": "sigo hablando en la habitación"}),
            ("agent.skydive_bar", {"action": "status", "status": "Escuchando"}),
            ("agent.voice_state", {"state": "listening", "status": "Escuchando"}),
            ("agent.thinking", {"active": True}),
            ("agent.cursor", {"state": "moving", "x": 100, "y": 100}),
            ("agent.task_pill", {"phase": "running", "task_id": "t-ghost", "kind": "query", "label": "Consultando..."}),
            ("task.updated", {"task_id": "t-ghost2", "status": "running", "label": "Ejecutando..."}),
        ):
            rt.event_bus.publish(topic, payload)
        bar.process_pending_events(now=5.0)

        # Bar & pill & composer MUST remain 100% hidden and stopped!
        assert bar.isVisible() is False
        assert bar.is_active is False
        assert bar.is_user_dismissed is True
        assert bar.is_stopped_dismissed is True
        assert bar.live_state == "stopped"
        assert bar.task_pill.isVisible() is False
        assert bar.task_pill_visible is False
        assert bar.composer.isVisible() is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 4) Explicit user summon (global hotkey / tray "Mostrar barra") reopens bar
        #    while KEEPING stopped state and revoked Screen AI OFF!
        shown_before = fake_live.shown_calls
        win._on_global_skydive_hotkey()
        assert bar.isVisible() is True
        assert bar.is_active is True
        assert bar.is_user_dismissed is False
        assert bar.live_state == "stopped"
        assert bar.screen_ai_active is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert fake_live.shown_calls == shown_before + 1

        # 5) Dismiss via menu "Ocultar barra" and verify user_initiated=True event can reopen it
        menu = bar.build_context_menu()
        _menu_action_map(menu)["Ocultar barra"].trigger()
        assert bar.isVisible() is False
        assert bar.is_user_dismissed is True
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "show", "status": "Detenido", "user_initiated": True},
        )
        bar.process_pending_events(now=8.0)
        assert bar.isVisible() is True
        assert bar.is_user_dismissed is False
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
    finally:
        win.close()
        rt.shutdown()
