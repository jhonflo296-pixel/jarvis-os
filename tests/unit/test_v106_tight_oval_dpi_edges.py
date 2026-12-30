from __future__ import annotations

import statistics
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.core.state import BoundedEventBus
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    GWL_EXSTYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TRANSPARENT,
    ScreenGuidanceOverlayWidget,
)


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


def _render_pixmap(
    overlay: ScreenGuidanceOverlayWidget,
    width: int,
    height: int,
    *,
    dpr: float | None = None,
    phase: float = 0.0,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    overlay.render_annotations(painter, float(width), float(height), dpr=dpr, phase=phase, draw_progress=1.0)
    painter.end()
    return pm


def _ink_bounding_box_in_region(pm: QPixmap, x0: int, y0: int, x1: int, y1: int) -> tuple[int, int, int, int] | None:
    img = pm.toImage()
    min_x, min_y = img.width(), img.height()
    max_x, max_y = -1, -1
    for y in range(max(0, y0), min(img.height(), y1)):
        for x in range(max(0, x0), min(img.width(), x1)):
            if img.pixelColor(x, y).alpha() >= 120:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
    if max_x < min_x or max_y < min_y:
        return None
    return (min_x, min_y, max_x, max_y)


def test_v106_small_icons_tight_bounds_and_fine_stroke(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        mb = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        overlay.show_guidance(
            [
                {"shape": "circle", "x": 400, "y": 300, "w": 16, "h": 16, "label": ""},
                {"shape": "oval", "x": 700, "y": 300, "w": 22, "h": 22, "label": ""},
            ],
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=1.0,
        )

        # 16x16 icon -> tight ~24..28 outer bounds, NO huge 32-50px minimum radius floor
        cx1, cy1, rx1, ry1, sw1 = overlay._compute_oval_geometry(overlay._annotations[0])
        assert cx1 == pytest.approx(400.0, abs=0.5)
        assert cy1 == pytest.approx(300.0, abs=0.5)
        assert rx1 == pytest.approx(ry1, abs=0.2)
        assert 24.0 <= rx1 * 2.0 <= 28.0
        assert 24.0 <= ry1 * 2.0 <= 28.0
        assert 2.0 <= sw1 <= 2.4

        # 22x22 icon -> tight ~29..34 outer bounds, symmetric circle
        cx2, cy2, rx2, ry2, sw2 = overlay._compute_oval_geometry(overlay._annotations[1])
        assert cx2 == pytest.approx(700.0, abs=0.5)
        assert cy2 == pytest.approx(300.0, abs=0.5)
        assert rx2 == pytest.approx(ry2, abs=0.2)
        assert 29.0 <= rx2 * 2.0 <= 34.0
        assert 29.0 <= ry2 * 2.0 <= 34.0
        assert 2.0 <= sw2 <= 2.4

        # Minimal hand-drawn wobble <= 2% around exact rx/ry
        path1 = overlay._build_hand_drawn_loop_path(QPointF(cx1, cy1), rx1, ry=ry1, progress=1.0, seed=5)
        br1 = path1.boundingRect()
        assert br1.width() <= rx1 * 2.0 * 1.025 + 0.5
        assert br1.height() <= ry1 * 2.0 * 1.025 + 0.5

        # Rendered ink around the 16x16 icon stays tightly bounded (no 60px blob)
        pm = _render_pixmap(overlay, 1920, 1080, dpr=1.0, phase=0.0)
        # Measure the oval ink box (excluding the detached callout pill/connector starting at x >= 417)
        ink_box = _ink_bounding_box_in_region(pm, 360, 260, 417, 340)
        assert ink_box is not None
        min_x, min_y, max_x, max_y = ink_box
        assert (max_x - min_x) <= 32
        assert (max_y - min_y) <= 32
        img = pm.toImage()
        # Center of icon stays 100% readable (unobscured) and nearby outside points stay clean
        assert img.pixelColor(400, 300).alpha() == 0
        assert img.pixelColor(382, 300).alpha() == 0
        assert img.pixelColor(400, 282).alpha() == 0
        assert img.pixelColor(400, 318).alpha() == 0
    finally:
        overlay.close()


def test_v106_short_wide_text_tight_horizontal_oval_never_overlaps_neighbor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        mb = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        overlay.show_guidance(
            [
                {"shape": "circle", "x": 500, "y": 400, "w": 96, "h": 20, "label": ""},
                {"shape": "ellipse", "x": 900, "y": 400, "w": 110, "h": 18, "label": ""},
                {"shape": "circle", "x": 500, "y": 600, "w": 60, "h": 38, "label": ""},
                {"shape": "circle", "x": 900, "y": 600, "w": 20, "h": 90, "label": ""},
            ],
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=2.0,
        )

        # 1) 96x20 short text -> ~108x28 to 112x30 tight horizontal oval
        cx1, cy1, rx1, ry1, sw1 = overlay._compute_oval_geometry(overlay._annotations[0])
        assert cx1 == pytest.approx(500.0, abs=0.5)
        assert cy1 == pytest.approx(400.0, abs=0.5)
        assert rx1 > ry1 * 3.0
        assert 105.0 <= rx1 * 2.0 <= 112.0
        assert 26.0 <= ry1 * 2.0 <= 30.0
        assert 2.0 <= sw1 <= 2.4

        # Neighbor positioned 14px away to the right, left, above, and below MUST NOT be overlapped!
        # Target 96x20 spans x=[452..548], y=[390..410]
        # Neighbors start at x_right=562, x_left=438, y_top=376, y_bottom=424
        outer_right = cx1 + rx1 * 1.02 + sw1 * 0.5
        outer_left = cx1 - rx1 * 1.02 - sw1 * 0.5
        outer_top = cy1 - ry1 * 1.02 - sw1 * 0.5
        outer_bottom = cy1 + ry1 * 1.02 + sw1 * 0.5
        assert outer_right < 562.0
        assert outer_left > 438.0
        assert outer_top > 376.0
        assert outer_bottom < 424.0

        # 2) 110x18 short text -> tight horizontal oval, rx >> ry, does not overlap neighbor 14px away
        cx2, cy2, rx2, ry2, _ = overlay._compute_oval_geometry(overlay._annotations[1])
        assert rx2 > ry2 * 4.0
        assert 118.0 <= rx2 * 2.0 <= 126.0
        assert 24.0 <= ry2 * 2.0 <= 29.0
        # Target 110x18 spans x=[845..955], y=[391..409] -> neighbors 14px away at x=969, y=377/423
        assert (cx2 + rx2 * 1.02 + sw1 * 0.5) < 969.0
        assert (cy2 - ry2 * 1.02 - sw1 * 0.5) > 377.0
        assert (cy2 + ry2 * 1.02 + sw1 * 0.5) < 423.0

        # 3) 60x38 medium rectangular button stays horizontal (never inflated to a 62x62 circle!)
        _cx3, _cy3, rx3, ry3, _ = overlay._compute_oval_geometry(overlay._annotations[2])
        assert rx3 > ry3
        assert ry3 * 2.0 <= 50.0

        # 4) 20x90 tall element becomes a tight vertical oval (ry > rx)
        _cx4, _cy4, rx4, ry4, _ = overlay._compute_oval_geometry(overlay._annotations[3])
        assert ry4 > rx4 * 3.0
        assert rx4 * 2.0 <= 32.0

        # Verify pixel-level non-overlap at the neighbor 14px above/below/right of 96x20 text
        pm = _render_pixmap(overlay, 1920, 1080, dpr=1.0, phase=0.0)
        img = pm.toImage()
        assert img.pixelColor(500, 400).alpha() == 0  # text center unobscured
        assert img.pixelColor(500, 376).alpha() == 0  # neighbor 14px above untouched
        assert img.pixelColor(500, 424).alpha() == 0  # neighbor 14px below untouched
        assert img.pixelColor(438, 400).alpha() == 0  # neighbor 14px left untouched
    finally:
        overlay.close()


def test_v106_screen_edge_clamping_stays_in_viewport_without_drifting_onto_neighbors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        mb = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        overlay.show_guidance(
            [
                # Top-left corner target right at (4, 4)
                {"shape": "circle", "x": 4, "y": 4, "w": 20, "h": 20, "label": ""},
                # Top-right edge target
                {"shape": "circle", "x": 1916, "y": 6, "w": 22, "h": 20, "label": ""},
                # Bottom-right corner target
                {"shape": "circle", "x": 1916, "y": 1076, "w": 20, "h": 20, "label": ""},
                # Wide text sitting right against top-left edge (x=50, y=12, w=96, h=20 -> left=2, top=2)
                {"shape": "circle", "x": 50, "y": 12, "w": 96, "h": 20, "label": ""},
            ],
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=3.0,
        )

        vw, vh = 1920.0, 1080.0
        for idx, ann in enumerate(overlay._annotations):
            cx, cy, rx, ry, sw = overlay._compute_oval_geometry(ann, view_w=vw, view_h=vh)
            pad = sw * 0.5 + 1.5
            # Entire oval stays cleanly inside viewport bounds
            assert cx - rx >= pad - 0.1, f"ann[{idx}] left leaked: {cx - rx}"
            assert cx + rx <= vw - pad + 0.1, f"ann[{idx}] right leaked: {cx + rx}"
            assert cy - ry >= pad - 0.1, f"ann[{idx}] top leaked: {cy - ry}"
            assert cy + ry <= vh - pad + 0.1, f"ann[{idx}] bottom leaked: {cy + ry}"

            # Hand-drawn loop path with clip_rect stays 100% inside viewport bounds
            clip = QRectF(pad, pad, vw - 2.0 * pad, vh - 2.0 * pad)
            path = overlay._build_hand_drawn_loop_path(
                QPointF(cx, cy),
                rx,
                ry=ry,
                progress=1.0,
                seed=idx + 3,
                clip_rect=clip,
            )
            br = path.boundingRect()
            assert br.left() >= 0.0
            assert br.top() >= 0.0
            assert br.right() <= vw
            assert br.bottom() <= vh

        # Top-left (4,4) w=20,h=20: right edge MUST NOT push outward onto a neighbor at x=32!
        cx0, cy0, rx0, ry0, _ = overlay._compute_oval_geometry(overlay._annotations[0], view_w=vw, view_h=vh)
        raw_rx0, raw_ry0 = overlay._compute_circle_radii(20.0, 20.0, pulse=0.0)
        assert cx0 + rx0 == pytest.approx(4.0 + raw_rx0, abs=0.5)
        assert cy0 + ry0 == pytest.approx(4.0 + raw_ry0, abs=0.5)
        assert cx0 + rx0 < 24.0

        # Bottom-right (1916,1076) w=20,h=20: left/top edges MUST NOT push inward onto neighbors!
        cx2, cy2, rx2, ry2, _ = overlay._compute_oval_geometry(overlay._annotations[2], view_w=vw, view_h=vh)
        assert cx2 - rx2 == pytest.approx(1916.0 - raw_rx0, abs=0.5)
        assert cy2 - ry2 == pytest.approx(1076.0 - raw_ry0, abs=0.5)

        # Wide text against left edge (x=50, w=96 -> target right=98): right edge stays tight at 50 + raw_rx!
        cx3, cy3, rx3, ry3, _ = overlay._compute_oval_geometry(overlay._annotations[3], view_w=vw, view_h=vh)
        raw_rx3, raw_ry3 = overlay._compute_circle_radii(96.0, 20.0, pulse=0.0)
        assert cx3 + rx3 == pytest.approx(50.0 + raw_rx3, abs=0.5)
        assert cy3 + ry3 == pytest.approx(12.0 + raw_ry3, abs=0.5)

        # Offscreen render succeeds cleanly with visible ink near top-left & bottom-right corners
        pm = _render_pixmap(overlay, 1920, 1080, dpr=1.0, phase=0.0)
        assert _ink_bounding_box_in_region(pm, 0, 0, 30, 30) is not None
        assert _ink_bounding_box_in_region(pm, 1890, 1050, 1920, 1080) is not None
    finally:
        overlay.close()


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5, 2.0])
def test_v106_dpi_scales_exact_logical_center_and_tight_radii_all_formats(
    dpi_scale: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        phys_w = int(round(1920 * dpi_scale))
        phys_h = int(round(1080 * dpi_scale))
        mb = {"left": 0, "top": 0, "width": phys_w, "height": phys_h}

        # Logical target: center (600, 320), size 96x20 -> physical scaled by dpi_scale
        px = 600.0 * dpi_scale
        py = 320.0 * dpi_scale
        pw = 96.0 * dpi_scale
        ph = 20.0 * dpi_scale

        # Logical icon via radius=10 (20x20 logical -> physical radius = 10 * dpi_scale)
        ir = 10.0 * dpi_scale

        overlay.show_guidance(
            [
                # 1) Direct x, y, w, h
                {"shape": "circle", "x": px, "y": py, "w": pw, "h": ph},
                # 2) bbox [x1, y1, x2, y2]
                {"shape": "oval", "bbox": [px - pw / 2.0, py - ph / 2.0, px + pw / 2.0, py + ph / 2.0]},
                # 3) rect dict
                {"shape": "circle", "rect": {"x": px - pw / 2.0, "y": py - ph / 2.0, "w": pw, "h": ph}},
                # 4) normalized 0..1000
                {
                    "shape": "circle",
                    "x_norm": (px / phys_w) * 1000.0,
                    "y_norm": (py / phys_h) * 1000.0,
                    "w_norm": (pw / phys_w) * 1000.0,
                    "h_norm": (ph / phys_h) * 1000.0,
                },
                # 5) radius field in physical px (must divide by dpi_scale!)
                {"shape": "circle", "x": 900.0 * dpi_scale, "y": 400.0 * dpi_scale, "radius": ir},
            ],
            monitor_bounds=mb,
            dpi_scale=dpi_scale,
            now=4.0,
        )
        assert overlay.geometry() == QRect(0, 0, 1920, 1080)

        exp_rx, exp_ry = overlay._compute_circle_radii(96.0, 20.0, pulse=0.0)
        for idx in range(4):
            cx, cy, rx, ry, sw = overlay._compute_oval_geometry(overlay._annotations[idx])
            assert cx == pytest.approx(600.0, abs=0.8), f"format {idx} @ {dpi_scale}x"
            assert cy == pytest.approx(320.0, abs=0.8), f"format {idx} @ {dpi_scale}x"
            assert rx == pytest.approx(exp_rx, abs=0.8), f"format {idx} @ {dpi_scale}x"
            assert ry == pytest.approx(exp_ry, abs=0.8), f"format {idx} @ {dpi_scale}x"
            assert 2.0 <= sw <= 2.4

        # Radius target MUST stay ~29px logical (NOT 29*dpi_scale!)
        icx, icy, irx, iry, _ = overlay._compute_oval_geometry(overlay._annotations[4])
        exp_irx, exp_iry = overlay._compute_circle_radii(20.0, 20.0, pulse=0.0)
        assert icx == pytest.approx(900.0, abs=0.8)
        assert icy == pytest.approx(400.0, abs=0.8)
        assert irx == pytest.approx(exp_irx, abs=0.8)
        assert iry == pytest.approx(exp_iry, abs=0.8)
    finally:
        overlay.close()


def test_v106_multimonitor_negative_left_and_positive_right_tight_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        # 1) Secondary monitor LEFT (-1920..0) at 150% DPI (logical 1280x720)
        left_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        # Physical 144x30 -> Logical 96x20 at local center (400, 240) => physical (-1920 + 600, 360) = (-1320, 360)
        overlay.show_guidance(
            [{"shape": "circle", "x": -1320, "y": 360, "w": 144, "h": 30}],
            monitor_index=1,
            monitor_bounds=left_mb,
            dpi_scale=1.5,
            now=5.0,
        )
        assert overlay.geometry() == QRect(-1280, 0, 1280, 720)
        cx_l, cy_l, rx_l, ry_l, _ = overlay._compute_oval_geometry(overlay._annotations[0])
        exp_rx, exp_ry = overlay._compute_circle_radii(96.0, 20.0, pulse=0.0)
        assert cx_l == pytest.approx(400.0, abs=0.6)
        assert cy_l == pytest.approx(240.0, abs=0.6)
        assert rx_l == pytest.approx(exp_rx, abs=0.6)
        assert ry_l == pytest.approx(exp_ry, abs=0.6)

        # 2) Secondary monitor RIGHT (+1920..3840) at 125% DPI (logical 1536x864)
        s_primary = _MockScreen(QRect(0, 0, 1920, 1080), 1.0, QRect(0, 0, 3456, 1080))
        s_right = _MockScreen(QRect(1920, 0, 1536, 864), 1.25, QRect(0, 0, 3456, 1080))
        right_mb = {"left": 1920, "top": 0, "width": 1920, "height": 1080}
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "screens", staticmethod(lambda: [s_primary, s_right]))
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: s_primary))
            # Physical 120x25 -> Logical 96x20 at local center (500, 300) => physical (1920 + 625, 375)
            overlay.show_guidance(
                [{"shape": "oval", "x": 1920 + 625, "y": 375, "w": 120, "h": 25}],
                monitor_index=1,
                monitor_bounds=right_mb,
                dpi_scale=1.25,
                now=6.0,
            )
            assert overlay.geometry() == QRect(1920, 0, 1536, 864)
            cx_r, cy_r, rx_r, ry_r, _ = overlay._compute_oval_geometry(overlay._annotations[0])
            assert cx_r == pytest.approx(500.0, abs=0.6)
            assert cy_r == pytest.approx(300.0, abs=0.6)
            assert rx_r == pytest.approx(exp_rx, abs=0.6)
            assert ry_r == pytest.approx(exp_ry, abs=0.6)
    finally:
        overlay.close()


def test_v106_preserves_primitives_click_through_autoclear_and_fast_render_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    probe_state: dict[str, Any] = {
        "foreground_hwnd": 5001,
        "foreground_title": "Editor",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 50, "y": 50, "w": 900, "h": 650},
    }
    overlay = ScreenGuidanceOverlayWidget(
        SimpleNamespace(event_bus=bus),
        window_probe=lambda _hwnd: dict(probe_state),
    )
    try:
        # 1) Click-through Qt flags + Win32 WS_EX_TRANSPARENT preserved
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert overlay.set_interactive(True) is False

        class _FakeUser32:
            def GetWindowLongPtrW(self, _hwnd: int, idx: int) -> int:  # noqa: N802
                assert idx == GWL_EXSTYLE
                return 0

            def SetWindowLongPtrW(self, _hwnd: int, _idx: int, style: int) -> int:  # noqa: N802
                return style

        ex = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=0x2222)
        assert ex is not None
        assert (ex & CLICK_THROUGH_WIN32_EX_STYLE) == CLICK_THROUGH_WIN32_EX_STYLE
        assert bool(ex & WS_EX_TRANSPARENT) is True
        assert bool(ex & WS_EX_LAYERED) is True
        assert bool(ex & WS_EX_NOACTIVATE) is True

        # 2) All primitives (circle, arrow, label, box) render cleanly together
        mb = {"left": 0, "top": 0, "width": 1280, "height": 720}
        count = overlay.show_guidance(
            [
                {"shape": "circle", "x": 260, "y": 180, "w": 96, "h": 20, "label": "Guardar"},
                {"shape": "arrow", "x": 620, "y": 240, "w": 84, "h": 28, "label": "Enviar", "color": "#22c55e"},
                {"shape": "label", "x": 960, "y": 160, "w": 72, "h": 24, "label": "Menú", "color": "#facc15"},
                {"shape": "box", "bbox": [240, 440, 420, 490], "label": "Buscar"},
            ],
            anchor_hwnd=5001,
            anchor_title="Editor",
            anchor_rect={"x": 50, "y": 50, "w": 900, "h": 650},
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=10.0,
        )
        assert count == 4
        pm = _render_pixmap(overlay, 1280, 720, dpr=1.0, phase=0.4)
        img = pm.toImage()
        assert img.pixelColor(260, 180).alpha() == 0
        assert img.pixelColor(620, 240).alpha() == 0
        assert _ink_bounding_box_in_region(pm, 190, 150, 340, 210) is not None
        assert _ink_bounding_box_in_region(pm, 230, 430, 430, 500) is not None

        # 3) Render latency stays strictly < 3 ms
        pm_bench = QPixmap(1280, 720)
        pm_bench.fill(QColor(0, 0, 0, 0))
        overlay.show_guidance(
            [{"shape": "circle", "x": 520, "y": 320, "w": 96, "h": 20, "label": "Guardar"}],
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=11.0,
        )
        # Warmup
        p_w = QPainter(pm_bench)
        overlay.render_annotations(p_w, 1280.0, 720.0, dpr=1.0, phase=0.2, draw_progress=1.0)
        p_w.end()

        samples: list[float] = []
        for i in range(25):
            pm_bench.fill(QColor(0, 0, 0, 0))
            p = QPainter(pm_bench)
            t0 = time.perf_counter()
            overlay.render_annotations(p, 1280.0, 720.0, dpr=1.0, phase=0.1 * i, draw_progress=1.0)
            samples.append((time.perf_counter() - t0) * 1000.0)
            p.end()
        mean_ms = statistics.mean(samples)
        assert mean_ms < 3.0, f"Tight oval render latency too high: {mean_ms:.3f} ms"
        assert overlay.last_render_ms < 3.0

        # 4) Window-change auto-clear preserved
        overlay.show_guidance(
            [{"shape": "circle", "x": 300, "y": 240, "w": 90, "h": 22, "label": "Guardar"}],
            anchor_hwnd=5001,
            anchor_title="Editor",
            anchor_rect={"x": 50, "y": 50, "w": 900, "h": 650},
            now=12.0,
        )
        probe_state["foreground_hwnd"] = 6002
        probe_state["foreground_title"] = "Otra App"
        assert overlay.check_anchor_validity() == "window_changed"
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False

        # 5) Pause, STOP, and needs_clarification clear preserved
        for topic, payload, expected_reason in (
            ("agent.paused", {"paused": True, "source": "test"}, "paused"),
            ("agent.safety_stop", {"source": "test"}, "safety_stop"),
            ("agent.guidance", {"action": "clear", "reason": "needs_clarification"}, "needs_clarification"),
        ):
            overlay.show_guidance(
                [{"shape": "circle", "x": 400, "y": 300, "w": 80, "h": 20, "label": "Item"}],
                now=13.0,
            )
            assert overlay.has_active_annotations is True
            bus.publish(topic, payload)
            overlay.process_pending_events(now=13.1)
            assert overlay.has_active_annotations is False
            assert overlay.isVisible() is False
            assert overlay.last_clear_reason == expected_reason
    finally:
        overlay.close()
