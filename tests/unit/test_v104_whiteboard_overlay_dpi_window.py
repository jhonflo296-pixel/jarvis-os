from __future__ import annotations

import shutil
import statistics
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as vis_mod
import jarvis.tools.windows_control as wc_mod
from jarvis.app import build_runtime
from jarvis.core.state import BoundedEventBus
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import (
    CLICK_THROUGH_WIN32_EX_STYLE,
    GWL_EXSTYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TRANSPARENT,
    ScreenGuidanceOverlayWidget,
)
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


def _render_overlay_pixmap(
    overlay: ScreenGuidanceOverlayWidget,
    width: int,
    height: int,
    *,
    dpr: float | None = None,
) -> QPixmap:
    pm = QPixmap(width, height)
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    overlay.render_annotations(painter, float(width), float(height), dpr=dpr, phase=0.6, draw_progress=1.0)
    painter.end()
    return pm


def _render_bar_pixmap(bar: SkydiveFloatingBarWidget) -> QPixmap:
    pm = QPixmap(max(40, bar.width()), max(40, bar.height()))
    pm.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pm)
    bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.5)
    painter.end()
    return pm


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


def test_v104_click_through_no_focus_and_win32_ex_style(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=bus))
    try:
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus) is True
        assert bool(overlay.windowFlags() & Qt.WindowType.WindowTransparentForInput) is True
        assert overlay.focusPolicy() == Qt.FocusPolicy.NoFocus

        # Even if set_interactive(True) is called, default guidance annotations remain 100% click-through
        assert overlay.set_interactive(True) is False
        assert overlay.is_click_through is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True

        # Win32 extended styles enforce WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_NOACTIVATE
        applied: dict[str, int] = {}

        class _FakeUser32:
            def GetWindowLongPtrW(self, hwnd: int, idx: int) -> int:  # noqa: N802
                assert hwnd == 0xABCD
                assert idx == GWL_EXSTYLE
                return 0x00000100

            def SetWindowLongPtrW(self, hwnd: int, idx: int, style: int) -> int:  # noqa: N802
                applied["hwnd"] = hwnd
                applied["idx"] = idx
                applied["style"] = style
                return style

        new_style = overlay._apply_win32_click_through(user32=_FakeUser32(), hwnd_override=0xABCD)
        assert new_style is not None
        assert (new_style & CLICK_THROUGH_WIN32_EX_STYLE) == CLICK_THROUGH_WIN32_EX_STYLE
        assert bool(new_style & WS_EX_TRANSPARENT) is True
        assert bool(new_style & WS_EX_LAYERED) is True
        assert bool(new_style & WS_EX_NOACTIVATE) is True
        assert bool(new_style & WS_EX_TOOLWINDOW) is True
        assert applied["style"] == new_style
    finally:
        overlay.close()


def test_v104_normalization_0_1_vs_0_1000_and_whiteboard_primitives_rendering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=bus))
    try:
        mb = {"left": 0, "top": 0, "width": 1920, "height": 1080}
        count = overlay.show_guidance(
            [
                # 0..1 normalized coordinates + oval alias -> circle
                {
                    "shape": "oval",
                    "x_norm": 0.25,
                    "y_norm": 0.50,
                    "w_norm": 0.10,
                    "h_norm": 0.05,
                    "label": "Guardar",
                    "confidence": 0.94,
                    "localization_source": "uia",
                },
                # 0..1000 normalized coordinates (VLM grid) -> arrow
                {
                    "shape": "arrow",
                    "x_norm": 500,
                    "y_norm": 250,
                    "w_norm": 80,
                    "h_norm": 40,
                    "label": "Enviar",
                    "color": "#22c55e",
                },
                # Edge-near label primitive (smart clamping inside screen bounds)
                {
                    "shape": "label",
                    "x": 1885,
                    "y": 30,
                    "w": 60,
                    "h": 28,
                    "label": "Menú Archivo",
                    "color": "#facc15",
                },
                # Box from bbox [x1, y1, x2, y2]
                {
                    "shape": "box",
                    "bbox": [300, 700, 480, 760],
                    "label": "Campo búsqueda",
                },
            ],
            monitor_bounds=mb,
            dpi_scale=1.0,
            now=10.0,
        )
        assert count == 4
        anns = overlay._annotations
        assert anns[0]["kind"] == "circle"
        assert anns[0]["x"] == pytest.approx(480.0, abs=0.5)
        assert anns[0]["y"] == pytest.approx(540.0, abs=0.5)
        assert anns[0]["width"] == pytest.approx(192.0, abs=0.5)
        assert anns[0]["height"] == pytest.approx(54.0, abs=0.5)
        assert anns[0]["confidence"] == pytest.approx(0.94)
        assert anns[0]["localization_source"] == "uia"

        assert anns[1]["kind"] == "arrow"
        assert anns[1]["x"] == pytest.approx(960.0, abs=0.5)
        assert anns[1]["y"] == pytest.approx(270.0, abs=0.5)
        assert anns[1]["width"] == pytest.approx(153.6, abs=0.5)

        assert anns[2]["kind"] == "label"
        assert anns[3]["kind"] == "box"
        assert anns[3]["x"] == pytest.approx(390.0)
        assert anns[3]["y"] == pytest.approx(730.0)
        assert anns[3]["width"] == pytest.approx(180.0)
        assert anns[3]["height"] == pytest.approx(60.0)

        # Edge-near label pill MUST clamp strictly inside screen bounds
        lx2, ly2, lw2, lh2 = overlay._annotation_logical_center(anns[2], view_w=1920.0, view_h=1080.0, dpr=1.0)
        t_rect2 = overlay._compute_target_rect("label", lx2, ly2, lw2, lh2, pulse=0.0)
        pill2 = overlay._measure_pill_rect(anns[2], t_rect2, view_w=1920.0, view_h=1080.0, multi_step=True)
        assert pill2 is not None
        assert pill2.left() >= 14.0
        assert pill2.top() >= 14.0
        assert pill2.right() <= 1920.0 - 14.0
        assert pill2.bottom() <= 1080.0 - 14.0

        # Render all 4 primitives and confirm non-empty crisp ink while element text centers stay readable
        pm = _render_overlay_pixmap(overlay, 1920, 1080, dpr=1.0)
        img = pm.toImage()
        # Circle & arrow centers remain unobscured (alpha == 0)
        assert img.pixelColor(480, 540).alpha() == 0
        assert img.pixelColor(960, 270).alpha() == 0
        # Label target center remains unobscured
        assert img.pixelColor(1885, 30).alpha() == 0
        # Arrow region has visible green ink pixels around the arrow shaft/pill
        green_ink = 0
        for y in range(210, 330, 4):
            for x in range(960, 1260, 4):
                c = img.pixelColor(x, y)
                if c.alpha() > 140 and c.green() > 150:
                    green_ink += 1
        assert green_ink > 25
    finally:
        overlay.close()


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5, 2.0])
def test_v104_dpi_scaling_exact_logical_mapping_and_overlay_geometry(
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
        target_phys_x = int(round(1000 * dpi_scale))
        target_phys_y = int(round(400 * dpi_scale))
        target_phys_w = int(round(160 * dpi_scale))
        target_phys_h = int(round(48 * dpi_scale))

        overlay.show_guidance(
            [
                {
                    "shape": "circle",
                    "x": target_phys_x,
                    "y": target_phys_y,
                    "w": target_phys_w,
                    "h": target_phys_h,
                    "label": "Guardar",
                }
            ],
            monitor_bounds=mb,
            dpi_scale=dpi_scale,
            now=1.0,
        )
        assert overlay.geometry() == QRect(0, 0, 1920, 1080)
        lx, ly, lw, lh = overlay._annotation_logical_center(
            overlay._annotations[0],
            view_w=float(overlay.width()),
            view_h=float(overlay.height()),
        )
        assert lx == pytest.approx(1000.0, abs=0.5)
        assert ly == pytest.approx(400.0, abs=0.5)
        assert lw == pytest.approx(160.0, abs=0.5)
        assert lh == pytest.approx(48.0, abs=0.5)
    finally:
        overlay.close()


def test_v104_multimonitor_negative_left_top_and_right_mixed_dpi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        # 1) Secondary monitor to the LEFT with negative X (-1920..0) at 150% DPI
        left_mb = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
        overlay.show_guidance(
            [{"shape": "circle", "x": -960, "y": 540, "w": 150, "h": 60, "label": "Botón Izquierdo"}],
            monitor_index=1,
            monitor_bounds=left_mb,
            dpi_scale=1.5,
            now=2.0,
        )
        # Logical rect covers the secondary monitor (-1280, 0, 1280, 720)
        assert overlay.geometry() == QRect(-1280, 0, 1280, 720)
        lx, ly, lw, lh = overlay._annotation_logical_center(
            overlay._annotations[0],
            view_w=float(overlay.width()),
            view_h=float(overlay.height()),
        )
        # Exact center of 1280x720 local overlay widget!
        assert lx == pytest.approx(640.0, abs=0.5)
        assert ly == pytest.approx(360.0, abs=0.5)
        assert lw == pytest.approx(100.0, abs=0.5)
        assert lh == pytest.approx(40.0, abs=0.5)

        # Normalized 0..1000 coordinates on negative-left monitor map into negative X physical space
        overlay.show_guidance(
            [{"shape": "arrow", "x_norm": 250, "y_norm": 500, "label": "Norm Izq"}],
            monitor_bounds=left_mb,
            dpi_scale=1.0,
            now=3.0,
        )
        assert overlay._annotations[0]["x"] == pytest.approx(-1440.0, abs=0.5)
        assert overlay._annotations[0]["y"] == pytest.approx(540.0, abs=0.5)
        lx_n, ly_n, _, _ = overlay._annotation_logical_center(
            overlay._annotations[0],
            view_w=1920.0,
            view_h=1080.0,
        )
        assert lx_n == pytest.approx(480.0, abs=0.5)
        assert ly_n == pytest.approx(540.0, abs=0.5)

        # 2) Secondary monitor ABOVE primary with negative Y (0..-1080)
        top_mb = {"left": 0, "top": -1080, "width": 1920, "height": 1080}
        overlay.show_guidance(
            [{"shape": "label", "x": 960, "y": -540, "w": 120, "h": 40, "label": "Monitor Superior"}],
            monitor_bounds=top_mb,
            dpi_scale=1.0,
            now=4.0,
        )
        assert overlay.geometry() == QRect(0, -1080, 1920, 1080)
        lx_t, ly_t, _, _ = overlay._annotation_logical_center(
            overlay._annotations[0],
            view_w=1920.0,
            view_h=1080.0,
        )
        assert lx_t == pytest.approx(960.0, abs=0.5)
        assert ly_t == pytest.approx(540.0, abs=0.5)

        # 3) Mixed-DPI Qt multi-monitor: primary 100% (0,0,1920,1080) + right 125% (1920,0,1536,864)
        s_primary = _MockScreen(QRect(0, 0, 1920, 1080), 1.0, QRect(0, 0, 3456, 1080))
        s_right = _MockScreen(QRect(1920, 0, 1536, 864), 1.25, QRect(0, 0, 3456, 1080))
        right_mb = {"left": 1920, "top": 0, "width": 1920, "height": 1080}
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "screens", staticmethod(lambda: [s_primary, s_right]))
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: s_primary))
            overlay.show_guidance(
                [{"shape": "circle", "x": 1920 + 625, "y": 500, "w": 125, "h": 50, "label": "Monitor Derecho"}],
                monitor_index=1,
                monitor_bounds=right_mb,
                dpi_scale=1.25,
                now=5.0,
            )
            # Matches s_right's exact Qt screen geometry (1920, 0, 1536, 864) with zero drift!
            assert overlay.geometry() == QRect(1920, 0, 1536, 864)
            lx_r, ly_r, lw_r, lh_r = overlay._annotation_logical_center(
                overlay._annotations[0],
                view_w=1536.0,
                view_h=864.0,
            )
            assert lx_r == pytest.approx(500.0, abs=0.5)
            assert ly_r == pytest.approx(400.0, abs=0.5)
            assert lw_r == pytest.approx(100.0, abs=0.5)
            assert lh_r == pytest.approx(40.0, abs=0.5)
    finally:
        overlay.close()


def test_v104_window_change_move_minimize_close_auto_invalidation_and_nova_ignore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    clear_events: list[dict[str, Any]] = []
    sub_id = bus.subscribe(
        "agent.guidance",
        lambda _t, p: clear_events.append(dict(p)) if p.get("action") == "clear" else None,
    )
    probe_state: dict[str, Any] = {
        "foreground_hwnd": 1001,
        "foreground_title": "Bloc de notas",
        "anchor_exists": True,
        "anchor_minimized": False,
        "anchor_rect": {"x": 100, "y": 100, "w": 800, "h": 600},
    }
    overlay = ScreenGuidanceOverlayWidget(
        SimpleNamespace(event_bus=bus),
        window_probe=lambda _hwnd: dict(probe_state),
    )
    overlay.set_ignored_hwnds({9999, 9998})
    try:
        def _arm() -> None:
            probe_state.update(
                {
                    "foreground_hwnd": 1001,
                    "foreground_title": "Bloc de notas",
                    "anchor_exists": True,
                    "anchor_minimized": False,
                    "anchor_rect": {"x": 100, "y": 100, "w": 800, "h": 600},
                }
            )
            overlay.show_guidance(
                [{"shape": "circle", "x": 300, "y": 250, "w": 90, "h": 36, "label": "Guardar"}],
                anchor_hwnd=1001,
                anchor_title="Bloc de notas",
                anchor_rect={"x": 100, "y": 100, "w": 800, "h": 600},
                now=10.0,
            )
            assert overlay.has_active_annotations is True

        # 1) Small <=12px jitter or clicking NOVA's own cloud HWND does NOT clear marks
        _arm()
        probe_state["anchor_rect"] = {"x": 108, "y": 105, "w": 800, "h": 600}
        assert overlay.check_anchor_validity() is None
        assert overlay.has_active_annotations is True

        probe_state["foreground_hwnd"] = 9999
        probe_state["foreground_title"] = "NOVA — Skydive Bar"
        assert overlay.check_anchor_validity() is None
        assert overlay.has_active_annotations is True

        # 2) Switching to another non-NOVA foreground window -> window_changed
        probe_state["foreground_hwnd"] = 2002
        probe_state["foreground_title"] = "Calculadora"
        assert overlay.check_anchor_validity() == "window_changed"
        assert overlay.has_active_annotations is False
        assert overlay.isVisible() is False
        assert overlay.last_clear_reason == "window_changed"
        assert clear_events[-1]["reason"] == "window_changed"

        # 3) Moving anchored window beyond 12px tolerance -> window_moved
        _arm()
        probe_state["anchor_rect"] = {"x": 140, "y": 100, "w": 800, "h": 600}
        assert overlay.check_anchor_validity() == "window_moved"
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_moved"

        # 4) Resizing anchored window beyond 12px tolerance -> window_moved
        _arm()
        probe_state["anchor_rect"] = {"x": 100, "y": 100, "w": 920, "h": 600}
        assert overlay.check_anchor_validity() == "window_moved"
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_moved"

        # 5) Minimizing anchored window -> window_closed
        _arm()
        probe_state["anchor_minimized"] = True
        assert overlay.check_anchor_validity() == "window_closed"
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_closed"

        # 6) Closing anchored window -> window_closed
        _arm()
        probe_state["anchor_exists"] = False
        assert overlay.check_anchor_validity() == "window_closed"
        assert overlay.has_active_annotations is False
        assert overlay.last_clear_reason == "window_closed"
    finally:
        bus.unsubscribe(sub_id)
        overlay.close()


def test_v104_win32_default_window_probe_reads_foreground_rect_iconic_and_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        class _FakeUser32:
            def GetForegroundWindow(self) -> int:  # noqa: N802
                return 4242

            def GetWindowTextLengthW(self, hwnd: int) -> int:  # noqa: N802
                return len("Bloc de notas") if hwnd == 4242 else 0

            def GetWindowTextW(self, hwnd: int, buf: Any, _n: int) -> int:  # noqa: N802
                if hwnd == 4242:
                    buf.value = "Bloc de notas"
                    return len(buf.value)
                return 0

            def IsWindow(self, hwnd: int) -> int:  # noqa: N802
                return 1 if hwnd == 4242 else 0

            def IsIconic(self, _hwnd: int) -> int:  # noqa: N802
                return 0

            def GetWindowRect(self, hwnd: int, rect_ptr: Any) -> int:  # noqa: N802
                if hwnd != 4242:
                    return 0
                rc = rect_ptr._obj
                rc.left = 120
                rc.top = 80
                rc.right = 1120
                rc.bottom = 780
                return 1

        with monkeypatch.context() as mp:
            mp.delenv("QT_QPA_PLATFORM", raising=False)
            mp.setattr("jarvis.ui.guidance_overlay.ctypes.windll", SimpleNamespace(user32=_FakeUser32()))
            res = overlay._default_window_probe(4242)
            assert res == {
                "foreground_hwnd": 4242,
                "foreground_title": "Bloc de notas",
                "anchor_exists": True,
                "anchor_minimized": False,
                "anchor_rect": {"x": 120, "y": 80, "w": 1000, "h": 700},
            }
            res_missing = overlay._default_window_probe(9999)
            assert res_missing is not None
            assert res_missing["anchor_exists"] is False
    finally:
        overlay.close()


def test_v104_floating_cloud_clear_marks_button_pause_stop_and_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v104_cloud_clear"), offline=True)
    monkeypatch.setattr(vis_mod, "trigger_visual_safety_stop", lambda **_kw: None)
    monkeypatch.setattr(vis_mod, "trigger_visual_pause", lambda **_kw: None)
    monkeypatch.setattr(wc_mod, "release_all_held_inputs", lambda: {"ok": True}, raising=False)

    win = JarvisMainWindow(rt)
    try:
        # Enter compact mode (v105 opens horizontal capsule) and collapse to cloud to test collapsed clear pill
        win.switch_to_compact(force_skydive=True)
        assert win.isVisible() is False
        win.skydive_bar.collapse_to_cloud()
        assert win.skydive_bar.is_collapsed is True
        assert win.skydive_bar.has_active_annotations is False
        assert win.skydive_bar.active_annotations_count == 0
        assert win.skydive_bar.clear_marks_btn_rect.isEmpty() is True

        # 1) Show 2 whiteboard annotations -> both overlay AND collapsed floating cloud show clear pill
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "goal": "Botón Guardar",
                "annotations": [
                    {"shape": "circle", "x": 400, "y": 300, "w": 110, "h": 40, "label": "Guardar"},
                    {"shape": "arrow", "x": 620, "y": 300, "w": 90, "h": 36, "label": "Enviar"},
                ],
                "monitor_bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080},
                "dpi_scale": 1.0,
            },
        )
        win.guidance_overlay.process_pending_events(now=1.0)
        win.skydive_bar.process_pending_events(now=1.0)
        assert win.guidance_overlay.has_active_annotations is True
        assert win.guidance_overlay.active_annotations_count == 2
        assert win.skydive_bar.has_active_annotations is True
        assert win.skydive_bar.active_annotations_count == 2
        assert win.skydive_bar.clear_marks_btn_rect.isEmpty() is False
        _render_bar_pixmap(win.skydive_bar)

        # 1-click "✕ Marcas" button on COLLAPSED floating cloud dismisses marks WITHOUT opening Mission Center!
        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar.clear_marks_btn_rect.center())
        )
        win.guidance_overlay.process_pending_events(now=1.1)
        win.skydive_bar.process_pending_events(now=1.1)
        assert win.isVisible() is False
        assert win.guidance_overlay.has_active_annotations is False
        assert win.guidance_overlay.isVisible() is False
        assert win.skydive_bar.has_active_annotations is False
        assert win.skydive_bar.clear_marks_btn_rect.isEmpty() is True

        # 2) Expanded capsule also exposes 1-click "✕ Marcas" when marks are active & clears cleanly
        win.skydive_bar.expand_bar(now=2.0)
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"shape": "label", "x": 500, "y": 240, "w": 100, "h": 34, "label": "Archivo"}],
            },
        )
        win.guidance_overlay.process_pending_events(now=2.1)
        win.skydive_bar.process_pending_events(now=2.1)
        assert win.skydive_bar.is_collapsed is False
        assert win.skydive_bar.has_active_annotations is True
        assert win.skydive_bar.clear_marks_btn_rect.isEmpty() is False
        assert win.skydive_bar._hit_test_button(win.skydive_bar.clear_marks_btn_rect.center()) == "clear_marks"
        _render_bar_pixmap(win.skydive_bar)

        win.skydive_bar.mousePressEvent(
            _mouse_event(QEvent.Type.MouseButtonPress, win.skydive_bar.clear_marks_btn_rect.center())
        )
        win.guidance_overlay.process_pending_events(now=2.2)
        win.skydive_bar.process_pending_events(now=2.2)
        assert win.guidance_overlay.has_active_annotations is False
        assert win.skydive_bar.has_active_annotations is False
        assert win.skydive_bar.clear_marks_btn_rect.isEmpty() is True

        # 3) Pause (agent.paused) immediately clears marks on BOTH overlay and floating cloud
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"shape": "circle", "x": 320, "y": 220, "w": 80, "h": 36, "label": "Imprimir"}],
            },
        )
        win.guidance_overlay.process_pending_events(now=3.0)
        win.skydive_bar.process_pending_events(now=3.0)
        assert win.guidance_overlay.has_active_annotations is True
        assert win.skydive_bar.has_active_annotations is True

        rt.event_bus.publish("agent.paused", {"paused": True, "source": "test"})
        win.guidance_overlay.process_pending_events(now=3.1)
        win.skydive_bar.process_pending_events(now=3.1)
        assert win.guidance_overlay.has_active_annotations is False
        assert win.guidance_overlay.isVisible() is False
        assert win.guidance_overlay.last_clear_reason == "paused"
        assert win.skydive_bar.has_active_annotations is False

        # 4) STOP immediately clears marks and preserves revoked Screen AI isolation
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"shape": "arrow", "x": 450, "y": 260, "w": 90, "h": 36, "label": "Ajustes"}],
            },
        )
        win.guidance_overlay.process_pending_events(now=4.0)
        win.skydive_bar.process_pending_events(now=4.0)
        assert win.guidance_overlay.has_active_annotations is True

        win.skydive_bar._trigger_stop_action()
        app.processEvents()
        win.guidance_overlay.process_pending_events(now=4.1)
        win.skydive_bar.process_pending_events(now=4.1)
        assert win.guidance_overlay.has_active_annotations is False
        assert win.guidance_overlay.isVisible() is False
        assert win.skydive_bar.has_active_annotations is False
        assert rt.screen_consent.is_active() is False
        assert rt.capture.screen_enabled is False
        assert win.btn_call_audio.text() == "📞 LLAMADAS: AUTO"
    finally:
        win.close()
        rt.shutdown()


def test_v104_overlay_render_latency_benchmark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        samples_ms: list[float] = []
        annotations = [
            {"shape": "circle", "x": 420, "y": 300, "w": 120, "h": 42, "label": "Guardar"},
            {"shape": "arrow", "x": 860, "y": 420, "w": 110, "h": 38, "label": "Enviar"},
            {"shape": "label", "x": 1120, "y": 160, "w": 96, "h": 32, "label": "Archivo"},
        ]
        # Warmup pass
        overlay.show_guidance(
            annotations,
            monitor_bounds={"left": 0, "top": 0, "width": 1920, "height": 1080},
            dpi_scale=1.5,
            now=1.0,
        )
        _render_overlay_pixmap(overlay, 1280, 720, dpr=1.5)

        for i in range(20):
            t0 = time.perf_counter()
            overlay.show_guidance(
                annotations,
                monitor_bounds={"left": 0, "top": 0, "width": 1920, "height": 1080},
                dpi_scale=1.5,
                now=2.0 + i * 0.1,
            )
            _render_overlay_pixmap(overlay, 1280, 720, dpr=1.5)
            samples_ms.append((time.perf_counter() - t0) * 1000.0)

        mean_ms = statistics.mean(samples_ms)
        p95_ms = sorted(samples_ms)[int(0.95 * (len(samples_ms) - 1))]
        assert overlay.last_render_ms >= 0.0
        assert mean_ms < 25.0, f"Overlay show+render mean latency too high: {mean_ms:.2f} ms"
        assert p95_ms < 50.0, f"Overlay show+render p95 latency too high: {p95_ms:.2f} ms"
    finally:
        overlay.close()
