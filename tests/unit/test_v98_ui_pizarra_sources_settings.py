from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.ui.agent_cursor import JarvisAgentCursorWidget
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import GlobalSkydiveHotkeyListener, SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v98_ui") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _make_mouse_event(
    event_type: QEvent.Type,
    local_pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(event_type, local_pos, local_pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _luminance(col: QColor) -> float:
    return 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()


def _median_surface_luminance(img: QImage, x0: int, y0: int, x1: int, y1: int) -> float:
    vals: list[float] = []
    for y in range(max(0, y0), min(img.height(), y1), 2):
        for x in range(max(0, x0), min(img.width(), x1), 2):
            c = img.pixelColor(x, y)
            if c.alpha() > 200:
                vals.append(_luminance(c))
    assert vals
    vals.sort()
    return vals[len(vals) // 2]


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


class _MockScreen:
    def __init__(self, geo: QRect, dpr: float, virtual_geo: QRect | None = None) -> None:
        self._geo = geo
        self._dpr = dpr
        self._vgeo = virtual_geo or geo

    def geometry(self) -> QRect:
        return self._geo

    def virtualGeometry(self) -> QRect:  # noqa: N802 - Qt API
        return self._vgeo

    def devicePixelRatio(self) -> float:  # noqa: N802 - Qt API
        return self._dpr


def test_guidance_overlay_multimonitor_dpr_and_dynamic_move_resize_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v98_ov_edit"), offline=True)
    ov = ScreenGuidanceOverlayWidget(rt)
    cur = JarvisAgentCursorWidget(rt)
    try:
        # Multi-monitor virtual geometry + mixed DPI resolution
        s1 = _MockScreen(QRect(0, 0, 1920, 1080), 1.0, QRect(0, 0, 3840, 1080))
        s2 = _MockScreen(QRect(1920, 0, 1920, 1080), 2.0, QRect(0, 0, 3840, 1080))
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "screens", staticmethod(lambda: [s1, s2]))
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: s1))
            ov._sync_screen_geometry()
            assert ov.geometry() == QRect(0, 0, 3840, 1080)
            assert ov._dpr_for_point(500.0, 300.0) == 1.0
            assert ov._dpr_for_point(4200.0, 400.0) == 2.0
            assert cur._dpr_for_point(500.0, 300.0) == 1.0
            assert cur._dpr_for_point(4200.0, 400.0) == 2.0

        # Dynamic move, resize, and delete via agent.guidance bus events
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [
                    {"kind": "box", "x": 200, "y": 200, "width": 100, "height": 40, "label": "Paso 1", "step_number": 1},
                    {"kind": "circle", "x": 500, "y": 300, "width": 50, "height": 50, "label": "Paso 2", "step_number": 2},
                ],
            },
        )
        ov.process_pending_events(now=10.0)
        assert len(ov._annotations) == 2

        rt.event_bus.publish("agent.guidance", {"action": "move", "step_number": 1, "x": 340, "y": 410})
        rt.event_bus.publish("agent.guidance", {"action": "resize", "step_number": 1, "width": 220, "height": 68})
        ov.process_pending_events(now=10.5)
        assert ov._annotations[0]["x"] == 340.0
        assert ov._annotations[0]["y"] == 410.0
        assert ov._annotations[0]["width"] == 220.0
        assert ov._annotations[0]["height"] == 68.0

        rt.event_bus.publish("agent.guidance", {"action": "delete", "step_number": 1})
        ov.process_pending_events(now=11.0)
        assert [a["step_number"] for a in ov._annotations] == [2]
        assert ov.isVisible() is True

        rt.event_bus.publish("agent.guidance", {"action": "delete", "step_number": 2})
        ov.process_pending_events(now=11.5)
        assert ov._annotations == []
        assert ov.isVisible() is False
    finally:
        ov.close()
        cur.close()
        rt.shutdown()


def test_guidance_overlay_fast_click_release_drag_cancel_edge_clamp_and_tab_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v98_ov_click"), offline=True)
    ov = ScreenGuidanceOverlayWidget(rt)
    try:
        ov.resize(1280, 720)
        ov.show_annotations(
            [
                {"kind": "circle", "x": 2, "y": 2, "width": 40, "height": 40, "label": "Esquina", "step_number": 1},
                {"kind": "box", "x": 400, "y": 300, "width": 140, "height": 48, "label": "Guardar", "step_number": 2},
            ],
            source_window_title="Dominios - Caffeine - Google Chrome",
            now=1.0,
        )

        # Edge clamping matches _paint_single_annotation (clamped to 8.0, 8.0)
        st_edge = ov.update_cursor_interaction(8.0, 8.0, False, dpr=1.0, now=1.1, complete_on_release=True)
        assert st_edge["hovered"] == 1

        # Drag-out cancel: press inside step 2, move outside, release -> NOT completed
        st_down = ov.update_cursor_interaction(400.0, 300.0, True, dpr=1.0, now=1.2, complete_on_release=True)
        assert st_down["completed"] is None
        st_drag_out = ov.update_cursor_interaction(900.0, 600.0, False, dpr=1.0, now=1.3, complete_on_release=True)
        assert st_drag_out["completed"] is None
        assert ov._annotations[1]["completed"] is False

        # Press + release inside step 2 -> completes cleanly
        st_down2 = ov.update_cursor_interaction(400.0, 300.0, True, dpr=1.0, now=1.4, complete_on_release=True)
        assert st_down2["completed"] is None
        st_rel2 = ov.update_cursor_interaction(400.0, 300.0, False, dpr=1.0, now=1.5, complete_on_release=True)
        assert st_rel2["completed"] == 2
        assert ov._annotations[1]["completed"] is True

        # Fast <60ms tap (left_down=False, was_pressed=True) inside step 1 completes immediately
        st_fast = ov.update_cursor_interaction(
            8.0, 8.0, False, dpr=1.0, now=1.6, was_pressed=True, complete_on_release=True
        )
        assert st_fast["completed"] == 1
        assert ov._annotations[0]["completed"] is True

        # Browser tab title change clears stale page annotations when site changes, keeps same site & NOVA
        ov.show_annotations(
            [{"kind": "box", "x": 400, "y": 300, "width": 120, "height": 40, "label": "DNS", "step_number": 1}],
            source_window_title="Dominios - Caffeine - Google Chrome",
            now=2.0,
        )
        assert ov.check_active_window_changed("Ajustes - Caffeine - Google Chrome") is False
        assert ov.check_active_window_changed("NOVA — Skydive Bar") is False
        assert len(ov._annotations) == 1
        assert ov.check_active_window_changed("YouTube - Google Chrome") is True
        assert len(ov._annotations) == 0

        # Left-handed SM_SWAPBUTTON (23) selects VK_RBUTTON (0x02) and detects 0x0001 fast press
        seen_vks: list[int] = []
        fake_user32 = SimpleNamespace(
            GetSystemMetrics=lambda metric: 1 if metric == 23 else 0,
            GetAsyncKeyState=lambda vk: (seen_vks.append(int(vk)) or 0x0001),
        )
        with monkeypatch.context() as mp:
            mp.delenv("QT_QPA_PLATFORM", raising=False)
            mp.setattr("jarvis.ui.guidance_overlay.ctypes.windll", SimpleNamespace(user32=fake_user32))
            assert ov._primary_mouse_vk() == 0x02
            assert ov._poll_primary_button_state() == (False, True)
            assert ov._poll_left_button_down() is True
            assert 0x02 in seen_vks
    finally:
        ov.close()
        rt.shutdown()


def test_skydive_bar_four_states_redirecting_paused_and_unified_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v98_states"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)
        assert bar.is_collapsed is True

        # 1. agent.redirecting -> acting + "Redirigiendo…" (NEVER red "Detenido"), even when collapsed!
        rt.event_bus.publish("agent.redirecting", {"status": "Redirigiendo…", "redirect_text": "pon Coldplay"})
        bar.process_pending_events(now=1.2)
        assert bar._state == "acting"
        assert bar.status_text == "Redirigiendo…"
        assert bar._collapsed_status_label() == "Redirigiendo…"

        # 2. agent.paused -> paused + "Pausado", resume -> listening + "Escuchando"
        rt.event_bus.publish("agent.paused", {"paused": True})
        bar.process_pending_events(now=1.5)
        assert bar._state == "paused"
        assert bar.is_paused is True
        assert bar.status_text == "Pausado"
        assert bar._collapsed_status_label() == "Pausado"

        menu_paused = bar.build_context_menu()
        items_paused = _menu_action_map(menu_paused)
        assert "Reanudar tarea" in items_paused

        rt.event_bus.publish("agent.paused", {"paused": False})
        bar.process_pending_events(now=1.8)
        assert bar._state == "listening"
        assert bar.is_paused is False
        assert bar.status_text == "Escuchando"

        menu_ready = bar.build_context_menu()
        items_ready = _menu_action_map(menu_ready)
        assert "Pausar tarea" in items_ready
        items_ready["Pausar tarea"].trigger()
        assert bar.is_paused is True
        assert bar.status_text == "Pausado"

        # 3. Unified Stop in BOTH skydive_bar AND desktop invokes visual stop + orchestrator + audio + held inputs
        calls: list[str] = []
        rt.live_voice = SimpleNamespace(interrupt_audio=lambda: calls.append("interrupt_audio"))
        orig_stop_all = rt.orchestrator.stop_all

        def _wrapped_stop_all(reason: str = "") -> dict[str, Any]:
            calls.append("orchestrator_stop_all")
            return orig_stop_all(reason)

        monkeypatch.setattr(rt.orchestrator, "stop_all", _wrapped_stop_all)
        monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: calls.append("visual_stop"))
        monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: calls.append("release_inputs") or {"ok": True}, raising=False)

        bar._trigger_stop_action()
        assert bar._state == "stopped"
        assert bar.status_text == "Detenido"
        assert {"visual_stop", "orchestrator_stop_all", "interrupt_audio", "release_inputs"}.issubset(set(calls))

        # Now verify JarvisMainWindow._trigger_stop calls all 4 as well
        calls.clear()
        win = JarvisMainWindow(rt)
        try:
            assert win.tabs.count() == 8
            win._trigger_stop()
            assert {"visual_stop", "orchestrator_stop_all", "interrupt_audio", "release_inputs"}.issubset(set(calls))
        finally:
            win.close()
    finally:
        bar.close()
        rt.shutdown()


def test_skydive_bar_clickable_sources_card_preserves_gap_and_luminance(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v98_sources"), offline=True)
    opened_urls: list[str] = []
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=False, on_open_url=opened_urls.append)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        rt.event_bus.publish(
            "agent.skydive_bar",
            {
                "action": "sources",
                "summary": "Encontré documentación oficial verificada para configurar DNS.",
                "sources": [
                    {"title": "Cloudflare Docs", "url": "https://developers.cloudflare.com/dns/"},
                    {"title": "Python Docs", "url": "https://docs.python.org/3/"},
                    {"title": "Malicioso", "url": "javascript:alert(1)"},
                ],
            },
        )
        bar.process_pending_events(now=5.0)
        assert len(bar.sources) == 2
        assert all(s["url"].startswith("https://") for s in bar.sources)
        assert bar.height() <= bar.MAX_EXPANDED_HEIGHT

        pm = QPixmap(bar.width(), bar.height())
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.5)
        p.end()
        img = pm.toImage()

        # Exact 8px transparent gap between capsule and white response card preserved
        assert bar._card_rect.top() - bar._pill_rect.bottom() == pytest.approx(8.0)
        gap_y = int(bar._pill_rect.bottom() + 4.0)
        for sample_x in (110, 190, 260, 330):
            if sample_x < img.width():
                assert img.pixelColor(sample_x, gap_y).alpha() == 0

        # White response card surface stays bright frosted white
        card_lum = _median_surface_luminance(
            img,
            int(bar._card_rect.left() + 14),
            int(bar._card_rect.top() + 8),
            int(bar._card_rect.right() - 24),
            int(bar._card_rect.bottom() - 32),
        )
        assert card_lum > 215.0

        # Source pills have clickable hitboxes and clicking triggers verified URL open callback
        assert len(bar.source_hit_rects) == 2
        first_rect, first_url = bar.source_hit_rects[0]
        assert first_url == "https://developers.cloudflare.com/dns/"
        assert bar._hit_test_button(first_rect.center()) == "source:0"

        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, first_rect.center()))
        assert opened_urls == ["https://developers.cloudflare.com/dns/"]
    finally:
        bar.close()
        rt.shutdown()


def test_skydive_custom_hotkey_and_custom_instructions_settings(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v98_settings"), offline=True)

    # 1. GlobalSkydiveHotkeyListener preset switching & matcher logic
    hk = GlobalSkydiveHotkeyListener()
    assert hk.summon_hotkey == "ctrl+space"
    assert hk._matches_summon_hotkey("ctrl+space", ctrl_down=True, shift_down=False, alt_down=False, space_down=True) is True
    assert hk._matches_summon_hotkey("ctrl+space", ctrl_down=False, shift_down=False, alt_down=True, space_down=True) is False

    assert hk.set_summon_hotkey("alt+space") == "alt+space"
    assert hk.summon_hotkey == "alt+space"
    assert hk._matches_summon_hotkey("alt+space", ctrl_down=False, shift_down=False, alt_down=True, space_down=True) is True
    assert hk._matches_summon_hotkey("alt+space", ctrl_down=True, shift_down=False, alt_down=False, space_down=True) is False

    assert hk.set_summon_hotkey("ctrl+shift+space") == "ctrl+shift+space"
    assert hk._matches_summon_hotkey("ctrl+shift+space", ctrl_down=True, shift_down=True, alt_down=False, space_down=True) is True
    assert hk.set_summon_hotkey("invalid+key") == "ctrl+space"

    # 2. Context menu "Atajo Skydive" + "Instrucciones personalizadas…" wired to desktop window
    win = JarvisMainWindow(rt)
    try:
        assert win.tabs.count() == 8
        menu = win.skydive_bar.build_context_menu()
        items = _menu_action_map(menu)
        assert "Atajo Skydive/Ctrl+Space" in items
        assert "Atajo Skydive/Alt+Space" in items
        assert "Atajo Skydive/Ctrl+Shift+Space" in items
        assert "Instrucciones personalizadas…" in items
        assert "Pausar tarea" in items

        items["Atajo Skydive/Alt+Space"].trigger()
        assert win._skydive_hotkey.summon_hotkey == "alt+space"
        assert getattr(rt.voice, "skydive_hotkey", "") == "alt+space"
        assert "Alt+Space" in win._tray_sky_bar_act.text()

        # Non-blocking custom instructions helper works cleanly in offscreen mode
        saved = win._show_skydive_instructions_dialog(text_override="Responde siempre en máximo 2 frases.")
        assert saved == "Responde siempre en máximo 2 frases."
        assert getattr(rt.voice, "skydive_custom_instructions", "") == saved
        assert win.skydive_instructions_input.text() == saved
    finally:
        win.close()
        rt.shutdown()
