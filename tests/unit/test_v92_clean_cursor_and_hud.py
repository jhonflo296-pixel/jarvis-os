from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.ui.agent_cursor import JarvisAgentCursorWidget
from jarvis.ui.skydive_bar import SkydiveFloatingBarWidget


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v92") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


def _luminance(col: QColor) -> float:
    return 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()


def _max_alpha_in_rect(img: QImage, x0: int, y0: int, x1: int, y1: int) -> int:
    peak = 0
    for y in range(max(0, y0), min(img.height(), y1)):
        for x in range(max(0, x0), min(img.width(), x1)):
            a = img.pixelColor(x, y).alpha()
            if a > peak:
                peak = a
    return peak


def test_agent_cursor_default_clean_pointer_has_zero_label_pill_pixels(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v92_clean_cursor"), offline=True)
    cur = JarvisAgentCursorWidget(rt)
    try:
        # Default compact contract: 56x56, pill disabled, non-activating & click-through
        assert cur.show_label_pill is False
        assert cur._show_label_pill is False
        assert (cur.width(), cur.height()) == (56, 56)
        assert (cur.HOTSPOT_X, cur.HOTSPOT_Y) == (18, 18)
        assert bool(cur.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        assert bool(cur.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        assert cur.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert cur.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        # Publish noisy step labels across move, click, and thinking states
        for state, lbl in (
            ("move", "Paso 1/12: evaluando"),
            ("click", "Paso 2/12: clic en Enviar"),
            ("thinking", "Paso 3/12: Abriendo https://dash.cloudflare.com"),
            ("waiting_user", "Paso 4/12: esperando usuario"),
        ):
            rt.event_bus.publish(
                "agent.cursor",
                {"state": state, "x": 640, "y": 360, "label": lbl},
            )
            cur.process_pending_events()
            assert cur._state == state
            assert cur._label == lbl[:44]
            assert (cur.width(), cur.height()) == (56, 56)

            # 1. Native widget render onto its 56x56 surface
            pm_compact = QPixmap(cur.size())
            pm_compact.fill(QColor(0, 0, 0, 0))
            cur.render(pm_compact)
            img_compact = pm_compact.toImage()

            # Pointer body near hotspot (23, 27) MUST be visibly painted
            assert img_compact.pixelColor(23, 27).alpha() > 180
            # Pill zone inside compact widget (x>=38, y>=36) MUST remain 100% transparent
            assert _max_alpha_in_rect(img_compact, 38, 36, 56, 56) == 0

            # 2. Direct render onto wide 260x76 surface proves ZERO pill box pixels anywhere
            pm_wide = QPixmap(260, 76)
            pm_wide.fill(QColor(0, 0, 0, 0))
            p = QPainter(pm_wide)
            cur.render_cursor(p, now=time.monotonic() if state == "click" else cur._ripple_until + 1.0)
            p.end()
            img_wide = pm_wide.toImage()
            assert _max_alpha_in_rect(img_wide, 38, 36, 260, 76) == 0
            assert _max_alpha_in_rect(img_wide, 56, 0, 260, 76) == 0

        # Click ripple stays unclipped within the 56x56 bounds (outer border x=0, y=0 transparent)
        rt.event_bus.publish("agent.cursor", {"state": "click", "x": 640, "y": 360, "label": "Paso 5/12"})
        cur.process_pending_events()
        pm_rip = QPixmap(56, 56)
        pm_rip.fill(QColor(0, 0, 0, 0))
        p_rip = QPainter(pm_rip)
        cur.render_cursor(p_rip, now=cur._ripple_until - 0.15)
        p_rip.end()
        img_rip = pm_rip.toImage()
        # Ripple ring visible to top-left of hotspot while border (x=0, y=0) stays unclipped
        assert _max_alpha_in_rect(img_rip, 3, 3, 15, 15) > 40
        assert _max_alpha_in_rect(img_rip, 0, 0, 1, 56) == 0
        assert _max_alpha_in_rect(img_rip, 0, 0, 56, 1) == 0
        app.processEvents()
    finally:
        cur.close()
        rt.shutdown()


def test_agent_cursor_optional_label_pill_toggle_and_dpi_preserved(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v92_pill_toggle"), offline=True)
    cur = JarvisAgentCursorWidget(rt)
    cur_with_pill = JarvisAgentCursorWidget(rt, show_label_pill=True)
    moved_to: list[tuple[int, int]] = []
    fake_screen = SimpleNamespace(devicePixelRatio=lambda: 1.5)
    try:
        # Optional init kwarg starts in pill mode
        assert cur_with_pill.show_label_pill is True
        assert (cur_with_pill.width(), cur_with_pill.height()) == (260, 76)

        # Compact widget retains exact DPI-scaled hotspot math: (1500,900)/1.5 - (18,18) == (982,582)
        with monkeypatch.context() as mp:
            mp.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: fake_screen))
            mp.setattr(cur, "move", lambda x, y: moved_to.append((int(x), int(y))))
            rt.event_bus.publish(
                "agent.cursor",
                {"state": "move", "x": 1500, "y": 900, "label": "Paso 1/12: evaluando"},
            )
            cur.process_pending_events()
        assert moved_to and moved_to[-1] == (982, 582)
        assert (cur.width(), cur.height()) == (56, 56)

        # Toggle ON -> resizes to 260x76 and paints the dark label pill cleanly
        cur.set_show_label_pill(True)
        assert cur.show_label_pill is True
        assert (cur.width(), cur.height()) == (260, 76)

        pm_on = QPixmap(cur.size())
        pm_on.fill(QColor(0, 0, 0, 0))
        cur.render(pm_on)
        img_on = pm_on.toImage()
        assert img_on.pixelColor(44, 46).alpha() > 180
        assert img_on.pixelColor(110, 46).alpha() > 180

        # Toggle back OFF -> resizes to 56x56 and removes all pill pixels
        cur.set_show_label_pill(False)
        assert cur.show_label_pill is False
        assert (cur.width(), cur.height()) == (56, 56)

        pm_off = QPixmap(260, 76)
        pm_off.fill(QColor(0, 0, 0, 0))
        p_off = QPainter(pm_off)
        cur.render_cursor(p_off)
        p_off.end()
        img_off = pm_off.toImage()
        assert img_off.pixelColor(23, 27).alpha() > 180
        assert _max_alpha_in_rect(img_off, 38, 36, 260, 76) == 0
        app.processEvents()
    finally:
        cur.close()
        cur_with_pill.close()
        rt.shutdown()


def test_skydive_bar_cursor_events_show_clean_actuando_never_step_labels(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v92_skydive_hud"), offline=True)
    bar = SkydiveFloatingBarWidget(rt)
    try:
        assert bool(bar.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        rt.event_bus.publish("agent.skydive_mode", {"enabled": True, "source": "test"})
        bar.process_pending_events(now=1.0)
        assert bar.is_active is True
        assert bar.status_text == "Escuchando"

        # Noisy step labels & raw URLs from agent.cursor MUST collapse to clean "Actuando"
        for st_name, noisy_label in (
            ("thinking", "Paso 1/12: evaluando"),
            ("move", "Abriendo https://dash.cloudflare.com/accounts/xyz"),
            ("click", "Paso 4/12: clic en Guardar cambios"),
            ("type_text", "Escribiendo búsqueda secreta"),
            ("waiting_user", "Paso 7/12: tu turno"),
        ):
            rt.event_bus.publish(
                "agent.cursor",
                {"state": st_name, "x": 500, "y": 300, "label": noisy_label},
            )
            bar.process_pending_events(now=2.0)
            assert bar._state == "acting"
            assert bar.status_text == "Actuando"
            assert "Paso" not in bar.status_text
            assert "http" not in bar.status_text
            assert bar._waveform_color().name().lower() == "#a5b4fc"

        # Render the frosted white Skydive pill in "Actuando" state and verify palette intact
        pm = QPixmap(bar.COMPACT_WIDTH, bar.COMPACT_HEIGHT)
        pm.fill(QColor(0, 0, 0, 0))
        p = QPainter(pm)
        bar.render_bar(p, float(bar.COMPACT_WIDTH), float(bar.COMPACT_HEIGHT), phase=0.9)
        p.end()
        img = pm.toImage()
        pill_sample = img.pixelColor(int(bar._pill_rect.left() + 120), int(bar._pill_rect.top() + 6))
        assert pill_sample.alpha() > 200 and _luminance(pill_sample) > 215.0
        loz_sample = img.pixelColor(int(bar._wave_rect.left() + 4), int(bar._wave_rect.center().y()))
        assert loz_sample.alpha() > 200 and _luminance(loz_sample) < 50.0

        # Cursor returning to idle restores clean "Escuchando"
        rt.event_bus.publish("agent.cursor", {"state": "idle", "label": ""})
        bar.process_pending_events(now=3.0)
        assert bar._state == "listening"
        assert bar.status_text == "Escuchando"

        # Cursor hiding also restores clean "Escuchando"
        rt.event_bus.publish("agent.cursor", {"state": "click", "label": "Paso 2/12"})
        bar.process_pending_events(now=4.0)
        assert bar.status_text == "Actuando"
        rt.event_bus.publish("agent.cursor", {"state": "hide"})
        bar.process_pending_events(now=5.0)
        assert bar._state == "listening"
        assert bar.status_text == "Escuchando"

        # Explicit agent.skydive_bar action="status" continues working unchanged
        rt.event_bus.publish("agent.skydive_bar", {"action": "status", "status": "Conectando"})
        bar.process_pending_events(now=6.0)
        assert bar.status_text == "Conectando"
    finally:
        bar.close()
        rt.shutdown()
