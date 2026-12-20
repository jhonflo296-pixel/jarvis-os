from __future__ import annotations

import math
import queue
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import QWidget

_STATE_DOT_COLORS: dict[str, str] = {
    "listening": "#38bdf8",
    "thinking": "#818cf8",
    "acting": "#a78bfa",
    "writing": "#34d399",
    "reply": "#34d399",
    "stopped": "#f87171",
}


class SkydiveFloatingBarWidget(QWidget):
    """Compact OpenAI-Skydive-style top-center pill that listens silently and displays written responses."""

    TICK_MS = 60
    RESPONSE_TTL_S = 18.0
    COMPACT_WIDTH = 410
    COMPACT_HEIGHT = 44
    MAX_WIDTH = 620
    MIN_EXPANDED_HEIGHT = 78
    MAX_EXPANDED_HEIGHT = 224
    TOP_MARGIN = 14

    _wake_signal = Signal()

    def __init__(
        self,
        runtime: Any,
        *,
        on_exit_silent: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._on_exit_silent = on_exit_silent
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._active = False
        self._state = "listening"
        self._status = "Escuchando… (solo texto)"
        self._user_text = ""
        self._reply_text = ""
        self._streaming = False
        self._reply_expires_at = 0.0
        self._phase = 0.0
        self._exit_btn_rect = QRectF()
        self._closed = False

        self.setWindowTitle("NOVA — Skydive Bar")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.resize(self.COMPACT_WIDTH, self.COMPACT_HEIGHT)

        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

        self._wake_signal.connect(self._on_wake, Qt.ConnectionType.QueuedConnection)
        self._sub_ids: list[str] = []
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            for topic in (
                "agent.skydive_mode",
                "agent.skydive_bar",
                "agent.thinking",
                "agent.cursor",
                "agent.safety_stop",
            ):
                self._sub_ids.append(bus.subscribe(topic, self._on_bus_event))

    # ------------------------------------------------------------------ state properties
    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def reply_text(self) -> str:
        return self._reply_text

    @property
    def user_text(self) -> str:
        return self._user_text

    @property
    def status_text(self) -> str:
        return self._status

    # ------------------------------------------------------------------ event bus plumbing
    def _on_bus_event(self, topic: str, payload: dict[str, Any]) -> None:
        if self._closed:
            return
        safe_payload = dict(payload) if isinstance(payload, dict) else {}
        self._q.put((str(topic), safe_payload))
        try:
            self._wake_signal.emit()
        except RuntimeError:
            pass

    def _on_wake(self) -> None:
        if not self._closed:
            self.process_pending_events()

    def _screen_avail(self) -> tuple[int, int, int]:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return 1280, 0, 0
        geo = screen.availableGeometry()
        if not geo.isValid() or geo.width() <= 0:
            return 1280, 0, 0
        return int(geo.width()), int(geo.center().x()), int(geo.top())

    def _compute_layout(self) -> tuple[int, int]:
        avail_w, _center_x, _top_y = self._screen_avail()
        max_allowed = max(240, min(self.MAX_WIDTH, avail_w - 48))
        has_body = bool(self._reply_text or self._user_text)
        if not has_body:
            return min(self.COMPACT_WIDTH, max_allowed), self.COMPACT_HEIGHT

        w = max_allowed
        inner_w = float(max(120, w - 36))
        h = 38.0  # Header row + top/bottom padding
        if self._user_text:
            h += 18.0
        if self._reply_text:
            body_font = QFont("Segoe UI", 10, QFont.Weight.Normal)
            display_txt = self._reply_text + (" ▍" if self._streaming else "")
            br = QFontMetricsF(body_font).boundingRect(
                QRectF(0.0, 0.0, inner_w, 320.0),
                int(Qt.TextFlag.TextWordWrap),
                display_txt,
            )
            h += br.height() + 14.0
        return w, int(max(self.MIN_EXPANDED_HEIGHT, min(self.MAX_EXPANDED_HEIGHT, round(h))))

    def _sync_geometry_and_visibility(self, *, should_show: bool) -> None:
        w, h = self._compute_layout()
        _avail_w, center_x, top_y = self._screen_avail()
        self.setGeometry(center_x - (w // 2), top_y + self.TOP_MARGIN, w, h)
        if should_show and not self._closed:
            if not self.isVisible():
                self.show()
            self.raise_()
            if not self._timer.isActive():
                self._timer.start(self.TICK_MS)
            self.update()
        else:
            self._timer.stop()
            if self.isVisible():
                self.hide()

    def _activate(self, *, status: str = "", text: str = "", now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        self._active = True
        self._state = "listening"
        self._status = status.strip()[:48] or "Escuchando… (solo texto)"
        if text.strip():
            self._reply_text = text.strip()[:420]
            self._streaming = False
            self._reply_expires_at = ts + self.RESPONSE_TTL_S
        self._sync_geometry_and_visibility(should_show=True)

    def _deactivate(self) -> None:
        self._active = False
        self._state = "listening"
        self._status = "Escuchando… (solo texto)"
        self._user_text = ""
        self._reply_text = ""
        self._streaming = False
        self._reply_expires_at = 0.0
        self._sync_geometry_and_visibility(should_show=False)

    def process_pending_events(self, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        changed = False
        try:
            while True:
                topic, ev = self._q.get_nowait()
                changed = True
                if topic == "agent.skydive_mode":
                    if bool(ev.get("enabled")):
                        self._activate(now=ts)
                    else:
                        self._deactivate()
                    continue

                if topic == "agent.skydive_bar":
                    action = str(ev.get("action") or "show").strip().lower()
                    if action == "hide":
                        self._deactivate()
                    elif action == "show":
                        self._activate(
                            status=str(ev.get("status") or ""),
                            text=str(ev.get("text") or ""),
                            now=ts,
                        )
                    elif action == "text":
                        txt = str(ev.get("text") or "").strip()[:420]
                        if txt:
                            self._active = True
                            self._reply_text = txt
                            self._streaming = bool(ev.get("streaming", False))
                            self._state = "writing" if self._streaming else "reply"
                            self._status = "Escribiendo…" if self._streaming else "NOVA"
                            self._reply_expires_at = ts + self.RESPONSE_TTL_S
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "user":
                        if self._active:
                            u_txt = str(ev.get("text") or "").strip()[-90:]
                            if u_txt:
                                self._user_text = u_txt
                                if not self._streaming:
                                    self._state = "listening"
                                    self._status = "Escuchando…"
                                self._sync_geometry_and_visibility(should_show=True)
                    elif action == "status":
                        if self._active:
                            st_lbl = str(ev.get("status") or "").strip()[:48]
                            if st_lbl:
                                self._status = st_lbl
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "clear":
                        self._reply_text = ""
                        self._user_text = ""
                        self._streaming = False
                        self._reply_expires_at = 0.0
                        if self._active:
                            self._state = "listening"
                            self._status = "Escuchando… (solo texto)"
                            self._sync_geometry_and_visibility(should_show=True)
                    continue

                if not self._active:
                    continue

                if topic == "agent.thinking":
                    if bool(ev.get("active")):
                        self._state = "thinking"
                        self._status = "Pensando…"
                        self.update()
                    elif not self._streaming and self._state == "thinking":
                        self._state = "listening"
                        self._status = "Escuchando…"
                        self.update()
                elif topic == "agent.cursor":
                    st_name = str(ev.get("state") or "idle").strip().lower()
                    lbl = str(ev.get("label") or "").strip()[:48]
                    if st_name != "idle" and lbl:
                        self._state = "acting"
                        self._status = lbl
                        self.update()
                    elif st_name == "idle" and self._state == "acting":
                        self._state = "listening"
                        self._status = "Escuchando…"
                        self.update()
                elif topic == "agent.safety_stop":
                    self._state = "stopped"
                    self._streaming = False
                    self._status = "Detenido (Esc ×2)"
                    self.update()
        except queue.Empty:
            pass
        return changed

    def expire_reply_if_needed(self, *, now: float | None = None) -> bool:
        if not self._active or self._streaming or not self._reply_text:
            return False
        ts = time.monotonic() if now is None else float(now)
        if self._reply_expires_at > 0.0 and ts >= self._reply_expires_at:
            self._reply_text = ""
            self._user_text = ""
            self._reply_expires_at = 0.0
            self._state = "listening"
            self._status = "Escuchando… (solo texto)"
            self._sync_geometry_and_visibility(should_show=True)
            return True
        return False

    # ------------------------------------------------------------------ Qt lifecycle
    def _tick(self) -> None:
        self._phase = (self._phase + 0.20) % (math.tau * 100.0)
        self.process_pending_events()
        if not self._active or self._closed:
            self._timer.stop()
            return
        self.expire_reply_if_needed()
        if self.isVisible():
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._exit_btn_rect.contains(event.position()):
            if self._on_exit_silent is not None:
                self._on_exit_silent()
            else:
                voice = getattr(self.runtime, "voice", None)
                bus = getattr(self.runtime, "event_bus", None)
                if voice is not None and hasattr(voice, "set_skydive_silent_mode"):
                    voice.set_skydive_silent_mode(False, event_bus=bus, source="bar_click")
            event.accept()
            return
        super().mousePressEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed:
            self._closed = True
            self._active = False
            self._timer.stop()
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and hasattr(bus, "unsubscribe"):
                for sub_id in self._sub_ids:
                    try:
                        bus.unsubscribe(sub_id)
                    except Exception:
                        pass
                self._sub_ids.clear()
        super().closeEvent(event)

    # ------------------------------------------------------------------ rendering
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        if not self._active:
            return
        p = QPainter(self)
        try:
            self.render_bar(p, float(self.width()), float(self.height()), phase=self._phase)
        finally:
            p.end()

    def render_bar(
        self,
        p: QPainter,
        view_w: float,
        view_h: float,
        *,
        phase: float | None = None,
    ) -> None:
        """Draws the floating top-center Skydive bar onto any QPainter surface."""
        if view_w <= 20.0 or view_h <= 20.0:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        cur_phase = self._phase if phase is None else float(phase)
        pulse = 0.5 + 0.5 * math.sin(cur_phase)
        expanded = bool(self._reply_text or self._user_text)
        rad = 18.0 if expanded else min(22.0, view_h * 0.5)
        body_rect = QRectF(2.0, 2.0, max(16.0, view_w - 4.0), max(16.0, view_h - 6.0))

        # Soft obsidian drop shadow
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(2, 6, 23, 105))
        p.drawRoundedRect(body_rect.adjusted(-1.0, 2.5, 1.0, 4.0), rad, rad)

        # Glassmorphic dark slate surface with luminous cyan border
        p.setBrush(QColor(11, 17, 32, 232))
        p.setPen(QPen(QColor(56, 189, 248, 195), 1.4))
        p.drawRoundedRect(body_rect, rad, rad)

        # Subtle top specular glint
        p.setPen(QPen(QColor(224, 242, 254, 48), 1.0))
        p.drawLine(
            QPointF(body_rect.left() + rad, body_rect.top() + 1.5),
            QPointF(body_rect.right() - rad, body_rect.top() + 1.5),
        )

        # Header row
        header_cy = body_rect.top() + (19.0 if expanded else body_rect.height() * 0.5)
        dot_col = QColor(_STATE_DOT_COLORS.get(self._state, "#38bdf8"))
        dot_c = QPointF(body_rect.left() + 18.0, header_cy)
        halo = QColor(dot_col.red(), dot_col.green(), dot_col.blue(), int(70 + pulse * 60))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(dot_c, 7.5 + pulse * 2.2, 7.5 + pulse * 2.2)
        p.setBrush(dot_col)
        p.drawEllipse(dot_c, 4.3, 4.3)

        # Right clickable "🔊 Voz" exit chip
        btn_w, btn_h = 62.0, 22.0
        btn_rect = QRectF(body_rect.right() - btn_w - 10.0, header_cy - btn_h * 0.5, btn_w, btn_h)
        self._exit_btn_rect = btn_rect
        p.setBrush(QColor(30, 41, 59, 225))
        p.setPen(QPen(QColor(56, 189, 248, 145), 1.0))
        p.drawRoundedRect(btn_rect, 11.0, 11.0)
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
        p.setPen(QColor("#e0f2fe"))
        p.drawText(btn_rect, int(Qt.AlignmentFlag.AlignCenter), "🔊 Voz")

        # Badge: SKYDIVE · SOLO TEXTO
        badge_font = QFont("Segoe UI", 8, QFont.Weight.Bold)
        p.setFont(badge_font)
        p.setPen(QColor("#38bdf8"))
        badge_txt = "SKYDIVE"
        badge_w = QFontMetricsF(badge_font).horizontalAdvance(badge_txt)
        bx = dot_c.x() + 13.0
        p.drawText(
            QRectF(bx, header_cy - 10.0, badge_w + 4.0, 20.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            badge_txt,
        )

        tag_font = QFont("Segoe UI", 7, QFont.Weight.DemiBold)
        p.setFont(tag_font)
        p.setPen(QColor("#94a3b8"))
        tag_txt = "· SOLO TEXTO"
        tag_x = bx + badge_w + 5.0
        tag_w = QFontMetricsF(tag_font).horizontalAdvance(tag_txt)
        p.drawText(
            QRectF(tag_x, header_cy - 10.0, tag_w + 4.0, 20.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            tag_txt,
        )

        st_x = tag_x + tag_w + 10.0
        st_w = max(10.0, btn_rect.left() - st_x - 8.0)
        if st_w >= 44.0:
            st_font = QFont("Segoe UI", 8, QFont.Weight.Normal)
            p.setFont(st_font)
            p.setPen(QColor("#cbd5e1"))
            elided = QFontMetricsF(st_font).elidedText(self._status, Qt.TextElideMode.ElideRight, st_w)
            p.drawText(
                QRectF(st_x, header_cy - 10.0, st_w, 20.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

        # Expanded content: faint user echo + crisp written response
        if expanded:
            cur_y = body_rect.top() + 34.0
            inner_x = body_rect.left() + 16.0
            inner_w = max(100.0, body_rect.width() - 32.0)

            p.setPen(QPen(QColor(56, 189, 248, 45), 1.0))
            p.drawLine(QPointF(inner_x, cur_y - 3.0), QPointF(body_rect.right() - 16.0, cur_y - 3.0))

            if self._user_text:
                u_font = QFont("Segoe UI", 8, QFont.Weight.Normal)
                p.setFont(u_font)
                p.setPen(QColor("#94a3b8"))
                u_elided = QFontMetricsF(u_font).elidedText(f"Tú: {self._user_text}", Qt.TextElideMode.ElideRight, inner_w)
                p.drawText(
                    QRectF(inner_x, cur_y, inner_w, 16.0),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    u_elided,
                )
                cur_y += 18.0

            if self._reply_text:
                r_font = QFont("Segoe UI", 10, QFont.Weight.Normal)
                p.setFont(r_font)
                p.setPen(QColor("#f8fafc"))
                cursor_mark = " ▍" if (self._streaming and pulse > 0.35) else ""
                p.drawText(
                    QRectF(inner_x, cur_y, inner_w, max(18.0, body_rect.bottom() - cur_y - 8.0)),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
                    self._reply_text + cursor_mark,
                )

        p.restore()
