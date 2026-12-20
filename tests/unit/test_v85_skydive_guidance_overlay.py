from __future__ import annotations

import math
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QGuiApplication, QKeyEvent, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from jarvis.app import build_runtime
from jarvis.core.state import BoundedEventBus
from jarvis.ui.desktop import JarvisMainWindow
from jarvis.ui.guidance_overlay import (
    DoubleEscapeStopDetector,
    ScreenGuidanceOverlayWidget,
)


def _isolated_repo(tmp_path: Path, name: str = "jarvis_v85_overlay") -> Path:
    repo_src = Path(__file__).resolve().parents[2]
    tmp_repo = tmp_path / name
    tmp_repo.mkdir(parents=True, exist_ok=True)
    shutil.copytree(repo_src / "configs", tmp_repo / "configs")
    return tmp_repo


class _FakeScreen:
    def __init__(self, dpr: float) -> None:
        self._dpr = dpr

    def devicePixelRatio(self) -> float:  # noqa: N802 - Qt API
        return self._dpr

    def geometry(self):
        return QGuiApplication.primaryScreen().geometry() if QGuiApplication.primaryScreen() else None


class _MockRuntime:
    def __init__(self, bus: BoundedEventBus) -> None:
        self.event_bus = bus


def test_double_escape_stop_detector_window_triple_and_clock_safety() -> None:
    det = DoubleEscapeStopDetector(window_s=0.45)

    # First press arms; second within window triggers; third does NOT triple-fire.
    assert det.record_escape(now=1.00) is False
    assert det.record_escape(now=1.30) is True
    assert det.record_escape(now=1.40) is False
    assert det.record_escape(now=1.70) is True

    # Outside window resets baseline instead of firing.
    assert det.record_escape(now=5.00) is False
    assert det.record_escape(now=5.60) is False
    assert det.record_escape(now=5.95) is True

    # Non-monotonic backwards jump resets safely without false trigger.
    assert det.record_escape(now=10.00) is False
    assert det.record_escape(now=9.80) is False
    assert det.record_escape(now=10.10) is True

    # Non-finite values are safely ignored.
    assert det.record_escape(now=float("nan")) is False
    assert det.record_escape(now=float("inf")) is False

    # handle_escape_key publishes agent.safety_stop only when triggered.
    bus = BoundedEventBus()
    received: list[tuple[str, dict[str, Any]]] = []
    sub_id = bus.subscribe("agent.safety_stop", lambda t, p: received.append((t, p)))
    try:
        assert det.handle_escape_key(event_bus=bus, now=20.00) is False
        assert received == []
        assert det.handle_escape_key(event_bus=bus, now=20.25) is True
        assert received == [("agent.safety_stop", {"source": "double_escape"})]
    finally:
        bus.unsubscribe(sub_id)


def test_guidance_overlay_flags_dpi_events_expiration_and_idempotent_close(monkeypatch) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    overlay = ScreenGuidanceOverlayWidget(_MockRuntime(bus))
    try:
        # Click-through, frameless, non-activating, non-focus window contract
        flags = overlay.windowFlags()
        for expected in (
            Qt.WindowType.FramelessWindowHint,
            Qt.WindowType.Tool,
            Qt.WindowType.WindowStaysOnTopHint,
            Qt.WindowType.WindowTransparentForInput,
            Qt.WindowType.WindowDoesNotAcceptFocus,
            Qt.WindowType.NoDropShadowWindowHint,
        ):
            assert bool(flags & expected) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) is True
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating) is True
        assert overlay.focusPolicy() == Qt.FocusPolicy.NoFocus

        # Zero active timer while hidden; ~60ms timer starts on showEvent and stops on hideEvent
        assert overlay.TICK_MS == 60
        assert overlay.isVisible() is False
        assert overlay._timer.isActive() is False

        overlay.show()
        assert overlay._timer.isActive() is True
        overlay.hide()
        assert overlay._timer.isActive() is False

        # DPI 1.5x scaling and invalid DPR clamping
        real_primary = QGuiApplication.primaryScreen
        monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: _FakeScreen(1.5)))
        assert overlay.physical_to_logical(900, 450, 300, 90) == (600.0, 300.0, 200.0, 60.0)
        monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: _FakeScreen(0.5)))
        assert overlay.physical_to_logical(900, 450, 300, 90) == (900.0, 450.0, 300.0, 90.0)
        monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(lambda: _FakeScreen(float("nan"))))
        assert overlay._get_dpr() == 1.0
        monkeypatch.setattr(QGuiApplication, "primaryScreen", staticmethod(real_primary))

        # Thread-safe delivery via event bus from a background thread (including px/py + NaN skip)
        def _publish_from_worker() -> None:
            bus.publish(
                "agent.guidance",
                {
                    "action": "show",
                    "goal": "Abrir configuración",
                    "ttl_seconds": 12.0,
                    "annotations": [
                        {"kind": "circle", "x": float("nan"), "y": 100, "label": "Inválida"},
                        {
                            "kind": "box",
                            "px": 420,
                            "py": 260,
                            "width": 180,
                            "height": 64,
                            "label": "Botón Exportar",
                            "note": "Haz clic aquí para descargar el informe en PDF.",
                            "step_number": 1,
                        },
                        {
                            "kind": "arrow",
                            "x": 640,
                            "y": 390,
                            "label": "Confirmar envío",
                            "note": "Verifica el destinatario antes de pulsar.",
                            "step_number": 2,
                            "color": "#34d399",
                        },
                    ],
                },
            )

        t = threading.Thread(target=_publish_from_worker)
        t.start()
        t.join(timeout=2.0)
        app.processEvents()

        assert overlay.isVisible() is True
        assert overlay._timer.isActive() is True
        assert len(overlay._annotations) == 2
        assert overlay._annotations[0]["kind"] == "box"
        assert overlay._annotations[0]["x"] == 420.0
        assert overlay._annotations[1]["kind"] == "arrow"
        assert overlay._annotations[1]["color"] == "#34d399"

        # Clear hides immediately and stops timer
        bus.publish("agent.guidance", {"action": "clear"})
        app.processEvents()
        assert overlay.isVisible() is False
        assert overlay._timer.isActive() is False
        assert overlay._annotations == []

        # Safety stop event clears and hides immediately
        bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [{"kind": "note", "x": 300, "y": 220, "label": "Nota", "note": "Paso guía"}],
            },
        )
        app.processEvents()
        assert overlay.isVisible() is True
        bus.publish("agent.safety_stop", {"source": "test"})
        app.processEvents()
        assert overlay.isVisible() is False
        assert overlay._timer.isActive() is False
        assert overlay._annotations == []

        # Auto-expiration via ttl_seconds hides overlay with zero active timer
        overlay.show_annotations(
            [{"kind": "circle", "x": 200, "y": 200, "label": "Temporal", "note": "Expira pronto"}],
            ttl_seconds=0.2,
            now=100.0,
        )
        assert overlay.isVisible() is True
        assert overlay.prune_expired(now=100.1) is False
        assert overlay.isVisible() is True
        assert overlay.prune_expired(now=100.3) is True
        assert overlay.isVisible() is False
        assert overlay._timer.isActive() is False
        assert overlay._annotations == []

        # Empty/invalid show payload never leaves overlay stuck open
        overlay.show_annotations([{"kind": "circle", "x": float("nan"), "y": 10.0}])
        assert overlay.isVisible() is False
        assert overlay._timer.isActive() is False

        # Double-close is idempotent and unsubscribes both channels
        overlay.close()
        overlay.close()
        app.processEvents()
        assert overlay._guidance_sub_id is None
        assert overlay._stop_sub_id is None
        assert overlay._timer.isActive() is False
        assert math.isfinite(overlay._phase)
    finally:
        overlay.close()


def test_guidance_overlay_renders_skydive_elements_to_pixmap() -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    _app = QApplication.instance() or QApplication([])
    bus = BoundedEventBus()
    overlay = ScreenGuidanceOverlayWidget(_MockRuntime(bus))
    try:
        overlay.show_annotations(
            [
                {
                    "kind": "box",
                    "x": 380,
                    "y": 240,
                    "width": 200,
                    "height": 68,
                    "label": "Guardar proyecto",
                    "note": "Pulsa aquí para confirmar los cambios de tu flujo.",
                    "step_number": 1,
                    "color": "#38bdf8",
                },
                {
                    "kind": "circle",
                    "x": 820,
                    "y": 420,
                    "width": 64,
                    "height": 64,
                    "label": "Vista previa",
                    "note": "Revisa el resultado antes de compartir.",
                    "step_number": 2,
                    "color": "#34d399",
                },
                {
                    "kind": "arrow",
                    "x": 280,
                    "y": 540,
                    "label": "Siguiente paso",
                    "note": "Avanza al resumen final.",
                    "step_number": 3,
                },
                {
                    "kind": "note",
                    "x": 920,
                    "y": 180,
                    "label": "Atajo útil",
                    "note": "También puedes pedir «hazlo por mí».",
                    "step_number": 4,
                },
            ],
            ttl_seconds=12.0,
        )
        pm = QPixmap(1280, 720)
        pm.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pm)
        overlay.render_annotations(painter, 1280, 720, dpr=1.0, phase=0.8)
        painter.end()

        assert not pm.isNull()
        img = pm.toImage()
        opaque_pixels = 0
        cyan_pixels = 0
        for y in range(0, img.height(), 8):
            for x in range(0, img.width(), 8):
                c = img.pixelColor(x, y)
                if c.alpha() > 160:
                    opaque_pixels += 1
                    if c.blue() > 200 and c.green() > 140:
                        cyan_pixels += 1
        assert opaque_pixels > 400
        assert cyan_pixels > 25
    finally:
        overlay.close()


def test_main_window_integrates_guidance_overlay_and_double_escape_stop(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance() or QApplication([])
    rt = build_runtime(_isolated_repo(tmp_path, "v85_win"), offline=True)
    stop_events: list[dict[str, Any]] = []
    sub_id = rt.event_bus.subscribe("agent.safety_stop", lambda _t, p: stop_events.append(dict(p)))
    win = JarvisMainWindow(rt)
    try:
        # Exact 8 root tabs preserved
        assert win.tabs.count() == 8
        assert isinstance(win.guidance_overlay, ScreenGuidanceOverlayWidget)
        assert isinstance(win._esc_stop_detector, DoubleEscapeStopDetector)
        assert win.guidance_overlay._timer.isActive() is False

        # Show active guidance before testing Escape stop
        rt.event_bus.publish(
            "agent.guidance",
            {
                "action": "show",
                "annotations": [
                    {
                        "kind": "circle",
                        "x": 500,
                        "y": 300,
                        "label": "Menú de opciones",
                        "note": "Haz clic aquí para continuar.",
                        "step_number": 1,
                    }
                ],
            },
        )
        app.processEvents()
        assert win.guidance_overlay.isVisible() is True

        # Single Escape must NOT stop
        ev_single = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        win.keyPressEvent(ev_single)
        app.processEvents()
        assert stop_events == []
        assert "[STOP]" not in win.chat_log.toPlainText()
        assert win.guidance_overlay.isVisible() is True

        # Auto-repeat Escape must NOT trigger stop
        ev_rep = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier, "", True)
        win.keyPressEvent(ev_rep)
        app.processEvents()
        assert stop_events == []

        # Second Escape within window (bubbled from child prompt_input) triggers stop + clears overlay
        ev_second = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(win.prompt_input, ev_second)
        app.processEvents()

        assert stop_events == [{"source": "double_escape"}]
        assert "[STOP]" in win.chat_log.toPlainText()
        assert win.guidance_overlay.isVisible() is False
        assert win.guidance_overlay._timer.isActive() is False

        # Close releases guidance overlay cleanly and idempotently
        win.close()
        win.close()
        app.processEvents()
        assert win.guidance_overlay._guidance_sub_id is None
        assert win.guidance_overlay._stop_sub_id is None
        assert win.guidance_overlay._timer.isActive() is False
    finally:
        rt.event_bus.unsubscribe(sub_id)
        win.close()
        app.processEvents()
        rt.shutdown()
