from __future__ import annotations

import shutil
import statistics
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.ui.guidance_overlay as overlay_mod
from jarvis.app import build_runtime
from jarvis.ui.guidance_overlay import (
    DoubleEscapeStopDetector,
    ScreenGuidanceOverlayWidget,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _isolated_repo(tmp_path: Path, name: str) -> Path:
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_ROOT / "configs", tmp_repo / "configs")
    return tmp_repo


def _luminance(color: QColor) -> float:
    return 0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()


def _median_rgb(img: QImage, rect: QRectF) -> tuple[float, float, float, float]:
    rs: list[float] = []
    gs: list[float] = []
    bs: list[float] = []
    lums: list[float] = []
    x0 = max(0, int(rect.left() + 6))
    y0 = max(0, int(rect.top() + 5))
    x1 = min(img.width(), int(rect.right() - 6))
    y1 = min(img.height(), int(rect.bottom() - 5))
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            c = img.pixelColor(x, y)
            if c.alpha() >= 200:
                rs.append(float(c.red()))
                gs.append(float(c.green()))
                bs.append(float(c.blue()))
                lums.append(_luminance(c))
    assert lums, "Expected opaque painted surface pixels in sampled region"
    return (
        statistics.median(rs),
        statistics.median(gs),
        statistics.median(bs),
        statistics.median(lums),
    )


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


def _render_overlay(
    overlay: ScreenGuidanceOverlayWidget,
    width: int = 1280,
    height: int = 720,
    *,
    dpr: float | None = 1.0,
    now: float | None = None,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    overlay.render_annotations(
        p,
        float(width),
        float(height),
        dpr=dpr,
        phase=0.4,
        draw_progress=1.0,
        now=now,
    )
    p.end()
    return pm


def test_v113_cursor_timer_deterministic_ticks_pause_resume_reset_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor timer spawns at (x, y) or patched _get_cursor_pos(), ticks deterministically
    00:00 -> 00:01 -> 00:02 -> 01:00:00 without real sleeps, supports pause/resume/reset/close
    via direct methods and EventBus, preserves click-through/no-focus, and clears on STOP."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(overlay_mod, "_get_cursor_pos", lambda: (320, 180))

    rt = build_runtime(_isolated_repo(tmp_path, "v113_cursor_timer"), offline=True)
    lum_state = {"value": 236.0}
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: lum_state["value"])
    try:
        assert overlay.is_click_through is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert overlay.timer_state()["active"] is False

        # 1) Start via EventBus defaulting to patched cursor (320, 180)
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "timer_start",
                "monitor_bounds": {"left": 0, "top": 0, "width": 1280, "height": 720},
                "dpi_scale": 1.0,
            },
        )
        overlay.process_pending_events(now=100.0)

        st0 = overlay.timer_state(now=100.0)
        assert st0["active"] is True
        assert st0["running"] is True
        assert st0["paused"] is False
        assert st0["x"] == pytest.approx(320.0)
        assert st0["y"] == pytest.approx(180.0)
        assert st0["formatted"] == "00:00"
        assert overlay.isVisible() is True
        assert overlay.is_click_through is True

        # Deterministic monotonic progression without any real sleep
        assert overlay.timer_state(now=101.0)["formatted"] == "00:01"
        assert overlay.timer_state(now=102.4)["formatted"] == "00:02"
        assert overlay.timer_state(now=3700.0)["formatted"] == "01:00:00"

        # Minimalist Skydive typography: NO visible × close button and NO heavy opaque box!
        pm_dark = _render_overlay(overlay, 1280, 720, dpr=1.0, now=102.0)
        tr = overlay.last_timer_rect
        assert not tr.isEmpty()
        assert tr.contains(QPointF(320.0, 180.0))
        assert overlay.last_timer_close_rect.isEmpty() is True
        img_dark = pm_dark.toImage()
        # Corners inside timer bounds stay fully transparent (no heavy pill/card backdrop)
        for cx_p, cy_p in (
            (int(tr.left() + 1), int(tr.top() + 1)),
            (int(tr.right() - 1), int(tr.top() + 1)),
            (int(tr.left() + 1), int(tr.bottom() - 1)),
            (int(tr.right() - 1), int(tr.bottom() - 1)),
        ):
            assert img_dark.pixelColor(cx_p, cy_p).alpha() == 0
        # Bright backdrop -> crisp near-black direct-on-screen ink digits
        bright_ink_lums = [
            _luminance(img_dark.pixelColor(x, y))
            for y in range(int(tr.top()), int(tr.bottom()) + 1)
            for x in range(int(tr.left()), int(tr.right()) + 1)
            if img_dark.pixelColor(x, y).alpha() >= 200
        ]
        assert len(bright_ink_lums) > 20
        assert statistics.median(bright_ink_lums) < 80.0

        # Dark backdrop -> crisp pure-white direct-on-screen ink digits (still no close button or heavy box)
        lum_state["value"] = 18.0
        pm_light = _render_overlay(overlay, 1280, 720, dpr=1.0, now=102.0)
        assert overlay.last_timer_close_rect.isEmpty() is True
        img_light = pm_light.toImage()
        dark_ink_lums = [
            _luminance(img_light.pixelColor(x, y))
            for y in range(int(tr.top()), int(tr.bottom()) + 1)
            for x in range(int(tr.left()), int(tr.right()) + 1)
            if img_light.pixelColor(x, y).alpha() >= 200
        ]
        assert len(dark_ink_lums) > 20
        assert statistics.median(dark_ink_lums) > 190.0

        # 2) Pause at t=105.0 -> freezes at 00:05 even as monotonic clock advances
        rt.event_bus.publish("agent.floating_widget", {"action": "timer_pause"})
        overlay.process_pending_events(now=105.0)
        st_p = overlay.timer_state(now=130.0)
        assert st_p["active"] is True
        assert st_p["running"] is False
        assert st_p["paused"] is True
        assert st_p["formatted"] == "00:05"

        # 3) Resume at t=130.0 -> continues from 00:05 -> 00:08 at t=133.0
        rt.event_bus.publish("agent.floating_widget", {"action": "timer_resume"})
        overlay.process_pending_events(now=130.0)
        assert overlay.timer_state(now=133.0)["formatted"] == "00:08"

        # 4) Reset at t=135.0 -> back to 00:00 and still running
        rt.event_bus.publish("agent.floating_widget", {"action": "timer_reset"})
        overlay.process_pending_events(now=135.0)
        assert overlay.timer_state(now=135.0)["formatted"] == "00:00"
        assert overlay.timer_state(now=137.0)["formatted"] == "00:02"

        # 5) Explicit timer_close removes timer cleanly
        rt.event_bus.publish("agent.floating_widget", {"action": "timer_close"})
        overlay.process_pending_events(now=138.0)
        assert overlay.timer_state()["active"] is False
        assert overlay.isVisible() is False

        # 6) Multi-monitor negative coordinates at 150% DPI edge clamp + STOP clears immediately
        left_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        overlay.start_cursor_timer(
            x=-1916,
            y=1075,
            label="Cronómetro",
            monitor_bounds=left_mb,
            dpi_scale=1.5,
            now=200.0,
        )
        assert overlay.geometry() == QRect(-1280, 0, 1280, 720)
        _render_overlay(overlay, 1280, 720, dpr=1.5, now=202.0)
        tr_mm = overlay.last_timer_rect
        assert tr_mm.left() >= 14.0
        assert tr_mm.top() >= 14.0
        assert tr_mm.right() <= 1280.0 - 14.0
        assert tr_mm.bottom() <= 720.0 - 14.0

        rt.event_bus.publish("agent.safety_stop", {"source": "test"})
        overlay.process_pending_events(now=203.0)
        assert overlay.timer_state()["active"] is False
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "safety_stop"
    finally:
        overlay.close()
        rt.shutdown()


@pytest.mark.parametrize(
    ("dpi_scale", "monitor_bounds", "pin_xy", "expected_view"),
    [
        (1.25, {"left": -1920, "top": 0, "width": 1920, "height": 1080}, (-1890, 1050), (1536, 864)),
        (1.5, {"left": -1920, "top": -1080, "width": 1920, "height": 1080}, (-960, -540), (1280, 720)),
    ],
)
def test_v113_pin_zone_anchors_notes_and_panels_across_multimonitor_negative_dpi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dpi_scale: float,
    monitor_bounds: dict[str, int],
    pin_xy: tuple[int, int],
    expected_view: tuple[int, int],
) -> None:
    """pin_zone anchors subsequent contextual notes and floating panels at the user's chosen cursor
    coordinates across negative secondary monitor origins and 125%/150% DPI without clipping."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(overlay_mod, "_get_cursor_pos", lambda: pin_xy)

    rt = build_runtime(_isolated_repo(tmp_path, f"v113_pin_{int(dpi_scale * 100)}"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 230.0)
    try:
        # Pin via EventBus using patched cursor pos
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "pin_zone",
                "monitor_bounds": monitor_bounds,
                "dpi_scale": dpi_scale,
            },
        )
        overlay.process_pending_events(now=1.0)
        assert overlay.preferred_anchor_pos == pin_xy

        vw, vh = expected_view
        # 1) Contextual shape="note" without explicit x/y renders anchored at pinned zone & clamped inside view
        overlay.show_guidance(
            [{"shape": "note", "text": "Mensaje fijado en la zona del ratón", "use_preferred_zone": True}],
            now=1.5,
        )
        _render_overlay(overlay, vw, vh, dpr=dpi_scale)
        nr = overlay.last_note_rect
        assert not nr.isEmpty()
        assert nr.left() >= 14.0 and nr.top() >= 14.0
        assert nr.right() <= vw - 14.0 and nr.bottom() <= vh - 14.0

        exp_lx = (pin_xy[0] - monitor_bounds["left"]) / dpi_scale
        exp_ly = (pin_xy[1] - monitor_bounds["top"]) / dpi_scale
        if 180.0 < exp_lx < vw - 180.0 and 80.0 < exp_ly < vh - 80.0:
            assert abs(nr.center().x() - exp_lx) < 2.0
            assert abs(nr.center().y() - exp_ly) < 2.0

        # 2) Floating panel with no explicit x/y inherits pinned zone & clamps cleanly
        overlay.upsert_floating_panel("pinned_panel", "Panel fijado en monitor secundario", streaming=False)
        _render_overlay(overlay, vw, vh, dpr=dpi_scale)
        pr = overlay.last_panel_rects["pinned_panel"]
        assert pr.left() >= 14.0 and pr.top() >= 14.0
        assert pr.right() <= vw - 14.0 and pr.bottom() <= vh - 14.0

        # 3) unpin_zone clears preferred anchor cleanly
        rt.event_bus.publish("agent.floating_widget", {"action": "unpin_zone"})
        overlay.process_pending_events(now=2.0)
        assert overlay.preferred_anchor_pos is None
    finally:
        overlay.close()
        rt.shutdown()


def test_v113_dual_stacked_streaming_panels_dot_and_live_restyle_preserves_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simultaneous stacked panels ('en' above 'zh') render with zero vertical overlap (including near
    bottom edge), show solid ● streaming dot that vanishes on streaming=False, and restyle colors/font/pos
    via Spanish/English names without erasing panel text."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v113_multi_panel"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        # 1) Create dual stacked panels at (640, 320) via EventBus
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "panel_upsert",
                "panel_id": "en",
                "title": "EN",
                "text": "Hello, welcome to our live demo",
                "streaming": True,
                "x": 640,
                "y": 320,
                "stack_order": 0,
                "monitor_bounds": {"left": 0, "top": 0, "width": 1280, "height": 720},
                "dpi_scale": 1.0,
            },
        )
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "panel_upsert",
                "panel_id": "zh",
                "title": "ZH",
                "text": "你好，欢迎来到我们的实时演示",
                "streaming": True,
                "x": 640,
                "y": 320,
                "stack_order": 1,
            },
        )
        overlay.process_pending_events(now=1.0)
        snaps = overlay.floating_panels_snapshot()
        assert set(snaps.keys()) == {"en", "zh"}
        assert snaps["en"]["display_text"].endswith("●")
        assert snaps["zh"]["display_text"].endswith("●")

        pm_stream = _render_overlay(overlay, 1280, 720, dpr=1.0)
        rects = overlay.last_panel_rects
        r_en = rects["en"]
        r_zh = rects["zh"]
        assert not r_en.isEmpty() and not r_zh.isEmpty()
        assert r_en.bottom() + 7.5 <= r_zh.top()
        assert not r_en.intersects(r_zh)
        assert r_en.left() >= 14.0 and r_en.right() <= 1280.0 - 14.0
        assert r_zh.bottom() <= 720.0 - 14.0

        # 2) Finalize streaming=False -> ● dot disappears in text & rendered pixels
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "panel_upsert",
                "panel_id": "en",
                "text": "Hello, welcome to our live demo",
                "streaming": False,
            },
        )
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "panel_upsert",
                "panel_id": "zh",
                "text": "你好，欢迎来到我们的实时演示",
                "streaming": False,
            },
        )
        overlay.process_pending_events(now=1.5)
        snaps_done = overlay.floating_panels_snapshot()
        assert "●" not in snaps_done["en"]["display_text"]
        assert "●" not in snaps_done["zh"]["display_text"]
        pm_done = _render_overlay(overlay, 1280, 720, dpr=1.0)
        assert _count_diff_pixels(pm_stream.toImage(), pm_done.toImage(), r_en) > 4

        # 3) Live panel_style with Spanish colors + font_size=18 + move to bottom edge -> preserves text, no overlap!
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "panel_style",
                "panel_id": "en",
                "bg_color": "azul",
                "text_color": "amarillo",
                "font_size": 18,
                "x": 980,
                "y": 700,
            },
        )
        rt.event_bus.publish(
            "agent.floating_widget",
            {
                "action": "panel_style",
                "panel_id": "zh",
                "bg_color": "#1d4ed8",
                "text_color": "#fde047",
                "font_size": 99,  # clamped cleanly to 64 (v117 _PANEL_FONT_MAX)
                "x": 980,
                "y": 700,
            },
        )
        overlay.process_pending_events(now=2.0)
        styled = overlay.floating_panels_snapshot()
        assert styled["en"]["text"] == "Hello, welcome to our live demo"
        assert styled["zh"]["text"] == "你好，欢迎来到我们的实时演示"
        assert styled["en"]["bg_color"] == "#3b82f6"
        assert styled["en"]["text_color"] == "#facc15"
        assert styled["en"]["font_size"] == 18
        assert styled["zh"]["bg_color"] == "#1d4ed8"
        assert styled["zh"]["text_color"] == "#fde047"
        assert styled["zh"]["font_size"] == 64

        pm_styled = _render_overlay(overlay, 1280, 720, dpr=1.0)
        r_en2 = overlay.last_panel_rects["en"]
        r_zh2 = overlay.last_panel_rects["zh"]
        assert not r_en2.intersects(r_zh2)
        assert r_en2.bottom() <= r_zh2.top()
        assert r_en2.top() >= 14.0 and r_zh2.bottom() <= 720.0 - 14.0
        assert r_en2.right() <= 1280.0 - 14.0 and r_zh2.right() <= 1280.0 - 14.0

        # Rendered pixels of 'en' panel are visibly blue (B >> R)
        r_med, _g_med, b_med, _lum = _median_rgb(pm_styled.toImage(), r_en2)
        assert b_med > r_med + 90.0

        # 4) Remove single panel then all panels cleanly
        rt.event_bus.publish("agent.floating_widget", {"action": "panel_clear", "panel_id": "en"})
        overlay.process_pending_events(now=2.5)
        assert set(overlay.floating_panels_snapshot().keys()) == {"zh"}
        assert overlay.isVisible() is True

        rt.event_bus.publish("agent.floating_widget", {"action": "panel_clear"})
        overlay.process_pending_events(now=2.6)
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.isVisible() is False
    finally:
        overlay.close()
        rt.shutdown()


def test_v113_stop_double_escape_pause_suppression_and_paint_performance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STOP / Double-Escape clears all panels & timer; Pause suppresses late floating_widget events;
    simultaneous timer + dual streaming panels paint fast with cached fonts/metrics."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v113_safety_perf"), offline=True)
    overlay = ScreenGuidanceOverlayWidget(rt, backdrop_luminance_probe=lambda: 235.0)
    try:
        # 1) Arm timer + dual panels, then test Pause suppression
        overlay.start_cursor_timer(x=240, y=140, now=10.0)
        overlay.upsert_floating_panel("en", "Live English caption", streaming=True, x=640, y=300, stack_order=0)
        overlay.upsert_floating_panel("zh", "实时中文字幕", streaming=True, x=640, y=300, stack_order=1)
        assert overlay.isVisible() is True

        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        overlay.process_pending_events(now=12.0)
        assert overlay.isVisible() is False
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.timer_state(now=20.0)["running"] is False
        assert overlay.timer_state(now=20.0)["formatted"] == "00:02"

        # Late floating_widget events while paused are suppressed safely
        rt.event_bus.publish(
            "agent.floating_widget",
            {"action": "panel_upsert", "panel_id": "late", "text": "No debe aparecer en pausa"},
        )
        overlay.process_pending_events(now=21.0)
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.isVisible() is False

        # Unpause re-enables floating_widget events cleanly
        rt.event_bus.publish("agent.paused", {"paused": False, "source": "test"})
        rt.event_bus.publish(
            "agent.floating_widget",
            {"action": "panel_upsert", "panel_id": "en", "text": "Reanudado", "streaming": True, "x": 640, "y": 300},
        )
        overlay.process_pending_events(now=22.0)
        assert "en" in overlay.floating_panels_snapshot()
        assert overlay.isVisible() is True

        # 2) Double-Escape publishes agent.safety_stop -> clears BOTH timer & panels immediately
        esc = DoubleEscapeStopDetector(window_s=0.45)
        assert esc.handle_escape_key(rt.event_bus, now=23.0) is False
        assert esc.handle_escape_key(rt.event_bus, now=23.2) is True
        overlay.process_pending_events(now=23.3)
        assert overlay.timer_state()["active"] is False
        assert overlay.floating_panels_snapshot() == {}
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "safety_stop"

        # 3) Paint performance check (timer + 2 stacked streaming panels simultaneously)
        overlay.start_cursor_timer(
            x=240,
            y=140,
            monitor_bounds={"left": 0, "top": 0, "width": 1280, "height": 720},
            dpi_scale=1.0,
            now=30.0,
        )
        overlay.upsert_floating_panel("en", "Live English translation streaming", streaming=True, x=640, y=300, stack_order=0, title="EN")
        overlay.upsert_floating_panel("zh", "实时中文同声传译字幕", streaming=True, x=640, y=300, stack_order=1, title="ZH")

        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        # Warmup font/metrics caches
        for _ in range(3):
            p_w = QPainter(pm)
            overlay.render_annotations(p_w, 1280.0, 720.0, dpr=1.0, phase=0.2, draw_progress=1.0, now=35.0)
            p_w.end()

        samples_ms: list[float] = []
        for i in range(25):
            p = QPainter(pm)
            t0 = time.perf_counter()
            overlay.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.1 * i, draw_progress=1.0, now=35.0 + i * 0.05)
            samples_ms.append((time.perf_counter() - t0) * 1000.0)
            p.end()

        med_ms = statistics.median(samples_ms)
        assert med_ms < 2.5, f"Timer + dual panel paint median too slow: {med_ms:.3f} ms"
        assert overlay.last_render_ms < 4.0
    finally:
        overlay.close()
        rt.shutdown()
