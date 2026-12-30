from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.guidance_overlay import ScreenGuidanceOverlayWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v91") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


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


def _luminance(col: QColor) -> float:
    return 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()


def _median_surface_luminance(img: QImage, x0: int, y0: int, x1: int, y1: int) -> float:
    vals: list[float] = []
    for y in range(max(0, y0), min(img.height(), y1), 2):
        for x in range(max(0, x0), min(img.width(), x1), 2):
            c = img.pixelColor(x, y)
            if c.alpha() > 200:
                vals.append(_luminance(c))
    assert vals, f"No opaque pixels found in ({x0},{y0})..({x1},{y1})"
    vals.sort()
    return vals[len(vals) // 2]


def test_skydive_white_hud_frosted_luminance_gap_and_compact_card(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v91_white"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        # Must NEVER drop WindowDoesNotAcceptFocus
        assert bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert bar.CARD_MAX_WIDTH == 468
        assert bar.MAX_EXPANDED_HEIGHT == 188

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        rt.event_bus.publish(
            "agent.skydive_bar",
            {
                "action": "text",
                "text": "Listo: revisé tu cuenta y no tienes suscripciones activas.",
                "streaming": False,
                "show_card": True,
            },
        )
        bar.process_pending_events(now=10.0)
        assert bar.height() <= bar.MAX_EXPANDED_HEIGHT
        assert bar.width() <= bar.MAX_WIDTH

        pm = QPixmap(520, 160)
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        bar.render_bar(p, 520.0, 160.0, phase=0.7)
        p.end()

        img = pm.toImage()
        # 1. Frosted white capsule luminance > 215
        pill = bar._pill_rect
        pill_lum = _median_surface_luminance(
            img,
            int(pill.left() + 72),
            int(pill.top() + 5),
            int(pill.right() - 120),
            int(pill.bottom() - 5),
        )
        assert pill_lum > 215.0

        # Dark obsidian waveform lozenge on the left stays crisp dark contrast
        loz_center = bar._wave_rect.center()
        loz_edge = img.pixelColor(int(bar._wave_rect.left() + 4), int(loz_center.y()))
        assert loz_edge.alpha() > 200
        assert _luminance(loz_edge) < 50.0

        # 2. Exact 8px strictly transparent gap below capsule (y=43..51, alpha==0 at y=47)
        assert bar._card_rect.top() - bar._pill_rect.bottom() == pytest.approx(8.0)
        for sample_x in (110, 190, 260, 330, 410):
            assert img.pixelColor(sample_x, 47).alpha() == 0

        # 3. Frosted white detached response card luminance > 215
        card = bar._card_rect
        card_lum = _median_surface_luminance(
            img,
            int(card.left() + 14),
            int(card.top() + 8),
            int(card.right() - 24),
            int(card.bottom() - 8),
        )
        assert card_lum > 215.0

        # 4. Matching frosted white quick composer surface
        pm_comp = QPixmap(bar.composer.WIDTH, bar.composer.HEIGHT)
        pm_comp.fill(QColor(0, 0, 0, 0))
        bar.composer.render(pm_comp)
        comp_lum = _median_surface_luminance(
            pm_comp.toImage(),
            24,
            8,
            bar.composer.WIDTH - 24,
            bar.composer.HEIGHT - 8,
        )
        assert comp_lum > 215.0
    finally:
        bar.close()
        rt.shutdown()


def test_skydive_drag_before_paint_pill_and_card_header_composer_follow(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v91_drag"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        # Even BEFORE any paintEvent/render_bar, layout rects must be populated deterministically
        assert not bar._pill_rect.isEmpty()
        assert not bar._wave_rect.isEmpty()
        assert not bar._inline_input_rect.isEmpty()
        assert not bar._stop_btn_rect.isEmpty()
        assert not bar._menu_btn_rect.isEmpty()
        assert not bar._close_btn_rect.isEmpty()

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)
        assert bar.toggle_quick_composer() is True
        assert bar.composer.isVisible() is True

        # Hover over draggable handle area in pill -> OpenHandCursor
        drag_pill_local = QPointF(bar._wave_rect.right() + 8.0, bar._pill_rect.center().y())
        bar.mouseMoveEvent(
            _make_mouse_event(
                QEvent.Type.MouseMove,
                drag_pill_local,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.cursor().shape() == Qt.CursorShape.OpenHandCursor

        # Drag from pill BEFORE any paint -> bar moves AND composer follows right beneath
        start_pos = QPoint(bar.pos())
        start_comp = QPoint(bar.composer.pos())
        start_g = QPointF(float(start_pos.x()) + drag_pill_local.x(), float(start_pos.y()) + drag_pill_local.y())
        end_g = QPointF(start_g.x() + 110.0, start_g.y() + 46.0)

        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, drag_pill_local, start_g))
        assert bar.cursor().shape() == Qt.CursorShape.ClosedHandCursor
        bar.mouseMoveEvent(_make_mouse_event(QEvent.Type.MouseMove, drag_pill_local, end_g))
        bar.mouseReleaseEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                drag_pill_local,
                end_g,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.cursor().shape() == Qt.CursorShape.OpenHandCursor
        assert bar.pos() != start_pos
        assert bar.custom_position == (bar.pos().x(), bar.pos().y())
        assert bar.composer.pos() != start_comp
        assert bar.composer.y() == bar.y() + bar.height() + 8

        dragged_y = bar.y()

        # Transition compact -> expanded on demand preserves custom vertical anchor and updates card rects without paint
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta en tarjeta blanca compacta.", "streaming": False},
        )
        bar.process_pending_events(now=2.0)
        assert bar.show_reply_card_now(now=2.1) is True
        assert bar.y() == dragged_y
        assert not bar._card_rect.isEmpty()
        assert not bar._card_header_rect.isEmpty()
        assert not bar._card_dismiss_rect.isEmpty()

        # Drag from the detached card's top eyebrow header -> bar & composer both move
        hdr_local = bar._card_header_rect.center()
        pos_before_hdr = QPoint(bar.pos())
        comp_before_hdr = QPoint(bar.composer.pos())
        hdr_start_g = QPointF(float(pos_before_hdr.x()) + hdr_local.x(), float(pos_before_hdr.y()) + hdr_local.y())
        hdr_end_g = QPointF(hdr_start_g.x() - 60.0, hdr_start_g.y() + 34.0)

        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, hdr_local, hdr_start_g))
        assert bar.cursor().shape() == Qt.CursorShape.ClosedHandCursor
        bar.mouseMoveEvent(_make_mouse_event(QEvent.Type.MouseMove, hdr_local, hdr_end_g))
        bar.mouseReleaseEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                hdr_local,
                hdr_end_g,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.pos() != pos_before_hdr
        assert bar.composer.pos() != comp_before_hdr
        assert bar.composer.y() == bar.y() + bar.height() + 8

        # Collapse expanded -> compact preserves new custom vertical anchor
        anchor_y = bar.y()
        rt.event_bus.publish("agent.skydive_bar", {"action": "clear"})
        bar.process_pending_events(now=3.0)
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar.y() == anchor_y
    finally:
        bar.close()
        rt.shutdown()


def test_skydive_card_dismiss_button_collapses_reply_without_closing_bar(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v91_dismiss"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Puedes cerrar solo esta tarjeta con la ×.", "streaming": False},
        )
        bar.process_pending_events(now=5.0)
        assert bar.show_reply_card_now(now=5.1) is True
        assert bar.is_active is True
        assert bar.reply_text != ""
        assert not bar._card_dismiss_rect.isEmpty()
        assert bar._hit_test_button(bar._card_dismiss_rect.center()) == "card_dismiss"

        bar.mousePressEvent(
            _make_mouse_event(QEvent.Type.MouseButtonPress, bar._card_dismiss_rect.center())
        )
        assert bar.is_active is True
        assert bar.reply_text == ""
        assert bar.status_text == "Escuchando"
        assert bar.height() == bar.COMPACT_HEIGHT
        assert bar._card_rect.isEmpty()
        assert bar._card_dismiss_rect.isEmpty()
    finally:
        bar.close()
        rt.shutdown()


def test_guidance_overlay_tight_elliptical_banner_vs_icon_circle_and_white_callout() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    overlay = ScreenGuidanceOverlayWidget(SimpleNamespace(event_bus=None))
    try:
        # 1. Wide 864x86 banner MUST become a tight horizontal oval, NEVER an 864x864 giant circle
        banner_rect = overlay._compute_target_rect("circle", 640.0, 220.0, 864.0, 86.0, pulse=0.0)
        assert 400.0 <= banner_rect.width() <= 442.0
        assert 76.0 <= banner_rect.height() <= 90.0
        assert banner_rect.width() / banner_rect.height() > 4.0

        # 2. Medium wide button (200x36) hugs exact width & height closely
        btn_rect = overlay._compute_target_rect("circle", 500.0, 360.0, 200.0, 36.0, pulse=0.0)
        assert 198.0 <= btn_rect.width() <= 216.0
        assert 36.0 <= btn_rect.height() <= 46.0

        # 3. Small 36x36 icon becomes a tight exact circle
        icon_rect = overlay._compute_target_rect("circle", 920.0, 480.0, 36.0, 36.0, pulse=0.0)
        assert 34.0 <= icon_rect.width() <= 42.0
        assert icon_rect.width() == pytest.approx(icon_rect.height(), abs=0.5)

        # 4. Elliptical loop path respects separate rx and ry radii
        oval_path = overlay._build_hand_drawn_loop_path(
            QPointF(640.0, 220.0),
            banner_rect.width() / 2.0,
            ry=banner_rect.height() / 2.0,
            progress=1.0,
            seed=7,
        )
        oval_br = oval_path.boundingRect()
        assert oval_br.height() < 120.0
        assert oval_br.width() > oval_br.height() * 3.5

        icon_path = overlay._build_hand_drawn_loop_path(
            QPointF(920.0, 480.0),
            icon_rect.width() / 2.0,
            ry=icon_rect.height() / 2.0,
            progress=1.0,
            seed=11,
        )
        icon_br = icon_path.boundingRect()
        assert icon_br.width() < 56.0
        assert icon_br.height() < 56.0

        # 5. Render wide banner + icon + box onto 1280x720 and verify tight vertical ink & white pill
        overlay.show_annotations(
            [
                {
                    "kind": "circle",
                    "x": 540,
                    "y": 190,
                    "width": 864,
                    "height": 86,
                    "label": "Encabezado principal",
                    "color": "#38bdf8",
                    "step_number": 1,
                },
                {
                    "kind": "circle",
                    "x": 920,
                    "y": 480,
                    "width": 36,
                    "height": 36,
                    "label": "Icono exacto",
                    "color": "#f43f5e",
                    "step_number": 2,
                },
                {
                    "kind": "box",
                    "x": 360,
                    "y": 500,
                    "width": 160,
                    "height": 48,
                    "label": "Caja ligera",
                    "color": "#22c55e",
                    "step_number": 3,
                },
            ],
            ttl_seconds=12.0,
        )
        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        overlay.render_annotations(painter, 1280.0, 720.0, dpr=1.0, phase=0.5, draw_progress=1.0)
        painter.end()
        img = pm.toImage()

        # No giant-circle ink leaking far below the 864x86 banner (e.g., at y=340 under x=540)
        assert img.pixelColor(540, 340).alpha() == 0
        # Connector arrow stops cleanly outside the wide oval and never pierces the banner center
        assert img.pixelColor(540, 190).alpha() == 0

        # Box interior keeps ultra-light tint (alpha <= 12, zero heavy shading)
        assert img.pixelColor(360, 500).alpha() <= 12

        # Compact frosted white callout pill for the icon has luminance > 215 and width <= 210
        pill_rect = overlay._measure_pill_rect(
            overlay._annotations[1],
            icon_rect,
            view_w=1280.0,
            view_h=720.0,
            multi_step=True,
        )
        assert pill_rect is not None
        assert pill_rect.width() <= 210.0
        pill_lum = _median_surface_luminance(
            img,
            int(pill_rect.left() + 28),
            int(pill_rect.top() + 5),
            int(pill_rect.right() - 8),
            int(pill_rect.bottom() - 5),
        )
        assert pill_lum > 215.0
    finally:
        overlay.close()
