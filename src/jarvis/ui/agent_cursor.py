from __future__ import annotations

import math
import queue
import time
from typing import Any

from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

_STATE_COLORS = {
    "move": "#38bdf8",
    "click": "#fbbf24",
    "double_click": "#fbbf24",
    "right_click": "#f59e0b",
    "type_text": "#38bdf8",
    "thinking": "#a5b4fc",
    "waiting_user": "#34d399",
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
    ACTIVE_TICK_MS = 25
    IDLE_TICK_MS = 150
    AUTO_HIDE_IDLE_S = 4.5

    _wake_signal = Signal()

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
        self._closed = False
        self._cur_interval_ms = self.ACTIVE_TICK_MS

        self.setWindowTitle("NOVA — Cursor Visual")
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

        self._wake_signal.connect(self._on_wake, Qt.ConnectionType.QueuedConnection)
        self._sub_id: str | None = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._sub_id = bus.subscribe("agent.cursor", self._on_cursor_event)
        self._timer = QTimer(self)
        self._timer.setInterval(self._cur_interval_ms)
        self._timer.timeout.connect(self._tick)

    def _on_cursor_event(self, _topic: str, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        self._q.put(dict(payload) if isinstance(payload, dict) else {})
        try:
            self._wake_signal.emit()
        except RuntimeError:
            pass

    def _on_wake(self) -> None:
        if not self._closed:
            self.process_pending_events()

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
                    try:
                        tx = float(ev["x"])
                        ty = float(ev["y"])
                        if math.isfinite(tx) and math.isfinite(ty):
                            self._target_x = tx
                            self._target_y = ty
                            if math.hypot(self._target_x - self._cur_x, self._target_y - self._cur_y) > 900.0:
                                self._cur_x, self._cur_y = self._target_x, self._target_y
                    except (TypeError, ValueError):
                        pass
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
            if self._cur_interval_ms != self.ACTIVE_TICK_MS:
                self._cur_interval_ms = self.ACTIVE_TICK_MS
                self._timer.setInterval(self.ACTIVE_TICK_MS)
            if self.isVisible():
                self.update()

    def _sync_window_pos(self) -> None:
        screen = QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
        if not math.isfinite(dpr) or dpr < 1.0:
            dpr = 1.0
        lx = self._cur_x / dpr
        ly = self._cur_y / dpr
        self.move(int(round(lx - self.HOTSPOT_X)), int(round(ly - self.HOTSPOT_Y)))

    def showEvent(self, event) -> None:  # noqa: N802 - API de Qt
        if not self._closed and not self._timer.isActive():
            self._cur_interval_ms = self.ACTIVE_TICK_MS
            self._timer.start(self._cur_interval_ms)
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - API de Qt
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.2) % (math.tau * 100.0)
        self.process_pending_events()
        if self._manually_hidden or not self.isVisible():
            self._timer.stop()
            return

        now = time.monotonic()
        dx = self._target_x - self._cur_x
        dy = self._target_y - self._cur_y
        moving = abs(dx) > 0.5 or abs(dy) > 0.5
        waiting_pulse = self._state == "waiting_user" and (now - self._last_active_ts) <= (self.AUTO_HIDE_IDLE_S * 2.0)
        animating = moving or (now < self._ripple_until) or (self._state == "thinking") or waiting_pulse

        if not animating and (now - self._last_active_ts) > self.AUTO_HIDE_IDLE_S:
            self._state = "idle"
            self.hide()
            return

        target_ms = self.ACTIVE_TICK_MS if animating else self.IDLE_TICK_MS
        if target_ms != self._cur_interval_ms:
            self._cur_interval_ms = target_ms
            self._timer.setInterval(target_ms)

        if moving:
            self._cur_x += dx * 0.42
            self._cur_y += dy * 0.42
            self._sync_window_pos()
        if animating:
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
        elif self._state == "waiting_user":
            rad = 10.0 + 4.0 * abs(math.sin(self._phase * 0.8))
            ring = QColor("#34d399")
            ring.setAlpha(185)
            p.setPen(QPen(ring, 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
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
        caption = f"◈ NOVA • {self._label}" if self._label else "◈ NOVA"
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
        self._closed = True
        self._timer.stop()
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and self._sub_id is not None:
            try:
                bus.unsubscribe(self._sub_id)
            except Exception:
                pass
            self._sub_id = None
        super().closeEvent(event)
