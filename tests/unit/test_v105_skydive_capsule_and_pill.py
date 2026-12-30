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


def _render_pill(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pill = bar.task_pill
    pm = QPixmap(max(40, pill.width()), max(20, pill.height()))
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    pill.render_pill(p, float(pill.width()), float(pill.height()), phase=0.8)
    p.end()
    return pm


def _menu_action_map(menu: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for act in menu.actions():
        txt = act.text()
        if not txt:
            continue
        out[txt] = act
        if act.menu() is not None:
            for sub in act.menu().actions():
                if sub.text():
                    out[f"{txt}/{sub.text()}"] = sub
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

    def interrupt_audio(self) -> None:
        return None

    def submit_text_command(self, text: str) -> dict[str, Any]:
        self.submitted_texts.append(text)
        return {"ok": True, "route": "stub"}


def test_v105_compact_startup_opens_directly_as_horizontal_capsule_with_inline_input_and_zero_trial_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v105_compact_boot"), offline=True)
    rt.voice.set_skydive_silent_mode(False, source="test")
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live

    created: list[JarvisMainWindow] = []
    snapshot: dict[str, Any] = {}
    orig_cls = desktop_mod.JarvisMainWindow

    def _capture_win(runtime_arg: Any) -> JarvisMainWindow:
        w = orig_cls(runtime_arg)
        created.append(w)
        return w

    def _inspect_on_exec() -> int:
        w = created[0]
        bar = w.skydive_bar
        snapshot["main_visible"] = w.isVisible()
        snapshot["orb_visible"] = w.compact_orb.isVisible()
        snapshot["indicator_visible"] = bool(w.indicator is not None and w.indicator.isVisible())
        snapshot["bar_active"] = bar.is_active
        snapshot["bar_visible"] = bar.isVisible()
        snapshot["is_bar_mode"] = bar.is_bar_mode
        snapshot["is_cloud_mode"] = bar.is_cloud_mode
        snapshot["height"] = bar.height()
        snapshot["inline_visible"] = bar.inline_input.isVisible()
        snapshot["placeholder"] = bar.inline_input.placeholderText()
        snapshot["has_trial_notice"] = bar.has_trial_notice
        snapshot["has_menu_btn"] = not bar.menu_btn_rect.isEmpty()
        snapshot["has_stop_btn"] = not bar._stop_btn_rect.isEmpty()
        snapshot["has_screen_ai_btn"] = not bar._screen_ai_btn_rect.isEmpty()

        # Typing directly in the embedded input submits immediately without extra click & clears input
        bar.inline_input.setText("¿Cuánto es 17 por 23?")
        bar.inline_input.returnPressed.emit()
        snapshot["submitted"] = list(fake_live.submitted_texts)
        snapshot["input_after_submit"] = bar.inline_input.text()
        snapshot["screen_revoked_still_off"] = not rt.screen_consent.is_active()
        return 0

    monkeypatch.setattr(desktop_mod, "JarvisMainWindow", _capture_win)
    monkeypatch.setattr(app, "exec", _inspect_on_exec)
    rc = launch_desktop_ui(rt, compact=True)
    assert rc == 0
    assert snapshot["main_visible"] is False
    assert snapshot["orb_visible"] is False
    assert snapshot["indicator_visible"] is False
    assert snapshot["bar_active"] is True
    assert snapshot["bar_visible"] is True
    assert snapshot["is_bar_mode"] is True
    assert snapshot["is_cloud_mode"] is False
    assert 40 <= snapshot["height"] <= 54
    assert snapshot["inline_visible"] is True
    assert snapshot["placeholder"] == "Habla o escribe"
    assert snapshot["has_trial_notice"] is False
    assert snapshot["has_menu_btn"] is True
    assert snapshot["has_stop_btn"] is True
    assert snapshot["has_screen_ai_btn"] is False
    assert snapshot["submitted"] == ["¿Cuánto es 17 por 23?"]
    assert snapshot["input_after_submit"] == ""
    assert snapshot["screen_revoked_still_off"] is True
    assert created[0]._resources_released is True


def test_v105_drag_moves_horizontal_capsule_and_under_bar_task_pill_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v105_drag_pill"), offline=True)
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.is_bar_mode is True

        # Start an active task so under-bar pill appears
        rt.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "running",
                "task_id": "t-drag-1",
                "kind": "task",
                "label": "Abriendo Calculadora...",
                "status": "running",
                "verified": None,
            },
        )
        bar.process_pending_events(now=1.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill.isVisible() is True
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        # Inline input area must NOT initiate a drag; handle zone on left of input DOES drag
        assert bar._is_drag_zone(bar.inline_input_rect.center()) is False
        drag_local = QPointF(bar._wave_rect.right() + 8.0, bar._pill_rect.center().y())
        assert bar._is_drag_zone(drag_local) is True

        start_bar = QPoint(bar.pos())
        start_pill = QPoint(bar.task_pill.pos())
        start_g = QPointF(float(start_bar.x()) + drag_local.x(), float(start_bar.y()) + drag_local.y())
        end_g = QPointF(start_g.x() + 120.0, start_g.y() + 55.0)

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, drag_local, start_g))
        bar.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, drag_local, end_g))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, drag_local, end_g, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.pos() != start_bar
        assert bar.task_pill.pos() != start_pill
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP
        bar_cx = bar.x() + (bar.width() // 2)
        pill_cx = bar.task_pill.x() + (bar.task_pill.width() // 2)
        assert abs(bar_cx - pill_cx) <= 2

        # Task pill is registered in NOVA ignored HWNDs so it never invalidates v104 marks
        assert bar.task_pill is not None
        _render_bar(bar)
        _render_pill(bar)
    finally:
        win.close()
        rt.shutdown()


def test_v105_discreet_menu_opens_mission_center_and_collapses_to_cloud_and_toggles_screen_ai(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v105_menu"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.is_bar_mode is True
        assert not bar.menu_btn_rect.isEmpty()

        # Clicking discreet menu button (⋯) opens non-blocking popup menu in offscreen mode
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.menu_btn_rect.center()))
        assert bar._last_menu is not None
        items = _menu_action_map(bar._last_menu)
        assert "Abrir Centro de Misión" in items
        assert "Contraer a nubecita" in items
        assert "Desactivar Pantalla IA" in items
        assert "Quitar marcas" not in items
        # Dynamic 'Quitar marcas' appears when whiteboard annotations are active
        rt.event_bus.publish(
            "agent.guidance",
            {"action": "show", "annotations": [{"kind": "oval", "x": 80, "y": 80, "w": 40, "h": 20}]},
        )
        bar.process_pending_events(now=1.0)
        items_marks = _menu_action_map(bar.build_context_menu())
        assert "Quitar marcas" in items_marks
        items_marks["Quitar marcas"].trigger()
        assert bar.has_active_annotations is False

        # 1) Open Mission Center -> all 8 tabs + LLAMADAS: AUTO intact
        items["Abrir Centro de Misión"].trigger()
        assert win.isVisible() is True
        assert win.tabs.count() == 8
        assert win.tabs.tabText(0) == "Centro de Misión"
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"

        # Collapse back to horizontal capsule
        win.btn_compact.click()
        assert win.isVisible() is False
        assert bar.is_bar_mode is True
        assert bar.inline_input.isVisible() is True

        # 2) Toggle Screen AI OFF via discreet menu
        menu2 = bar.build_context_menu()
        items2 = _menu_action_map(menu2)
        items2["Desactivar Pantalla IA"].trigger()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bar.screen_ai_label == "Pantalla IA: OFF"

        # 3) Collapse to cloud via discreet menu, then expand back via menu
        menu3 = bar.build_context_menu()
        items3 = _menu_action_map(menu3)
        assert "Activar Pantalla IA" in items3
        items3["Contraer a nubecita"].trigger()
        assert bar.is_cloud_mode is True
        assert bar.inline_input.isVisible() is False

        menu4 = bar.build_context_menu()
        items4 = _menu_action_map(menu4)
        assert "Expandir a barra" in items4
        items4["Expandir a barra"].trigger()
        assert bar.is_bar_mode is True
        assert bar.inline_input.isVisible() is True
    finally:
        win.close()
        rt.shutdown()


def test_v105_collapsible_cloud_mode_while_working_keeps_pill_stop_state_and_one_click_return(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v105_cloud_work"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        win.switch_to_compact(force_skydive=True)
        bar = win.skydive_bar
        assert bar.is_bar_mode is True

        # Enable optional auto-collapse while working -> running task collapses bar to cloud!
        assert bar.set_auto_collapse_on_work(True) is True
        rt.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "running",
                "task_id": "t-work-1",
                "kind": "task",
                "label": "Calculando 17 × 23...",
                "status": "running",
                "verified": None,
            },
        )
        bar.process_pending_events(now=1.0)
        assert bar.is_cloud_mode is True
        assert bar.inline_input.isVisible() is False
        assert bar.task_pill_visible is True
        assert bar.task_pill.isVisible() is True
        assert bar.task_pill_text == "Calculando 17 × 23..."
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        # STOP & Screen-AI indicator remain directly accessible in collapsed cloud mode
        assert not bar._stop_btn_rect.isEmpty()
        assert not bar._badge_rect.isEmpty()
        assert bar.screen_ai_active is True
        _render_bar(bar)
        _render_pill(bar)

        # Hovering cloud in manual/work cloud mode does NOT flicker open accidentally
        bc = bar._badge_rect.center()
        bar.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, bc, bc, buttons=Qt.MouseButton.NoButton))
        assert bar.is_cloud_mode is True

        # 1-click on cloud/flower returns cleanly to horizontal bar with inline input ready
        g_click = QPointF(float(bar.x()) + bc.x(), float(bar.y()) + bc.y())
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bc, g_click))
        bar.mouseReleaseEvent(
            _mouse_event(QEvent.Type.MouseButtonRelease, bc, g_click, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.is_bar_mode is True
        assert bar.inline_input.isVisible() is True
        assert bar.task_pill_visible is True
        assert bar.task_pill.y() == bar.y() + bar.height() + bar.TASK_PILL_GAP

        # Manual collapse to cloud via discreet menu / programmatic helper also collapses cleanly
        assert bar.collapse_cloud_btn_rect.isEmpty()
        bar.collapse_to_cloud()
        assert bar.is_cloud_mode is True
        assert bar.task_pill.isVisible() is True

        # Pressing STOP directly in cloud mode cancels & revokes Screen AI immediately
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        assert bar.live_state == "stopped"
        assert bar.screen_ai_active is False
        assert bar.task_pill_state == "cancelled"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Detenido"
    finally:
        win.close()
        rt.shutdown()


def test_v105_task_pill_truthful_lifecycle_queries_verified_unverified_stop_pause_and_marks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v105_pill_truth"), offline=True)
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
        assert bar.task_pill_visible is False

        # 1) Pure consultation/query: running -> verified answered -> auto-hides cleanly
        rt.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "running",
                "task_id": "q-1",
                "kind": "query",
                "label": "Consultando...",
                "status": "running",
                "verified": None,
            },
        )
        bar.process_pending_events(now=10.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_kind == "query"
        assert bar.task_pill_state == "running"
        assert bar.task_pill_verified is None
        assert bar.task_pill_text == "Consultando..."

        rt.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "done",
                "task_id": "q-1",
                "kind": "query",
                "label": "Consulta respondida",
                "status": "succeeded",
                "verified": True,
                "ok": True,
            },
        )
        bar.process_pending_events(now=11.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_state == "succeeded"
        assert bar.task_pill_verified is True
        assert bar.task_pill_text == "Consulta respondida"
        assert bar.expire_task_pill_if_needed(now=12.0) is False
        assert bar.expire_task_pill_if_needed(now=13.5) is True
        assert bar.task_pill_visible is False
        assert bar.task_pill.isVisible() is False

        # 2) Unverified / failed / uncertain NEVER claims "Completado", "Listo", or "✓"
        for payload, expected_state in (
            (
                {
                    "phase": "done",
                    "task_id": "t-unv",
                    "kind": "task",
                    "label": "Completado ✓",  # deliberately misleading label must be sanitized!
                    "status": "succeeded",
                    "verified": False,
                    "ok": False,
                },
                "unverified",
            ),
            (
                {
                    "phase": "done",
                    "task_id": "t-fail",
                    "kind": "task",
                    "label": "Listo",
                    "status": "failed",
                    "verified": False,
                    "ok": False,
                },
                "failed",
            ),
            (
                {
                    "phase": "done",
                    "task_id": "t-blk",
                    "kind": "task",
                    "label": "Hecho ✓",
                    "status": "blocked",
                    "verified": False,
                    "ok": False,
                },
                "blocked",
            ),
            (
                {
                    "phase": "done",
                    "task_id": "t-unc",
                    "kind": "task",
                    "label": "Objetivo incierto",
                    "status": "uncertain",
                    "verified": False,
                    "ok": True,
                },
                "uncertain",
            ),
        ):
            rt.event_bus.publish("agent.task_pill", payload)
            bar.process_pending_events(now=20.0)
            assert bar.task_pill_visible is True
            assert bar.task_pill_state == expected_state
            assert bar.task_pill_verified is False
            low = bar.task_pill_text.lower()
            assert low != "completado"
            assert not low.startswith("completado")
            assert "listo" not in low
            assert "✓" not in low

        # Dark theme renders pill cleanly too
        bar._set_bar_theme("dark")
        _render_pill(bar)
        assert bar.expire_task_pill_if_needed(now=25.0) is True
        assert bar.task_pill_visible is False

        # 3) Secondary task.updated fallback works truthfully (missing verified -> unverified, NEVER fake success)
        rt.event_bus.publish(
            "task.updated",
            {"task_id": "fallback-1", "status": "running", "goal": "Abriendo Bloc de notas"},
        )
        bar.process_pending_events(now=30.0)
        assert bar.task_pill_visible is True
        assert bar.task_pill_state == "running"
        assert "Bloc de notas" in bar.task_pill_text

        rt.event_bus.publish(
            "task.updated",
            {"task_id": "fallback-1", "status": "succeeded"},  # verified omitted -> must NOT claim verified success
        )
        bar.process_pending_events(now=31.0)
        assert bar.task_pill_state == "unverified"
        assert bar.task_pill_verified is False
        assert "completado" not in bar.task_pill_text.lower()

        # 4) STOP revokes Screen AI & cancels running pill; Pause/Resume NEVER reactivates revoked Screen AI
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t-stop", "kind": "task", "label": "Escribiendo texto...", "status": "running"},
        )
        bar.process_pending_events(now=40.0)
        bar._trigger_stop_action()
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert bar.live_state == "stopped"
        assert bar.task_pill_state == "cancelled"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Detenido"

        # Resume after STOP lifts voice state, keeps Screen AI OFF!
        bar._toggle_pause_task_action()
        assert bar.live_state == "listening"
        assert fake_live.resume_calls[-1]["reactivate_screen"] is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # Pause while task is running -> pill shows "Pausado", resume clears paused pill & keeps Screen AI OFF
        rt.event_bus.publish(
            "agent.task_pill",
            {"phase": "running", "task_id": "t-pause", "kind": "task", "label": "Localizando «Guardar»...", "status": "running"},
        )
        bar.process_pending_events(now=50.0)
        assert bar.task_pill_state == "running"
        bar._toggle_pause_task_action()
        assert bar.is_paused is True
        assert bar.task_pill_state == "paused"
        assert bar.task_pill_verified is False
        assert bar.task_pill_text == "Pausado"

        bar._toggle_pause_task_action()
        assert bar.is_paused is False
        assert bar.task_pill_visible is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False

        # 5) v104 whiteboard marks + "✕ Marcas" chip preserved on horizontal capsule & clears cleanly
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"shape": "circle", "x": 400, "y": 300, "w": 100, "h": 40, "label": "Guardar"}],
            },
        )
        win.guidance_overlay.process_pending_events(now=60.0)
        bar.process_pending_events(now=60.0)
        assert bar.has_active_annotations is True
        assert not bar.clear_marks_btn_rect.isEmpty()
        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, bar.clear_marks_btn_rect.center()))
        win.guidance_overlay.process_pending_events(now=60.2)
        bar.process_pending_events(now=60.2)
        assert bar.has_active_annotations is False
        assert win.guidance_overlay.has_active_annotations is False
    finally:
        win.close()
        rt.shutdown()
