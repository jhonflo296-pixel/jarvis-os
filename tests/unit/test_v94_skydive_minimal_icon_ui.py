from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QEnterEvent, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget
from jarvis.voice.audio import VoiceSubsystem


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v94") -> Path:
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


def test_voice_subsystem_persists_skydive_minimal_icon_and_publishes_dock_mode(tmp_path: Path) -> None:
    prefs = tmp_path / "voice_preferences.json"
    vs = VoiceSubsystem(language="es", prefs_path=prefs)
    assert vs.skydive_minimal_icon is True
    assert vs.status()["skydive_minimal_icon"] is True

    published: list[tuple[str, dict[str, Any]]] = []

    class _FakeBus:
        def publish(self, topic: str, payload: dict[str, Any]) -> None:
            published.append((topic, dict(payload)))

    bus = _FakeBus()
    assert vs.set_skydive_minimal_icon(False, event_bus=bus) is False
    assert published == [("agent.skydive_bar", {"action": "dock_mode", "minimal": False})]

    saved = json.loads(prefs.read_text(encoding="utf-8"))
    assert saved["skydive_minimal_icon"] is False

    vs2 = VoiceSubsystem(language="es", prefs_path=prefs)
    assert vs2.skydive_minimal_icon is False
    assert vs2.status()["skydive_minimal_icon"] is False

    assert vs2.set_skydive_minimal_icon(True, event_bus=bus) is True
    assert published[-1] == ("agent.skydive_bar", {"action": "dock_mode", "minimal": True})
    vs3 = VoiceSubsystem(language="es", prefs_path=prefs)
    assert vs3.skydive_minimal_icon is True


def test_skydive_widget_default_minimal_dock_false_preserves_legacy_contract(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v94_default"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        assert bar.minimal_dock is False
        assert bar.is_collapsed is False
        assert (bar.width(), bar.height()) == (bar.COMPACT_WIDTH, bar.COMPACT_HEIGHT)
        assert bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
    finally:
        bar.close()
        rt.shutdown()


def test_skydive_minimal_icon_boots_72x40_renders_clean_and_preserves_anchor(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v94_min"), offline=True)
    bar = SkydiveFloatingBarWidget(rt, minimal_dock=True)
    try:
        assert bar.minimal_dock is True
        assert bar.is_collapsed is True
        assert (bar.width(), bar.height()) == (72, 40)
        assert bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)

        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)
        assert bar.is_active is True
        assert bar.is_collapsed is True
        assert (bar.width(), bar.height()) == (72, 40)
        assert bar._mode_btn_rect.isEmpty()
        assert bar._type_btn_rect.isEmpty()
        assert bar._stop_btn_rect.isEmpty()
        assert bar._exit_btn_rect.isEmpty()
        assert bar._close_btn_rect.isEmpty()
        assert bar._card_rect.isEmpty()

        # Render minimal icon offscreen and verify frosted white rim + dark lozenge + green dot
        pm = QPixmap(bar.MINIMAL_ICON_WIDTH, bar.MINIMAL_ICON_HEIGHT)
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        bar.render_bar(p, float(bar.MINIMAL_ICON_WIDTH), float(bar.MINIMAL_ICON_HEIGHT), phase=0.8)
        p.end()
        img = pm.toImage()
        assert _median_surface_luminance(img, 14, 5, 58, 9) > 215.0
        assert _luminance(img.pixelColor(13, 20)) < 50.0  # dark obsidian lozenge
        dot_px = img.pixelColor(60, 20)
        assert dot_px.alpha() > 200 and dot_px.green() > dot_px.red()  # listening emerald dot

        # Drag collapsed icon to custom position without expanding
        start_pos = QPoint(bar.pos())
        local_c = QPointF(36.0, 20.0)
        start_g = QPointF(float(start_pos.x()) + 36.0, float(start_pos.y()) + 20.0)
        end_g = QPointF(start_g.x() + 180.0, start_g.y() + 62.0)
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, local_c, start_g))
        bar.mouseMoveEvent(_make_mouse_event(QEvent.Type.MouseMove, local_c, end_g))
        bar.mouseReleaseEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                local_c,
                end_g,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.is_collapsed is True
        assert (bar.width(), bar.height()) == (72, 40)
        dragged_x, dragged_y = bar.x(), bar.y()
        dragged_cx = dragged_x + (bar.width() // 2)
        assert bar.pos() != start_pos

        # Quick left click (no drag) expands capsule preserving horizontal center and y
        click_g = QPointF(float(dragged_x) + 36.0, float(dragged_y) + 20.0)
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, local_c, click_g))
        bar.mouseReleaseEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                local_c,
                click_g,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.is_collapsed is False
        assert (bar.width(), bar.height()) == (bar.COMPACT_WIDTH, bar.COMPACT_HEIGHT)
        assert bar.y() == dragged_y
        assert bar.x() + (bar.width() // 2) == dragged_cx

        # leaveEvent schedules collapse; expire_collapse_if_needed collapses back to exact dragged (x, y)
        bar.leaveEvent(QEvent(QEvent.Type.Leave))
        assert bar._hover_collapse_deadline > 0.0
        assert bar.expire_collapse_if_needed(now=bar._hover_collapse_deadline - 0.1) is False
        assert bar.expire_collapse_if_needed(now=bar._hover_collapse_deadline + 0.05) is True
        assert bar.is_collapsed is True
        assert (bar.x(), bar.y(), bar.width(), bar.height()) == (dragged_x, dragged_y, 72, 40)

        # Hover (enterEvent / mouseMoveEvent) expands cleanly
        bar.enterEvent(QEnterEvent(local_c, local_c, click_g))
        assert bar.is_collapsed is False
        bar.leaveEvent(QEvent(QEvent.Type.Leave))
        assert bar.expire_collapse_if_needed(now=bar._hover_collapse_deadline + 0.1) is True
        bar.mouseMoveEvent(
            _make_mouse_event(QEvent.Type.MouseMove, local_c, click_g, buttons=Qt.MouseButton.NoButton)
        )
        assert bar.is_collapsed is False

        # _pinned_open blocks auto-collapse
        bar._pinned_open = True
        bar.leaveEvent(QEvent(QEvent.Type.Leave))
        assert bar.expire_collapse_if_needed(now=1e12) is False
        bar._pinned_open = False

        # Collapse, then verify Ctrl+Space quick composer expands and blocks collapse while open
        bar.leaveEvent(QEvent(QEvent.Type.Leave))
        assert bar.expire_collapse_if_needed(now=bar._hover_collapse_deadline + 0.1) is True
        assert bar.is_collapsed is True
        assert bar.toggle_quick_composer() is True
        assert bar.is_collapsed is False
        assert bar.composer.isVisible() is True
        bar._hover_collapse_deadline = 1.0
        assert bar.expire_collapse_if_needed(now=100.0) is False
        assert bar.toggle_quick_composer() is False
        assert bar.composer.isVisible() is False

        # Collapse, then verify action="text" expands and keeps transparent 8px card gap
        assert bar.expire_collapse_if_needed(now=bar._hover_collapse_deadline + 0.1) is True
        assert bar.is_collapsed is True
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta desde icono minimalista.", "streaming": False},
        )
        bar.process_pending_events(now=50.0)
        assert bar.is_collapsed is False
        assert bar.reply_text == "Respuesta desde icono minimalista."
        assert bar._card_rect.top() - bar._pill_rect.bottom() == pytest.approx(8.0)
        assert bar.y() == dragged_y
        bar._hover_collapse_deadline = 1.0
        assert bar.expire_collapse_if_needed(now=200.0) is False

        # Reply expiry returns straight to 72x40 when minimal_dock is active & not hovering
        assert bar.expire_reply_if_needed(now=100.0) is True
        assert bar.is_collapsed is True
        assert (bar.width(), bar.height()) == (72, 40)

        # dock_mode event switches to always-visible capsule and back
        rt.event_bus.publish("agent.skydive_bar", {"action": "dock_mode", "minimal": False})
        bar.process_pending_events(now=110.0)
        assert bar.minimal_dock is False
        assert bar.is_collapsed is False
        assert (bar.width(), bar.height()) == (bar.COMPACT_WIDTH, bar.COMPACT_HEIGHT)

        rt.event_bus.publish("agent.skydive_bar", {"action": "dock_mode", "minimal": True})
        bar.process_pending_events(now=111.0)
        assert bar.minimal_dock is True
        assert bar.is_collapsed is True
        assert (bar.width(), bar.height()) == (72, 40)
    finally:
        bar.close()
        rt.shutdown()


def test_skydive_context_menu_options_and_actions(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v94_menu"), offline=True)
    panel_opened: list[bool] = []
    exit_called: list[bool] = []
    bar = SkydiveFloatingBarWidget(
        rt,
        minimal_dock=True,
        on_open_panel=lambda: panel_opened.append(True),
        on_exit_silent=lambda: exit_called.append(True),
    )
    try:
        rt.voice.set_skydive_silent_mode(True, source="test")
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)

        menu = bar.build_context_menu()
        items = _menu_action_map(menu)
        for expected in (
            "Modo/Actuar",
            "Modo/Guía",
            "Velocidad/Normal",
            "Velocidad/Rápido",
            "Velocidad/Turbo",
            "Silenciar micrófono",
            "Barra siempre visible",
            "Activar voz hablada",
            "Abrir panel completo NOVA",
            "Detener acción (Esc×2 · Ctrl+Shift+X)",
        ):
            assert expected in items, f"Missing menu item: {expected}"

        assert items["Modo/Actuar"].isChecked() is True
        assert items["Velocidad/Turbo"].isChecked() is True

        items["Modo/Guía"].trigger()
        assert rt.voice.skydive_action_mode == "guide"

        items["Velocidad/Normal"].trigger()
        assert rt.voice.skydive_speed == "normal"

        items["Silenciar micrófono"].trigger()
        assert rt.voice.gate.muted is True

        items["Barra siempre visible"].trigger()
        assert rt.voice.skydive_minimal_icon is False
        assert bar.minimal_dock is False
        assert (bar.width(), bar.height()) == (bar.COMPACT_WIDTH, bar.COMPACT_HEIGHT)

        items["Abrir panel completo NOVA"].trigger()
        assert panel_opened == [True]

        items["Activar voz hablada"].trigger()
        assert exit_called == [True]

        items["Detener acción (Esc×2 · Ctrl+Shift+X)"].trigger()
        assert bar.status_text == "Detenido"

        # Menu labels dynamically reflect updated state
        rt.voice.set_skydive_silent_mode(False, source="test")
        menu2 = bar.build_context_menu()
        items2 = _menu_action_map(menu2)
        assert "Activar micrófono" in items2
        assert "Icono mínimo" in items2
        assert "Desactivar voz hablada" in items2
        assert items2["Modo/Guía"].isChecked() is True
        assert items2["Velocidad/Normal"].isChecked() is True

        items2["Desactivar voz hablada"].trigger()
        assert rt.voice.skydive_silent_mode is True
    finally:
        bar.close()
        rt.shutdown()


def test_desktop_window_wires_minimal_dock_and_open_panel_from_prefs(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])

    repo_min = _isolated_repo(tmp_path, "v94_win_min")
    (repo_min / "data").mkdir(parents=True, exist_ok=True)
    (repo_min / "data" / "voice_preferences.json").write_text(
        json.dumps({"skydive_silent_mode": True, "skydive_minimal_icon": True}),
        encoding="utf-8",
    )
    rt_min = build_runtime(repo_min, offline=True)
    win_min = JarvisMainWindow(rt_min)
    try:
        assert win_min.skydive_bar.minimal_dock is True
        assert win_min.skydive_bar.is_collapsed is True
        assert (win_min.skydive_bar.width(), win_min.skydive_bar.height()) == (72, 40)
        assert win_min.skydive_bar._on_open_panel == win_min.restore_from_compact
    finally:
        win_min.close()
        rt_min.shutdown()

    repo_full = _isolated_repo(tmp_path, "v94_win_full")
    (repo_full / "data").mkdir(parents=True, exist_ok=True)
    (repo_full / "data" / "voice_preferences.json").write_text(
        json.dumps({"skydive_silent_mode": True, "skydive_minimal_icon": False}),
        encoding="utf-8",
    )
    rt_full = build_runtime(repo_full, offline=True)
    win_full = JarvisMainWindow(rt_full)
    try:
        assert win_full.skydive_bar.minimal_dock is False
        assert win_full.skydive_bar.is_collapsed is False
        assert (win_full.skydive_bar.width(), win_full.skydive_bar.height()) == (
            win_full.skydive_bar.COMPACT_WIDTH,
            win_full.skydive_bar.COMPACT_HEIGHT,
        )
    finally:
        win_full.close()
        rt_full.shutdown()
