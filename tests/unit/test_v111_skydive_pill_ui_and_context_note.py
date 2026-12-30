from __future__ import annotations

import shutil
import statistics
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


def _mouse_event(
    ev_type: QEvent.Type,
    pos: QPointF,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    return QMouseEvent(ev_type, pos, pos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _luminance(color: QColor) -> float:
    return 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()


def _median_surface_luminance(img: QImage, x0: int, y0: int, x1: int, y1: int) -> float:
    vals: list[float] = []
    for y in range(max(0, y0), min(img.height(), y1), 2):
        for x in range(max(0, x0), min(img.width(), x1), 2):
            c = img.pixelColor(x, y)
            if c.alpha() >= 200:
                vals.append(_luminance(c))
    assert vals, "Expected opaque painted surface pixels in sampled region"
    vals.sort()
    return vals[len(vals) // 2]


def _count_diff_pixels(img_a: QImage, img_b: QImage, rect: QRectF) -> int:
    assert img_a.size() == img_b.size()
    diff = 0
    x0 = max(0, int(rect.left()))
    y0 = max(0, int(rect.top()))
    x1 = min(img_a.width(), int(rect.right()) + 1)
    y1 = min(img_a.height(), int(rect.bottom()) + 1)
    for y in range(y0, y1):
        for x in range(x0, x1):
            if img_a.pixelColor(x, y) != img_b.pixelColor(x, y):
                diff += 1
    return diff


def _render_bar(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.5)
    p.end()
    return pm


def _render_task_pill(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pill = bar.task_pill
    pm = QPixmap(max(40, pill.width()), max(20, pill.height()))
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    pill.render_pill(p, float(pill.width()), float(pill.height()), phase=0.6)
    p.end()
    return pm


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int = 1280,
    height: int = 720,
    *,
    dpr: float | None = 1.0,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(p, float(width), float(height), dpr=dpr, phase=0.4, draw_progress=1.0)
    p.end()
    return pm


class _FakeLiveVoice:
    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.voice_control_state = "listening"
        self._visual_paused = False
        self.stop_calls: list[dict[str, Any]] = []

    def stop_session(self, reason: str = "", source: str = "ui") -> dict[str, Any]:
        self.voice_control_state = "stopped"
        self._visual_paused = False
        self.stop_calls.append({"reason": reason, "source": source})
        if self.runtime.screen_consent is not None:
            self.runtime.screen_consent.revoke()
        if self.runtime.capture is not None:
            self.runtime.capture.screen_enabled = False
        return {"ok": True, "state": "stopped"}


def test_v111_clean_skydive_streaming_pill_contrast_cursor_dot_and_hover_dismiss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live Skydive streaming pill renders borderless/soft-shadow near-black (#0A0A0C) on bright screens
    and pure white (#FFFFFF) on dark screens, omits eyebrow clutter, shows solid inline ● dot during
    streaming=True that vanishes cleanly on streaming=False, and keeps discreet hover/clickable ×."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_stream_pill"), offline=True)
    lum_state = {"value": 238.0}
    bar = SkydiveFloatingBarWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)

        msg = "Más cercano: Cattle Ranch. Cerrado; Starbucks está abierto."
        # 1) Bright backdrop -> solid near-black (#0A0A0C) pill, no eyebrow clutter, solid ● cursor dot visible
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": msg, "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=1.1)
        assert bar.reply_card_visible is True
        assert bar.streaming_reply_active is True
        assert bar.streaming_cursor_dot_visible is True
        assert bar.response_card_eyebrow_visible is False
        assert bar.adaptive_card_theme == "dark"
        assert bar.live_stream_pill_text_with_cursor() == f"{msg} ●"

        pm_stream_dark = _render_bar(bar)
        img_stream_dark = pm_stream_dark.toImage()
        card = bar._card_rect
        assert not card.isEmpty()
        assert card.top() - bar._pill_rect.bottom() == pytest.approx(8.0)

        # Transparent 8px gap above card strictly preserved
        gap_y = int(bar._pill_rect.bottom() + 4.0)
        for sx in (int(card.left() + 40), int(card.center().x()), int(card.right() - 40)):
            assert img_stream_dark.pixelColor(sx, gap_y).alpha() == 0

        # Solid near-black (#0A0A0C) surface luminance < 25
        dark_lum = _median_surface_luminance(
            img_stream_dark,
            int(card.left() + 12),
            int(card.top() + 8),
            int(card.right() - 32),
            int(card.bottom() - 8),
        )
        assert dark_lum < 25.0, f"Expected #0A0A0C near-black pill on bright screen, got lum={dark_lum:.1f}"

        # 2) streaming=False -> ● cursor dot vanishes cleanly (both helper and rendered pixels)
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": msg, "streaming": False, "live_stream": True},
        )
        bar.process_pending_events(now=1.2)
        assert bar.reply_card_visible is True
        assert bar.streaming_cursor_dot_visible is False
        assert bar.response_card_eyebrow_visible is False
        assert bar.live_stream_pill_text_with_cursor() == msg
        assert "●" not in bar.live_stream_pill_text_with_cursor()

        # Render with identical widget dimensions so pixel diff isolates the ● cursor dot cleanly
        pm_final_dark = QPixmap(pm_stream_dark.size())
        pm_final_dark.fill(QColor(0, 0, 0, 0))
        p_f = QPainter(pm_final_dark)
        bar.render_bar(p_f, float(pm_stream_dark.width()), float(pm_stream_dark.height()), phase=0.5)
        p_f.end()
        assert _count_diff_pixels(img_stream_dark, pm_final_dark.toImage(), card) > 8

        # 3) Dark backdrop -> solid pure white (#FFFFFF) pill with dark slate text & dark ● cursor dot
        lum_state["value"] = 18.0
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": msg, "streaming": True, "live_stream": True},
        )
        bar.process_pending_events(now=1.4)
        assert bar._resolve_adaptive_card_theme(refresh=True) == "light"
        assert bar.adaptive_card_theme == "light"
        assert bar.streaming_cursor_dot_visible is True

        pm_stream_light = _render_bar(bar)
        img_stream_light = pm_stream_light.toImage()
        light_lum = _median_surface_luminance(
            img_stream_light,
            int(bar._card_rect.left() + 12),
            int(bar._card_rect.top() + 8),
            int(bar._card_rect.right() - 32),
            int(bar._card_rect.bottom() - 8),
        )
        assert light_lum > 240.0, f"Expected #FFFFFF pure white pill on dark screen, got lum={light_lum:.1f}"

        # 4) Discreet dismiss × appears on hover and clicking _card_dismiss_rect closes pill cleanly
        assert not bar._card_dismiss_rect.isEmpty()
        assert bar._hit_test_button(bar._card_dismiss_rect.center()) == "card_dismiss"
        dismiss_rect = bar._card_dismiss_rect
        pm_no_hover = _render_bar(bar)
        bar.mouseMoveEvent(
            _mouse_event(
                QEvent.Type.MouseMove,
                bar._card_rect.center(),
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar._hovering_card is True
        pm_hover = _render_bar(bar)
        assert _count_diff_pixels(pm_no_hover.toImage(), pm_hover.toImage(), dismiss_rect) > 4

        bar.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, dismiss_rect.center()))
        assert bar.reply_card_visible is False
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.last_reply_text == msg
    finally:
        bar.close()
        rt.shutdown()


def test_v111_task_status_pill_inline_stop_button_triggers_bar_stop_and_safety_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SkydiveTaskStatusPillWidget renders an inline circular STOP button (●■) on the right edge during
    running/paused tasks; clicking it triggers SkydiveFloatingBarWidget STOP, updates voice_control_state
    to 'stopped', revokes Screen AI, and emits agent.safety_stop while never stealing focus."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_task_pill_stop"), offline=True)
    rt.router.offline_only = False
    rt.persistent_permissions.set_resource_permission("screen", True)
    rt.capture.screen_enabled = True
    rt.screen_consent.grant()
    fake_live = _FakeLiveVoice(rt)
    rt.live_voice = fake_live
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    safety_events: list[dict[str, Any]] = []
    sub_id = rt.event_bus.subscribe("agent.safety_stop", lambda _t, p: safety_events.append(dict(p)))
    bar = SkydiveFloatingBarWidget(rt)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "user_initiated": True})
        bar.process_pending_events(now=1.0)
        assert bar.task_pill.stop_button_visible is False
        assert bar.task_pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        # Active running task pill -> inline circular STOP button rect present & clickable
        rt.event_bus.publish(
            "agent.task_pill",
            {
                "phase": "running",
                "task_id": "t-cafe-1",
                "kind": "task",
                "label": "Café cercano",
                "status": "running",
            },
        )
        bar.process_pending_events(now=1.2)
        pill = bar.task_pill
        assert pill.isVisible() is True
        assert pill.stop_button_visible is True
        stop_r = pill.stop_btn_rect
        assert not stop_r.isEmpty()
        assert stop_r.right() <= float(pill.width()) - 2.0
        assert stop_r.left() > float(pill.width()) * 0.5
        assert bool(pill.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert pill.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is False

        # Verify inline circular STOP icon (dark circle + crisp white square ■ center) renders cleanly
        pm_light = _render_task_pill(bar)
        img_light = pm_light.toImage()
        center_px = img_light.pixelColor(int(stop_r.center().x()), int(stop_r.center().y()))
        assert center_px.alpha() >= 220 and _luminance(center_px) > 220.0
        rim_px = img_light.pixelColor(int(stop_r.left() + 2.5), int(stop_r.center().y()))
        assert rim_px.alpha() >= 220 and _luminance(rim_px) < 60.0

        # Dark theme pill also renders cleanly
        bar._set_bar_theme("dark")
        _render_task_pill(bar)
        bar._set_bar_theme("light")

        # Click inline STOP button inside task_pill -> triggers bar STOP + agent.safety_stop!
        pill.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, stop_r.center()))
        assert fake_live.voice_control_state == "stopped"
        assert len(fake_live.stop_calls) == 1
        assert bar.live_state == "stopped"
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert len(safety_events) == 1
        assert safety_events[0]["state"] == "stopped"
        assert safety_events[0]["screen_revoked"] is True

        # Terminal cancelled pill hides STOP button and restores click-through transparency
        assert pill.pill_state == "cancelled"
        assert pill.stop_button_visible is False
        assert pill.stop_btn_rect.isEmpty() is True
        assert pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        # Paused task pill also exposes clickable inline STOP button; terminal succeeded hides it
        pill.set_status(text="Vaciar el basurero", state="paused", kind="task", verified=False)
        assert pill.stop_button_visible is True
        assert not pill.stop_btn_rect.isEmpty()
        pill.set_status(text="Completado", state="succeeded", kind="task", verified=True)
        assert pill.stop_button_visible is False
        assert pill.stop_btn_rect.isEmpty() is True
        assert pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
    finally:
        rt.event_bus.unsubscribe(sub_id)
        bar.close()
        rt.shutdown()


def test_v111_contextual_note_placement_captcha_bottom_flip_multimonitor_dpi_dot_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contextual shape='note' places cleanly 14px below avoid_rect (Amazon CAPTCHA), flips cleanly
    above near bottom edge (Trash confirm dialog) with zero overlap, maps across negative-origin
    150% DPI multi-monitor bounds, renders inline ● cursor dot when streaming=True, and auto-clears
    on window switch / Pause / STOP."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_context_note"), offline=True)

    lum_state = {"value": 240.0}
    probe_state: dict[str, Any] = {
        "foreground_hwnd": 7001,
        "foreground_title": "Amazon — Verificación",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 80, "y": 40, "w": 1120, "h": 640},
    }
    overlay = ScreenGuidanceOverlayWidget(
        rt,
        window_probe=lambda _hwnd: dict(probe_state),
        backdrop_luminance_probe=lambda: lum_state["value"],
    )
    try:
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        # 1) Amazon CAPTCHA handoff: bright backdrop -> #0A0A0C pill placed 14px BELOW avoid_rect + inline ● dot
        captcha_box = {"x": 440, "y": 220, "w": 400, "h": 180}
        captcha_qrect = QRectF(440.0, 220.0, 400.0, 180.0)
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "handoff",
                    "placement": "below_anchor",
                    "avoid_rect": captcha_box,
                    "text": "Amazon pide verificar que eres humano\nMarca la casilla para continuar",
                    "streaming": True,
                }
            ],
            anchor_hwnd=7001,
            anchor_title="Amazon — Verificación",
            anchor_rect={"x": 80, "y": 40, "w": 1120, "h": 640},
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=1.0,
        )
        pm_stream = _render_overlay(overlay, 1280, 720, dpr=1.0)
        nr_captcha = overlay.last_note_rect
        assert not nr_captcha.isEmpty()
        assert nr_captcha.top() == pytest.approx(captcha_qrect.bottom() + 14.0, abs=0.5)
        assert not nr_captcha.intersects(captcha_qrect)
        assert nr_captcha.left() >= 14.0 and nr_captcha.right() <= 1280.0 - 14.0
        assert nr_captcha.bottom() <= 720.0 - 14.0
        assert overlay.last_note_kind == "handoff"
        assert overlay.last_note_streaming is True
        assert overlay.last_note_display_text.endswith("●")
        assert overlay.note_adaptive_theme == "dark"
        dark_lum = _median_surface_luminance(
            pm_stream.toImage(),
            int(nr_captcha.left() + 10),
            int(nr_captcha.top() + 8),
            int(nr_captcha.right() - 10),
            int(nr_captcha.bottom() - 8),
        )
        assert dark_lum < 25.0

        # Finalized note (streaming=False) omits inline ● dot cleanly
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "handoff",
                    "placement": "below_anchor",
                    "avoid_rect": captcha_box,
                    "text": "Amazon pide verificar que eres humano\nMarca la casilla para continuar",
                    "streaming": False,
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=1.2,
        )
        pm_done = _render_overlay(overlay, 1280, 720, dpr=1.0)
        assert overlay.last_note_streaming is False
        assert "●" not in overlay.last_note_display_text
        assert _count_diff_pixels(pm_stream.toImage(), pm_done.toImage(), nr_captcha) > 6

        # 2) Trash confirmation dialog near bottom edge on dark screen -> flips cleanly ABOVE dialog, #FFFFFF pill!
        lum_state["value"] = 14.0
        bottom_dialog = {"x": 420, "y": 585, "w": 440, "h": 115}
        bottom_qrect = QRectF(420.0, 585.0, 440.0, 115.0)
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "confirm",
                    "placement": "below_anchor",
                    "avoid_rect": bottom_dialog,
                    "text": "Se eliminarán permanentemente los 8 elementos.\n¿Confirmas vaciar el basurero?",
                    "streaming": True,
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=2.0,
        )
        pm_confirm = _render_overlay(overlay, 1280, 720, dpr=1.0)
        nr_confirm = overlay.last_note_rect
        assert not nr_confirm.isEmpty()
        assert nr_confirm.bottom() == pytest.approx(bottom_qrect.top() - 14.0, abs=0.5)
        assert not nr_confirm.intersects(bottom_qrect)
        assert nr_confirm.top() >= 14.0 and nr_confirm.left() >= 14.0 and nr_confirm.right() <= 1280.0 - 14.0
        assert overlay.last_note_kind == "confirm"
        assert overlay.last_note_streaming is True
        assert overlay.note_adaptive_theme == "light"
        light_lum = _median_surface_luminance(
            pm_confirm.toImage(),
            int(nr_confirm.left() + 10),
            int(nr_confirm.top() + 8),
            int(nr_confirm.right() - 10),
            int(nr_confirm.bottom() - 8),
        )
        assert light_lum > 240.0

        # 3) Multi-monitor negative left origin (-1920..0) at 150% DPI -> logical 1280x720, zero overlap
        left_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        # Physical avoid_rect (-1200, 300, 450, 180) -> logical (480, 200, 300, 120)
        phys_avoid = {"x": -1200, "y": 300, "w": 450, "h": 180}
        log_avoid = QRectF(480.0, 200.0, 300.0, 120.0)
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "handoff",
                    "placement": "below_anchor",
                    "avoid_rect": phys_avoid,
                    "text": "Verifica el CAPTCHA en el monitor izquierdo",
                    "streaming": False,
                }
            ],
            monitor_index=1,
            monitor_bounds=left_mb,
            dpi_scale=1.5,
            now=3.0,
        )
        assert overlay.geometry() == QRect(-1280, 0, 1280, 720)
        _render_overlay(overlay, 1280, 720, dpr=1.5)
        nr_mm = overlay.last_note_rect
        assert nr_mm.top() == pytest.approx(log_avoid.bottom() + 14.0, abs=0.8)
        assert not nr_mm.intersects(log_avoid)
        assert nr_mm.left() >= 14.0 and nr_mm.right() <= 1280.0 - 14.0
        assert nr_mm.top() >= 14.0 and nr_mm.bottom() <= 720.0 - 14.0

        # 4) Clear space placement around tall left sidebar
        sidebar = {"x": 20, "y": 30, "w": 420, "h": 660}
        sidebar_qrect = QRectF(20.0, 30.0, 420.0, 660.0)
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "note",
                    "placement": "clear_space",
                    "avoid_rect": sidebar,
                    "text": "Más cercano: Cattle Ranch\nCerrado; Starbucks está abierto",
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=3.5,
        )
        _render_overlay(overlay, 1280, 720, dpr=1.0)
        nr_cs = overlay.last_note_rect
        assert not nr_cs.intersects(sidebar_qrect)
        assert nr_cs.left() >= sidebar_qrect.right() + 14.0 - 0.5

        # 5) Auto-clears on window switch, Pause, and STOP
        def _arm_contextual() -> None:
            probe_state["foreground_hwnd"] = 7001
            probe_state["foreground_title"] = "Amazon — Verificación"
            overlay.show_guidance(
                [
                    {
                        "shape": "note",
                        "kind": "handoff",
                        "placement": "below_anchor",
                        "avoid_rect": captcha_box,
                        "text": "Marca la casilla para continuar",
                    }
                ],
                anchor_hwnd=7001,
                anchor_title="Amazon — Verificación",
                anchor_rect={"x": 80, "y": 40, "w": 1120, "h": 640},
                monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
                dpi_scale=1.0,
                now=4.0,
            )
            assert overlay.has_active_annotations is True

        _arm_contextual()
        probe_state["foreground_hwnd"] = 8888
        probe_state["foreground_title"] = "Otra Ventana"
        assert overlay.check_anchor_validity() == "window_changed"
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False

        _arm_contextual()
        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        overlay.process_pending_events(now=4.2)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "paused"

        _arm_contextual()
        rt.event_bus.publish("agent.safety_stop", {"source": "test"})
        overlay.process_pending_events(now=4.4)
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "safety_stop"
    finally:
        overlay.close()
        rt.shutdown()


def test_v111_contextual_note_paint_latency_under_1_5_ms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contextual shape='note' paint latency stays strictly < 1.5 ms median."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v111_latency"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        overlay.show_guidance(
            [
                {
                    "shape": "note",
                    "kind": "handoff",
                    "placement": "below_anchor",
                    "avoid_rect": {"x": 440, "y": 220, "w": 400, "h": 180},
                    "text": "Amazon pide verificar que eres humano\nMarca la casilla para continuar",
                    "streaming": True,
                }
            ],
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=1.0,
        )
        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        # Warmup font/metrics cache
        for _ in range(3):
            p_w = QPainter(pm)
            overlay.render_annotations(p_w, 1280.0, 720.0, dpr=1.0, phase=0.2, draw_progress=1.0)
            p_w.end()

        samples_ms: list[float] = []
        for i in range(30):
            p = QPainter(pm)
            t0 = time.perf_counter()
            overlay.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.1 * i, draw_progress=1.0)
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
            p.end()

        med_ms = statistics.median(samples_ms)
        assert med_ms < 1.5, f"Contextual note paint median too slow: {med_ms:.3f} ms"
        assert overlay.last_render_ms < 2.5
    finally:
        overlay.close()
        rt.shutdown()
