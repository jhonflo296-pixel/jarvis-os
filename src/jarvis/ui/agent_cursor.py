from __future__ import annotations

import math
import queue
import time
from typing import Any

from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

_STATE_COLORS = {
    "move": "#38bdf8",
    "click": "#fbbf24",
    "double_click": "#fbbf24",
    "right_click": "#f59e0b",
    "thinking": "#a5b4fc",
    "idle": "#38bdf8",
}


class JarvisAgentCursorWidget(QWidget):
    """
    Cursor visual holográfico propio de JARVIS siempre encima de pestañas y apps.
    Totalmente click-through (`WA_TransparentForMouseEvents`), nunca roba foco
    ni bloquea el puntero físico del usuario, y se oculta automáticamente al estar inactivo.
    """

    HOTSPOT_X = 18
    HOTSPOT_Y = 18
    TICK_MS = 25
    AUTO_HIDE_IDLE_S = 4.5

    def __init__(self, runtime: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._state = "idle"
        self._label = ""
        self._target_x = 960.0
        self._target_y = 540.0
        self._cur_x = 960.0
        self._cur_y = 540.0
        self._ripple_until = 0.0
        self._last_active_ts = 0.0
        self._phase = 0.0
        self._manually_hidden = False

        self.setWindowTitle("JARVIS — Cursor Visual")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.resize(260, 76)

        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            c = screen.availableGeometry().center()
            self._target_x = self._cur_x = float(c.x())
            self._target_y = self._cur_y = float(c.y())

        self._sub_id = runtime.event_bus.subscribe(
            "agent.cursor",
            lambda _topic, payload: self._q.put(dict(payload) if isinstance(payload, dict) else {}),
        )
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(self.TICK_MS)

    def set_manual_visible(self, visible: bool) -> None:
        self._manually_hidden = not visible
        if not visible:
            self.hide()
        else:
            self._last_active_ts = time.monotonic()
            self._sync_window_pos()
            self.show()

    def process_pending_events(self) -> None:
        now = time.monotonic()
        changed = False
        try:
            while True:
                ev = self._q.get_nowait()
                changed = True
                st = str(ev.get("state") or "move").strip().lower()
                if st == "hide":
                    self._state = "idle"
                    self.hide()
                    continue
                self._state = st
                if ev.get("x") is not None and ev.get("y") is not None:
                    self._target_x = float(ev["x"])
                    self._target_y = float(ev["y"])
                    # Snap faster if far away so pointer tracks tightly
                    if math.hypot(self._target_x - self._cur_x, self._target_y - self._cur_y) > 900.0:
                        self._cur_x, self._cur_y = self._target_x, self._target_y
                if "label" in ev:
                    self._label = str(ev.get("label") or "")[:44]
                if st in ("click", "double_click", "right_click"):
                    self._ripple_until = now + 0.55
                self._last_active_ts = now
                if not self._manually_hidden and not self.isVisible():
                    self._cur_x, self._cur_y = self._target_x, self._target_y
                    self._sync_window_pos()
                    self.show()
        except queue.Empty:
            pass

        if changed:
            self.update()

    def _sync_window_pos(self) -> None:
        self.move(int(round(self._cur_x - self.HOTSPOT_X)), int(round(self._cur_y - self.HOTSPOT_Y)))

    def _tick(self) -> None:
        self._phase += 0.2
        self.process_pending_events()
        if self._manually_hidden or not self.isVisible():
            return

        now = time.monotonic()
        if self._state == "idle" and (now - self._last_active_ts) > self.AUTO_HIDE_IDLE_S:
            self.hide()
            return

        # Smooth interpolation towards target coordinates
        dx = self._target_x - self._cur_x
        dy = self._target_y - self._cur_y
        if abs(dx) > 0.5 or abs(dy) > 0.5:
            self._cur_x += dx * 0.42
            self._cur_y += dy * 0.42
            self._sync_window_pos()
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 - API de Qt
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hx, hy = float(self.HOTSPOT_X), float(self.HOTSPOT_Y)
        col = QColor(_STATE_COLORS.get(self._state, "#38bdf8"))
        now = time.monotonic()

        # Click ripple wave
        if now < self._ripple_until:
            prog = 1.0 - ((self._ripple_until - now) / 0.55)
            rad = 6.0 + prog * 16.0
            ring = QColor("#fbbf24")
            ring.setAlpha(int(220 * (1.0 - prog)))
            p.setPen(QPen(ring, 2.2))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(hx, hy), rad, rad)
        elif self._state == "thinking":
            rad = 9.0 + 3.0 * abs(math.sin(self._phase))
            ring = QColor("#a5b4fc")
            ring.setAlpha(155)
            p.setPen(QPen(ring, 1.8))
            p.drawEllipse(QPointF(hx, hy), rad, rad)

        # Futuristic arrow pointer anchored at (HOTSPOT_X, HOTSPOT_Y)
        path = QPainterPath()
        path.moveTo(hx, hy)
        path.lineTo(hx + 16, hy + 11)
        path.lineTo(hx + 8, hy + 13)
        path.lineTo(hx + 5, hy + 21)
        path.closeSubpath()

        halo = QColor(col)
        halo.setAlpha(85)
        p.setPen(QPen(halo, 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        fill_col = QColor(col)
        fill_col.setAlpha(235)
        p.setPen(QPen(QColor("#0f172a"), 1.3))
        p.setBrush(fill_col)
        p.drawPath(path)

        # Label pill showing active thought or target
        caption = f"◈ JARVIS • {self._label}" if self._label else "◈ JARVIS"
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
        fm = p.fontMetrics()
        tw = min(215, fm.horizontalAdvance(caption) + 14)
        bx, by = int(hx + 18), int(hy + 18)
        bg = QColor("#0f172a")
        bg.setAlpha(215)
        border = QColor(col)
        border.setAlpha(190)
        p.setPen(QPen(border, 1.1))
        p.setBrush(bg)
        p.drawRoundedRect(bx, by, tw, 22, 7.0, 7.0)
        p.setPen(QColor("#f8fafc"))
        p.drawText(bx + 7, by + 15, fm.elidedText(caption, Qt.TextElideMode.ElideRight, tw - 12))
        p.end()

    def closeEvent(self, event) -> None:  # noqa: N802 - API de Qt
        self._timer.stop()
        try:
            self.runtime.event_bus.unsubscribe(self._sub_id)
        except Exception:
            pass
        super().closeEvent(event)
