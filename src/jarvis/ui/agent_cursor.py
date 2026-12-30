from __future__ import annotations

import math
import queue
import time
from typing import Any

from PySide6.QtCore import QPointF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen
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
    COMPACT_SIZE = (56, 56)
    PILL_SIZE = (260, 76)
    TICK_MS = 25
    ACTIVE_TICK_MS = 25
    IDLE_TICK_MS = 150
    AUTO_HIDE_IDLE_S = 4.5

    _wake_signal = Signal()

    def __init__(
        self,
        runtime: Any,
        parent: QWidget | None = None,
        show_label_pill: bool = False,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._state = "idle"
        self._label = ""
        self._show_label_pill = bool(show_label_pill)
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

        self.setWindowTitle("Nova Agent — Cursor visual")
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
        w, h = self.PILL_SIZE if self._show_label_pill else self.COMPACT_SIZE
        self.resize(w, h)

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

    @property
    def show_label_pill(self) -> bool:
        return self._show_label_pill

    def set_show_label_pill(self, visible: bool) -> None:
        self._show_label_pill = bool(visible)
        w, h = self.PILL_SIZE if self._show_label_pill else self.COMPACT_SIZE
        self.resize(w, h)
        self.update()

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

    @staticmethod
    def _valid_dpr(raw: Any) -> float:
        try:
            dpr = float(raw)
        except (TypeError, ValueError):
            return 1.0
        return dpr if math.isfinite(dpr) and dpr >= 1.0 else 1.0

    def _dpr_for_point(self, x: float, y: float) -> float:
        screens = QGuiApplication.screens() if hasattr(QGuiApplication, "screens") else []
        if len(screens) <= 1:
            screen = QGuiApplication.primaryScreen()
            return self._valid_dpr(screen.devicePixelRatio() if screen is not None else 1.0)
        for scr in screens:
            if scr is None:
                continue
            geo = scr.geometry() if hasattr(scr, "geometry") else None
            if geo is None or not geo.isValid():
                continue
            dpr = self._valid_dpr(scr.devicePixelRatio() if hasattr(scr, "devicePixelRatio") else 1.0)
            x0, y0 = float(geo.left()) * dpr, float(geo.top()) * dpr
            x1, y1 = x0 + float(geo.width()) * dpr, y0 + float(geo.height()) * dpr
            if x0 <= x < x1 and y0 <= y < y1:
                return dpr
        for scr in screens:
            if scr is None:
                continue
            geo = scr.geometry() if hasattr(scr, "geometry") else None
            if geo is None or not geo.isValid():
                continue
            x0, y0 = float(geo.left()), float(geo.top())
            if x0 <= x < x0 + float(geo.width()) and y0 <= y < y0 + float(geo.height()):
                return self._valid_dpr(scr.devicePixelRatio() if hasattr(scr, "devicePixelRatio") else 1.0)
        screen = QGuiApplication.primaryScreen()
        return self._valid_dpr(screen.devicePixelRatio() if screen is not None else 1.0)

    def _sync_window_pos(self) -> None:
        dpr = self._dpr_for_point(self._cur_x, self._cur_y)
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

    def render_cursor(self, p: QPainter, *, now: float | None = None) -> None:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        hx, hy = float(self.HOTSPOT_X), float(self.HOTSPOT_Y)
        col = QColor(_STATE_COLORS.get(self._state, "#38bdf8"))
        ts = time.monotonic() if now is None else float(now)

        # Subtle state rings sized cleanly within the 56x56 compact canvas
        if ts < self._ripple_until:
            prog = max(0.0, min(1.0, 1.0 - ((self._ripple_until - ts) / 0.55)))
            rad = 5.0 + prog * 11.0
            ring = QColor("#fbbf24")
            ring.setAlpha(int(220 * (1.0 - prog)))
            p.setPen(QPen(ring, 2.1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(hx, hy), rad, rad)
            inner_rad = max(2.5, rad * 0.56)
            inner_ring = QColor("#fef3c7")
            inner_ring.setAlpha(int(170 * (1.0 - prog)))
            p.setPen(QPen(inner_ring, 1.2))
            p.drawEllipse(QPointF(hx, hy), inner_rad, inner_rad)
        elif self._state == "thinking":
            pulse = abs(math.sin(self._phase))
            rad = 8.0 + 3.0 * pulse
            outer_halo = QColor("#a5b4fc")
            outer_halo.setAlpha(int(58 + 38 * pulse))
            p.setPen(QPen(outer_halo, 3.4))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(hx, hy), rad, rad)
            ring = QColor("#818cf8")
            ring.setAlpha(175)
            p.setPen(QPen(ring, 1.6))
            p.drawEllipse(QPointF(hx, hy), rad, rad)
        elif self._state == "waiting_user":
            pulse = abs(math.sin(self._phase * 0.8))
            rad = 9.0 + 3.5 * pulse
            ring = QColor("#34d399")
            ring.setAlpha(190)
            p.setPen(QPen(ring, 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(hx, hy), rad, rad)

        # Futuristic sleek arrow pointer anchored at (HOTSPOT_X, HOTSPOT_Y)
        path = QPainterPath()
        path.moveTo(hx, hy)
        path.lineTo(hx + 16.0, hy + 11.0)
        path.lineTo(hx + 8.0, hy + 13.0)
        path.lineTo(hx + 5.0, hy + 21.0)
        path.closeSubpath()

        shadow_path = path.translated(0.8, 1.4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 68))
        p.drawPath(shadow_path)

        halo = QColor(col)
        halo.setAlpha(85)
        p.setPen(
            QPen(
                halo,
                4.8,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        top_col = QColor(col).lighter(122)
        top_col.setAlpha(245)
        bot_col = QColor(col)
        bot_col.setAlpha(235)
        grad = QLinearGradient(hx, hy, hx + 15.0, hy + 20.0)
        grad.setColorAt(0.0, top_col)
        grad.setColorAt(1.0, bot_col)
        p.setPen(
            QPen(
                QColor("#0f172a"),
                1.35,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        p.setBrush(grad)
        p.drawPath(path)

        p.setPen(QPen(QColor(255, 255, 255, 165), 0.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(hx + 1.6, hy + 1.8), QPointF(hx + 13.2, hy + 9.8))

        # Optional label pill (disabled by default for a clean step-free pointer)
        if self._show_label_pill:
            caption = f"◈ Nova Agent • {self._label}" if self._label else "◈ Nova Agent"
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

    def paintEvent(self, _event) -> None:  # noqa: N802 - API de Qt
        p = QPainter(self)
        try:
            self.render_cursor(p)
        finally:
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
