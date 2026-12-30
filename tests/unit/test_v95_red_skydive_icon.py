from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.minimal_orb import (
    build_minimal_orb_icon,
    default_orb_assets_dir,
    draw_red_skydive_badge,
    export_minimal_orb_icon_assets,
    render_minimal_orb_pixmap,
)
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v95_red_icon") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _luminance(col: QColor) -> float:
    return 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()


def _make_mouse_event(
    event_type: QEvent.Type,
    local_pos: QPointF,
    global_pos: QPointF | None = None,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    buttons: Qt.MouseButton = Qt.MouseButton.LeftButton,
) -> QMouseEvent:
    gpos = local_pos if global_pos is None else global_pos
    return QMouseEvent(event_type, local_pos, gpos, button, buttons, Qt.KeyboardModifier.NoModifier)


def _count_red_and_dark_pixels(img: QImage) -> tuple[int, int]:
    red_dominant = 0
    dark_center = 0
    cx, cy = img.width() // 2, img.height() // 2
    r_inner = max(4, min(img.width(), img.height()) // 6)
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if c.alpha() < 160:
                continue
            if c.red() > 140 and c.red() > c.green() + 45 and c.red() > c.blue() + 45:
                red_dominant += 1
            if abs(x - cx) <= r_inner and abs(y - cy) <= r_inner and _luminance(c) < 65.0:
                dark_center += 1
    return red_dominant, dark_center


def test_draw_red_skydive_badge_vector_colors_arrow_and_muted_state() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])

    pm = QPixmap(128, 128)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    draw_red_skydive_badge(p, QRectF(4.0, 4.0, 120.0, 120.0), phase=0.5, state="listening", muted=False)
    p.end()
    img = pm.toImage()

    # Corners must remain transparent outside scalloped silhouette
    assert img.pixelColor(2, 2).alpha() == 0
    assert img.pixelColor(125, 2).alpha() == 0

    red_px, dark_arrow_px = _count_red_and_dark_pixels(img)
    assert red_px > 2500, f"Expected strong red scalloped body, got {red_px} red-dominant pixels"
    assert dark_arrow_px > 220, f"Expected centered dark pointer arrow, got {dark_arrow_px} dark pixels"

    # Muted state desaturates noticeably vs active crimson
    pm_muted = QPixmap(128, 128)
    pm_muted.fill(QColor(0, 0, 0, 0))
    p_m = QPainter(pm_muted)
    draw_red_skydive_badge(p_m, QRectF(4.0, 4.0, 120.0, 120.0), phase=0.5, state="listening", muted=True)
    p_m.end()
    muted_red_px, muted_dark_px = _count_red_and_dark_pixels(pm_muted.toImage())
    assert muted_red_px < red_px // 4
    assert muted_dark_px > 180


def test_collapsed_red_skydive_widget_stop_button_and_themes(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v95_stop"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    safety_stops: list[dict[str, Any]] = []
    sub_id = rt.event_bus.subscribe("agent.safety_stop", lambda _t, payload: safety_stops.append(dict(payload)))
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)
        assert bar.is_collapsed is True
        assert (bar.width(), bar.height()) == (bar.MINIMAL_ICON_WIDTH, bar.MINIMAL_ICON_HEIGHT)
        assert not bar._badge_rect.isEmpty()
        assert not bar._stop_btn_rect.isEmpty()
        assert rt.live_voice is None
        assert bar._collapsed_status_label() == "Solo texto"

        # Hovering Stop button stays collapsed and highlights Stop
        stop_c = bar._stop_btn_rect.center()
        bar.mouseMoveEvent(
            _make_mouse_event(QEvent.Type.MouseMove, stop_c, stop_c, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.is_collapsed is True
        assert bar._hover_btn == "stop"

        # Clicking Stop button triggers safety stop IMMEDIATELY without expanding or dragging
        prev_pos = bar.pos()
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, stop_c, stop_c))
        bar.mouseReleaseEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                stop_c,
                stop_c,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.is_collapsed is True
        assert bar.pos() == prev_pos
        assert bar.status_text == "Detenido"
        assert bar._collapsed_status_label() == "Detenido"
        assert len(safety_stops) >= 1

        # Verify light vs dark pill luminance and red badge pixels in collapsed widget
        pm_light = QPixmap(bar.MINIMAL_ICON_WIDTH, bar.MINIMAL_ICON_HEIGHT)
        pm_light.fill(QColor(0, 0, 0, 0))
        p_l = QPainter(pm_light)
        bar.render_bar(p_l, float(bar.MINIMAL_ICON_WIDTH), float(bar.MINIMAL_ICON_HEIGHT), phase=0.2)
        p_l.end()
        img_l = pm_light.toImage()
        probe_x = int(bar._pill_rect.left() + 10)
        probe_y = int(bar._pill_rect.bottom() - 5)
        assert _luminance(img_l.pixelColor(probe_x, probe_y)) > 210.0

        # Red scalloped badge sits at top center above pill
        bc = bar._badge_rect.center()
        badge_red = img_l.pixelColor(int(bc.x() + 15), int(bc.y() - 9))
        assert badge_red.alpha() > 200 and badge_red.red() > badge_red.green() + 50
        badge_arrow = img_l.pixelColor(int(bc.x()), int(bc.y()))
        assert badge_arrow.alpha() > 200 and _luminance(badge_arrow) < 70.0

        rt.voice.set_skydive_bar_theme("dark", event_bus=rt.event_bus)
        bar.process_pending_events(now=2.0)
        pm_dark = QPixmap(bar.MINIMAL_ICON_WIDTH, bar.MINIMAL_ICON_HEIGHT)
        pm_dark.fill(QColor(0, 0, 0, 0))
        p_d = QPainter(pm_dark)
        bar.render_bar(p_d, float(bar.MINIMAL_ICON_WIDTH), float(bar.MINIMAL_ICON_HEIGHT), phase=0.2)
        p_d.end()
        assert _luminance(pm_dark.toImage().pixelColor(probe_x, probe_y)) < 60.0
    finally:
        rt.event_bus.unsubscribe(sub_id)
        bar.close()
        rt.shutdown()


def test_regenerated_nova_orb_icon_assets_are_red_skydive_badge(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])

    # Verify checked-in assets/nova_orb_icon.png and .ico carry red badge + dark pointer pixels
    assets = default_orb_assets_dir()
    png_path = assets / "nova_orb_icon.png"
    ico_path = assets / "nova_orb_icon.ico"
    assert png_path.is_file()
    assert ico_path.is_file()

    img_png = QImage(str(png_path))
    assert not img_png.isNull() and img_png.width() == 256 and img_png.height() == 256
    red_px, dark_px = _count_red_and_dark_pixels(img_png)
    assert red_px > 12000
    assert dark_px > 900

    # Verify ICO loads cleanly via Pillow with multi-size icon and red pixels
    from PIL import Image

    with Image.open(ico_path) as im:
        rgba = im.convert("RGBA")
        w, h = rgba.size
        assert w >= 32 and h >= 32
        pixels = (
            rgba.get_flattened_data()
            if hasattr(rgba, "get_flattened_data")
            else rgba.getdata()
        )
        red_ico = sum(
            1
            for r, g, b, a in pixels
            if a > 160 and r > 140 and r > g + 45 and r > b + 45
        )
        assert red_ico > (w * h) // 6

    # Verify render_minimal_orb_pixmap & export helper work at crisp sizes
    pm32 = render_minimal_orb_pixmap(32, style="orb")
    assert not pm32.isNull() and pm32.width() == 32
    ic = build_minimal_orb_icon()
    assert not ic.isNull()

    exported = export_minimal_orb_icon_assets(tmp_path / "assets_out")
    assert Path(exported["png"]).is_file()
    assert Path(exported["ico"]).is_file()
