from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import jarvis.tools.visual_agent as visual_agent_mod
from jarvis.app import build_runtime
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v89") -> Path:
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


def test_detached_card_has_transparent_8px_gap_below_capsule(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v89_gap"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        rt.event_bus.publish(
            "agent.skydive_bar",
            {
                "action": "text",
                "text": "Abrí la carpeta de Descargas y ordené los archivos por fecha.",
                "streaming": True,
                "show_card": True,
            },
        )
        bar.process_pending_events(now=10.0)

        pm = QPixmap(580, 140)
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        bar.render_bar(painter, 580, 140, phase=0.8)
        painter.end()

        img = pm.toImage()
        # Top capsule is opaque at y=22
        assert img.pixelColor(290, 22).alpha() > 160
        # Exact 8px transparent gap between capsule bottom (43) and card top (51)
        assert bar._card_rect.top() - bar._pill_rect.bottom() == pytest.approx(8.0)
        for sample_x in (140, 220, 290, 360, 440):
            assert img.pixelColor(sample_x, 47).alpha() == 0, f"Expected transparent gap at x={sample_x}, y=47"
        # Detached response card is opaque below the gap
        assert img.pixelColor(290, 62).alpha() > 160
        assert img.pixelColor(290, 96).alpha() > 160
    finally:
        bar.close()
        rt.shutdown()


def test_waveform_reacts_to_mic_level_and_state_colors(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v89_wave"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)

        rt.voice.gate.level = 0.0
        quiet_bars = bar.waveform_bar_heights(phase=0.6)
        assert len(quiet_bars) == 7
        assert bar._waveform_color().name().lower() == "#f8fafc"

        rt.voice.gate.level = 0.85
        loud_bars = bar.waveform_bar_heights(phase=0.6)
        assert len(loud_bars) == 7
        assert sum(loud_bars) > sum(quiet_bars) + 25.0
        assert loud_bars[3] > quiet_bars[3] + 5.0

        # Thinking -> indigo (#a5b4fc)
        rt.event_bus.publish("agent.thinking", {"active": True})
        bar.process_pending_events(now=2.0)
        assert bar._waveform_color().name().lower() == "#a5b4fc"

        # Writing -> emerald (#34d399)
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Listo.", "streaming": True})
        bar.process_pending_events(now=3.0)
        assert bar._waveform_color().name().lower() == "#34d399"

        # Stopped -> soft coral (#f87171) and flat calm bars
        rt.event_bus.publish("agent.safety_stop", {"source": "test"})
        bar.process_pending_events(now=4.0)
        assert bar._waveform_color().name().lower() == "#f87171"
        stopped_bars = bar.waveform_bar_heights(phase=1.2)
        assert len(stopped_bars) == 7
        assert max(stopped_bars) <= 4.0
    finally:
        bar.close()
        rt.shutdown()


def test_user_transcript_does_not_expand_card_when_reply_empty(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v89_user"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=5.0)
        compact_w, compact_h = bar._compute_layout()
        assert compact_h == bar.COMPACT_HEIGHT

        # Speech transcript arrives while NOVA has not replied yet
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "user", "text": "Oye NOVA, ¿cuánto espacio queda en el disco?"},
        )
        bar.process_pending_events(now=6.0)
        assert bar.user_text == "Oye NOVA, ¿cuánto espacio queda en el disco?"
        assert bar.reply_text == ""
        assert bar._compute_layout() == (compact_w, bar.COMPACT_HEIGHT)

        # Render onto tall canvas: ONLY capsule is drawn; area below y=45 stays 100% transparent
        pm = QPixmap(580, 140)
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        bar.render_bar(painter, 580, 140, phase=0.4)
        painter.end()
        img = pm.toImage()
        assert bar._card_rect.isEmpty()
        assert img.pixelColor(290, 22).alpha() > 160
        assert img.pixelColor(290, 72).alpha() == 0
        assert img.pixelColor(290, 100).alpha() == 0
    finally:
        bar.close()
        rt.shutdown()


def test_capsule_controls_stop_exit_close_and_drag_position(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v89_ctrl"), offline=True)
    exit_calls: list[str] = []
    stop_events: list[dict[str, Any]] = []
    visual_stop_calls: list[Any] = []

    sub_id = rt.event_bus.subscribe("agent.safety_stop", lambda _t, p: stop_events.append(dict(p)))
    monkeypatch.setattr(
        visual_agent_mod,
        "trigger_visual_safety_stop",
        lambda event_bus=None: visual_stop_calls.append(event_bus),
    )

    bar = SkydiveFloatingBarWidget(rt, on_exit_silent=lambda: exit_calls.append("exit"))
    try:
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)

        # Render once to populate exact button hitboxes
        pm = QPixmap(bar.width(), bar.height())
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        bar.render_bar(painter, float(bar.width()), float(bar.height()), phase=0.2)
        painter.end()

        assert not bar._stop_btn_rect.isEmpty()
        assert not bar._menu_btn_rect.isEmpty()
        assert not bar._close_btn_rect.isEmpty()

        # 1. Click ■ Stop button -> publishes agent.safety_stop & trips visual safety stop
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._stop_btn_rect.center()))
        assert len(stop_events) >= 1
        assert len(visual_stop_calls) == 1
        assert "Detenido" in bar.status_text

        # 2. Exit silent callback via clean programmatic/menu action
        bar._trigger_exit_silent_action()
        assert exit_calls == ["exit"]

        # 3. Drag the capsule pill handle -> updates custom position and preserves it on expand
        # A late reply cannot resurrect a stopped session. Resume explicitly
        # before the independent drag and manual reply-history assertions.
        rt.event_bus.publish("agent.skydive_bar", {"action": "text", "text": "Tardía"})
        bar.process_pending_events(now=1.5)
        assert bar.last_reply_text != "Tardía"
        bar._toggle_pause_task_action()
        bar.process_pending_events(now=1.6)
        start_pos = QPoint(bar.pos())
        drag_local = QPointF(bar._wave_rect.right() + 8.0, bar._pill_rect.center().y())
        start_global = QPointF(float(start_pos.x()) + drag_local.x(), float(start_pos.y()) + drag_local.y())
        end_global = QPointF(start_global.x() + 90.0, start_global.y() + 28.0)

        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, drag_local, start_global))
        bar.mouseMoveEvent(_make_mouse_event(QEvent.Type.MouseMove, drag_local, end_global))
        bar.mouseReleaseEvent(
            _make_mouse_event(
                QEvent.Type.MouseButtonRelease,
                drag_local,
                end_global,
                buttons=Qt.MouseButton.NoButton,
            )
        )
        assert bar.custom_position is not None
        dragged_x, dragged_y = bar.custom_position
        assert dragged_x != start_pos.x() or dragged_y != start_pos.y()

        # Expanding for an on-demand reply preserves the custom vertical anchor
        rt.event_bus.publish(
            "agent.skydive_bar",
            {"action": "text", "text": "Respuesta en tarjeta flotante separada.", "streaming": False},
        )
        bar.process_pending_events(now=2.0)
        assert bar.show_reply_card_now(now=2.1) is True
        assert bar.pos().y() == dragged_y

        # 4. Click ✕ Close button -> hides/deactivates bar cleanly
        pm2 = QPixmap(bar.width(), bar.height())
        pm2.fill(QColor(0, 0, 0, 0))
        painter2 = QPainter(pm2)
        bar.render_bar(painter2, float(bar.width()), float(bar.height()), phase=0.2)
        painter2.end()
        bar.mousePressEvent(_make_mouse_event(QEvent.Type.MouseButtonPress, bar._close_btn_rect.center()))
        assert bar.is_active is False
    finally:
        rt.event_bus.unsubscribe(sub_id)
        bar.close()
        rt.shutdown()


def test_exit_button_fallback_calls_voice_subsystem_when_no_callback() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    calls: list[tuple[bool, Any, str]] = []
    fake_voice = SimpleNamespace(
        gate=SimpleNamespace(level=0.3),
        set_skydive_silent_mode=lambda enabled, event_bus=None, source="": calls.append((enabled, event_bus, source)),
    )
    fake_rt = SimpleNamespace(voice=fake_voice, event_bus=None)
    bar = SkydiveFloatingBarWidget(fake_rt)
    try:
        pm = QPixmap(bar.width(), bar.height())
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        bar.render_bar(p, float(bar.width()), float(bar.height()), phase=0.5)
        p.end()

        bar._trigger_exit_silent_action()
        assert calls == [(False, None, "bar_click")]
    finally:
        bar.close()
