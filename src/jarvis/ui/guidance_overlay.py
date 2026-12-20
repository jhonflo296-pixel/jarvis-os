from __future__ import annotations

import math
import queue
import time
from typing import Any

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

DEFAULT_GUIDE_COLOR = "#38bdf8"
DEFAULT_TTL_SECONDS = 12.0
_VALID_KINDS = frozenset({"circle", "box", "arrow", "note"})


def _safe_float(value: Any, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _safe_color(raw: Any, default: str = DEFAULT_GUIDE_COLOR) -> QColor:
    text = str(raw or "").strip()
    if text:
        col = QColor(text)
        if col.isValid():
            return col
    return QColor(default)


def _clamp(value: float, low: float, high: float) -> float:
    if high < low:
        return low
    return max(low, min(high, value))


class DoubleEscapeStopDetector:
    """Detects two Escape presses inside a short window without triple-firing."""

    def __init__(self, window_s: float = 0.45) -> None:
        win = _safe_float(window_s, 0.45)
        self.window_s = win if win >= 0.0 else 0.45
        self._last_escape_ts: float | None = None

    def reset(self) -> None:
        self._last_escape_ts = None

    def record_escape(self, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else _safe_float(now, float("nan"))
        if not math.isfinite(ts):
            return False
        if self._last_escape_ts is None:
            self._last_escape_ts = ts
            return False
        elapsed = ts - self._last_escape_ts
        if elapsed < 0.0:
            # Non-monotonic clock jump backwards: reset baseline instead of false trigger.
            self._last_escape_ts = ts
            return False
        if elapsed <= self.window_s:
            self._last_escape_ts = None
            return True
        self._last_escape_ts = ts
        return False

    def handle_escape_key(self, event_bus: Any = None, now: float | None = None) -> bool:
        triggered = self.record_escape(now=now)
        if triggered and event_bus is not None and hasattr(event_bus, "publish"):
            event_bus.publish("agent.safety_stop", {"source": "double_escape"})
        return triggered


class ScreenGuidanceOverlayWidget(QWidget):
    """Full-screen transparent, click-through Skydive ('Show Me') guidance overlay."""

    TICK_MS = 60
    MAX_ANNOTATIONS = 12
    DEFAULT_CIRCLE_RADIUS = 30.0
    DEFAULT_BOX_W = 148.0
    DEFAULT_BOX_H = 48.0
    DEFAULT_TTL_SECONDS = DEFAULT_TTL_SECONDS

    _wake_signal = Signal()

    def __init__(self, runtime: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._annotations: list[dict[str, Any]] = []
        self._goal = ""
        self._phase = 0.0
        self._closed = False

        self.setWindowTitle("NOVA — Guía Visual en Pantalla")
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

        self._sync_screen_geometry()

        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

        self._wake_signal.connect(self._on_wake, Qt.ConnectionType.QueuedConnection)
        self._guidance_sub_id: str | None = None
        self._stop_sub_id: str | None = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._guidance_sub_id = bus.subscribe("agent.guidance", self._on_bus_event)
            self._stop_sub_id = bus.subscribe("agent.safety_stop", self._on_bus_event)

    # ------------------------------------------------------------------ DPI & geometry
    def _get_dpr(self) -> float:
        screen = QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
        if not math.isfinite(dpr) or dpr < 1.0:
            return 1.0
        return dpr

    def physical_to_logical(
        self,
        x: float,
        y: float,
        width: float = 0.0,
        height: float = 0.0,
        *,
        dpr: float | None = None,
    ) -> tuple[float, float, float, float]:
        scale = self._get_dpr() if dpr is None else max(1.0, _safe_float(dpr, 1.0))
        return (x / scale, y / scale, max(0.0, width) / scale, max(0.0, height) / scale)

    def _sync_screen_geometry(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.geometry()
            if geo.isValid() and geo.width() > 0 and geo.height() > 0:
                self.setGeometry(geo)
                return
        self.resize(1280, 720)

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

    def _normalize_annotation(
        self,
        item: dict[str, Any],
        *,
        index: int,
        default_ttl: float,
        now: float,
    ) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        kind = str(item.get("kind") or "circle").strip().lower()
        if kind not in _VALID_KINDS:
            kind = "circle"

        raw_x = item.get("x") if item.get("x") is not None else item.get("px")
        raw_y = item.get("y") if item.get("y") is not None else item.get("py")
        if raw_x is None or raw_y is None:
            # Support normalized coordinates if physical coordinates were omitted.
            x_norm = _safe_float(item.get("x_norm"), float("nan"))
            y_norm = _safe_float(item.get("y_norm"), float("nan"))
            if math.isfinite(x_norm) and math.isfinite(y_norm):
                dpr = self._get_dpr()
                raw_x = x_norm * max(1, self.width()) * dpr
                raw_y = y_norm * max(1, self.height()) * dpr
            else:
                return None

        x = _safe_float(raw_x, float("nan"))
        y = _safe_float(raw_y, float("nan"))
        if not (math.isfinite(x) and math.isfinite(y)):
            return None

        width = max(0.0, _safe_float(item.get("width"), 0.0))
        height = max(0.0, _safe_float(item.get("height"), 0.0))
        label = str(item.get("label") or "").strip()[:80]
        note = str(item.get("note") or "").strip()[:220]
        try:
            step_num = int(item.get("step_number") if item.get("step_number") is not None else index + 1)
        except (TypeError, ValueError):
            step_num = index + 1
        if step_num <= 0:
            step_num = index + 1

        col_hex = _safe_color(item.get("color")).name()
        ttl_raw = item.get("ttl_seconds")
        ttl_s = default_ttl if ttl_raw is None else _safe_float(ttl_raw, default_ttl)
        ttl_s = _clamp(ttl_s, 0.01, 300.0)

        return {
            "kind": kind,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "label": label,
            "note": note,
            "step_number": step_num,
            "color": col_hex,
            "ttl_seconds": ttl_s,
            "expires_at": now + ttl_s,
        }

    def show_annotations(
        self,
        annotations: list[dict[str, Any]],
        *,
        ttl_seconds: float | None = None,
        goal: str = "",
        now: float | None = None,
    ) -> int:
        if self._closed:
            return 0
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        default_ttl = _clamp(
            self.DEFAULT_TTL_SECONDS if ttl_seconds is None else _safe_float(ttl_seconds, self.DEFAULT_TTL_SECONDS),
            0.01,
            300.0,
        )
        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(annotations[: self.MAX_ANNOTATIONS]):
            ann = self._normalize_annotation(raw, index=idx, default_ttl=default_ttl, now=ts)
            if ann is not None:
                normalized.append(ann)

        if not normalized:
            self.clear_guidance()
            return 0

        self._annotations = normalized
        self._goal = str(goal or "").strip()[:120]
        self._sync_screen_geometry()
        if not self.isVisible():
            self.show()
        self.raise_()
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)
        self.update()
        return len(normalized)

    def clear_guidance(self) -> None:
        self._annotations.clear()
        self._goal = ""
        self._timer.stop()
        if self.isVisible():
            self.hide()
        else:
            self.update()

    def prune_expired(self, now: float | None = None) -> bool:
        if not self._annotations:
            return False
        ts = time.monotonic() if now is None else _safe_float(now, time.monotonic())
        kept = [ann for ann in self._annotations if ts < ann["expires_at"]]
        expired_any = len(kept) != len(self._annotations)
        self._annotations = kept
        if not self._annotations:
            self.clear_guidance()
            return True
        return expired_any

    def process_pending_events(self, *, now: float | None = None) -> bool:
        changed = False
        try:
            while True:
                topic, ev = self._q.get_nowait()
                changed = True
                if topic == "agent.safety_stop":
                    self.clear_guidance()
                    continue
                if topic != "agent.guidance":
                    continue
                action = str(ev.get("action") or "show").strip().lower()
                if action in ("clear", "hide", "stop"):
                    self.clear_guidance()
                elif action == "show":
                    raw_anns = ev.get("annotations")
                    if not isinstance(raw_anns, list):
                        self.clear_guidance()
                        continue
                    self.show_annotations(
                        raw_anns,
                        ttl_seconds=ev.get("ttl_seconds"),
                        goal=str(ev.get("goal") or ""),
                        now=now,
                    )
        except queue.Empty:
            pass
        return changed

    # ------------------------------------------------------------------ Qt lifecycle
    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed and not self._timer.isActive():
            self._timer.start(self.TICK_MS)
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.18) % (math.tau * 100.0)
        self.process_pending_events()
        if self._closed or not self.isVisible():
            self._timer.stop()
            return
        if not self._annotations:
            self.clear_guidance()
            return
        self.prune_expired()
        if self.isVisible() and self._annotations:
            self.update()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed:
            self._closed = True
            self._annotations.clear()
            self._goal = ""
            self._timer.stop()
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and hasattr(bus, "unsubscribe"):
                for attr in ("_guidance_sub_id", "_stop_sub_id"):
                    sub_id = getattr(self, attr, None)
                    if sub_id is not None:
                        try:
                            bus.unsubscribe(sub_id)
                        except Exception:
                            pass
                        setattr(self, attr, None)
        super().closeEvent(event)

    # ------------------------------------------------------------------ rendering
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        if not self._annotations:
            return
        p = QPainter(self)
        try:
            self.render_annotations(
                p,
                self.width(),
                self.height(),
                dpr=self._get_dpr(),
                phase=self._phase,
            )
        finally:
            p.end()

    def render_annotations(
        self,
        p: QPainter,
        view_w: float,
        view_h: float,
        *,
        dpr: float | None = None,
        phase: float | None = None,
    ) -> None:
        """Draws all active Skydive annotations onto any QPainter surface."""
        if not self._annotations or view_w <= 0 or view_h <= 0:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        cur_phase = self._phase if phase is None else phase
        pulse = 0.5 + 0.5 * math.sin(cur_phase)
        scale = self._get_dpr() if dpr is None else max(1.0, _safe_float(dpr, 1.0))

        for idx, ann in enumerate(self._annotations):
            self._paint_single_annotation(
                p,
                ann,
                view_w=float(view_w),
                view_h=float(view_h),
                dpr=scale,
                pulse=pulse,
                show_stop_hint=(idx == 0),
            )
        p.restore()

    def _paint_single_annotation(
        self,
        p: QPainter,
        ann: dict[str, Any],
        *,
        view_w: float,
        view_h: float,
        dpr: float,
        pulse: float,
        show_stop_hint: bool,
    ) -> None:
        kind = ann["kind"]
        color = _safe_color(ann.get("color"))
        lx, ly, lw, lh = self.physical_to_logical(
            ann["x"],
            ann["y"],
            ann["width"],
            ann["height"],
            dpr=dpr,
        )
        lx = _clamp(lx, 8.0, max(8.0, view_w - 8.0))
        ly = _clamp(ly, 8.0, max(8.0, view_h - 8.0))

        target_rect = self._compute_target_rect(kind, lx, ly, lw, lh, pulse=pulse)
        card_rect = self._measure_card_rect(ann, target_rect, view_w=view_w, view_h=view_h, show_stop_hint=show_stop_hint)

        # Draw highlight shape around target
        if kind == "circle":
            self._draw_circle_highlight(p, target_rect.center(), target_rect.width() / 2.0, color, pulse)
        elif kind == "box":
            self._draw_box_highlight(p, target_rect, color, pulse)
        elif kind == "arrow":
            self._draw_circle_highlight(p, QPointF(lx, ly), 22.0, color, pulse)
        else:
            # 'note': crisp anchor beacon
            self._draw_anchor_beacon(p, QPointF(lx, ly), color, pulse)

        # Draw directional connector / arrow between card and target
        if card_rect is not None:
            start_pt, end_pt = self._connector_points(card_rect, target_rect, kind=kind, anchor=QPointF(lx, ly))
            if kind in ("arrow", "circle", "box"):
                self._draw_directional_arrow(p, start_pt, end_pt, color, bold=(kind == "arrow"))
            else:
                pen = QPen(QColor(color.red(), color.green(), color.blue(), 190), 1.8)
                pen.setStyle(Qt.PenStyle.DashLine)
                p.setPen(pen)
                p.drawLine(start_pt, end_pt)

            self._draw_glass_card(
                p,
                card_rect,
                ann=ann,
                color=color,
                show_stop_hint=show_stop_hint,
            )

        # Draw numbered circular badge on the highlight corner (or card corner for standalone note)
        badge_center = (
            QPointF(
                _clamp(target_rect.left() + 4.0, 18.0, view_w - 18.0),
                _clamp(target_rect.top() + 4.0, 18.0, view_h - 18.0),
            )
            if kind != "note"
            else QPointF(
                _clamp((card_rect.left() + 4.0) if card_rect is not None else lx, 18.0, view_w - 18.0),
                _clamp((card_rect.top() + 4.0) if card_rect is not None else ly, 18.0, view_h - 18.0),
            )
        )
        self._draw_step_badge(p, badge_center, int(ann["step_number"]), color)

    def _compute_target_rect(
        self,
        kind: str,
        lx: float,
        ly: float,
        lw: float,
        lh: float,
        *,
        pulse: float,
    ) -> QRectF:
        if kind == "box":
            bw = lw if lw >= 24.0 else self.DEFAULT_BOX_W
            bh = lh if lh >= 20.0 else self.DEFAULT_BOX_H
            return QRectF(lx - bw / 2.0, ly - bh / 2.0, bw, bh)
        if kind == "circle":
            base_r = max(lw, lh) / 2.0 if max(lw, lh) >= 24.0 else self.DEFAULT_CIRCLE_RADIUS
            r = base_r + pulse * 2.5
            return QRectF(lx - r, ly - r, r * 2.0, r * 2.0)
        if kind == "arrow":
            r = 22.0 + pulse * 2.0
            return QRectF(lx - r, ly - r, r * 2.0, r * 2.0)
        return QRectF(lx - 8.0, ly - 8.0, 16.0, 16.0)

    def _measure_card_rect(
        self,
        ann: dict[str, Any],
        target_rect: QRectF,
        *,
        view_w: float,
        view_h: float,
        show_stop_hint: bool,
    ) -> QRectF | None:
        label = ann["label"] or self._goal or "Guía visual"
        note = ann["note"]
        if not label and not note:
            return None

        max_card_w = min(296.0, max(170.0, view_w - 36.0))
        inner_w = max_card_w - 34.0

        title_font = QFont("Segoe UI", 10, QFont.Weight.Bold)
        body_font = QFont("Segoe UI", 9, QFont.Weight.Normal)
        hint_font = QFont("Segoe UI", 7, QFont.Weight.DemiBold)

        title_rect = QFontMetricsF(title_font).boundingRect(
            QRectF(0.0, 0.0, inner_w, 120.0),
            int(Qt.TextFlag.TextWordWrap),
            label,
        )
        body_h = 0.0
        body_w = 0.0
        if note:
            body_rect = QFontMetricsF(body_font).boundingRect(
                QRectF(0.0, 0.0, inner_w, 180.0),
                int(Qt.TextFlag.TextWordWrap),
                note,
            )
            body_h = body_rect.height() + 6.0
            body_w = body_rect.width()

        hint_h = QFontMetricsF(hint_font).height() + 6.0 if show_stop_hint else 0.0
        eyebrow_h = 16.0

        card_w = _clamp(max(title_rect.width(), body_w, 150.0) + 38.0, 188.0, max_card_w)
        card_h = max(62.0, 12.0 + eyebrow_h + title_rect.height() + 4.0 + body_h + hint_h + 10.0)

        gap = 34.0
        margin = 14.0
        cx_right = target_rect.right() + gap
        cx_left = target_rect.left() - gap - card_w

        if cx_right + card_w + margin <= view_w:
            cx = cx_right
            cy = target_rect.center().y() - card_h * 0.45
        elif cx_left >= margin:
            cx = cx_left
            cy = target_rect.center().y() - card_h * 0.45
        else:
            cx = target_rect.center().x() - card_w / 2.0
            if target_rect.bottom() + gap + card_h + margin <= view_h:
                cy = target_rect.bottom() + gap
            else:
                cy = target_rect.top() - gap - card_h

        cx = _clamp(cx, margin, max(margin, view_w - card_w - margin))
        cy = _clamp(cy, margin, max(margin, view_h - card_h - margin))
        return QRectF(cx, cy, card_w, card_h)

    @staticmethod
    def _connector_points(
        card_rect: QRectF,
        target_rect: QRectF,
        *,
        kind: str,
        anchor: QPointF,
    ) -> tuple[QPointF, QPointF]:
        tc = anchor if kind == "note" else target_rect.center()
        cc = card_rect.center()
        if card_rect.left() >= target_rect.right() - 4.0:
            start = QPointF(card_rect.left(), _clamp(tc.y(), card_rect.top() + 18.0, card_rect.bottom() - 18.0))
        elif card_rect.right() <= target_rect.left() + 4.0:
            start = QPointF(card_rect.right(), _clamp(tc.y(), card_rect.top() + 18.0, card_rect.bottom() - 18.0))
        elif card_rect.top() >= target_rect.bottom() - 4.0:
            start = QPointF(_clamp(tc.x(), card_rect.left() + 22.0, card_rect.right() - 22.0), card_rect.top())
        else:
            start = QPointF(_clamp(tc.x(), card_rect.left() + 22.0, card_rect.right() - 22.0), card_rect.bottom())

        dx = tc.x() - start.x()
        dy = tc.y() - start.y()
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            return cc, tc

        ux, uy = dx / dist, dy / dist
        if kind == "box":
            half_w = max(12.0, target_rect.width() / 2.0)
            half_h = max(12.0, target_rect.height() / 2.0)
            tx = half_w / abs(ux) if abs(ux) > 1e-4 else float("inf")
            ty = half_h / abs(uy) if abs(uy) > 1e-4 else float("inf")
            inset = min(tx, ty) + 6.0
        elif kind == "note":
            inset = 10.0
        else:
            inset = max(16.0, target_rect.width() / 2.0) + 6.0

        end = QPointF(tc.x() - ux * inset, tc.y() - uy * inset)
        if math.hypot(end.x() - start.x(), end.y() - start.y()) < 8.0:
            return start, tc
        return start, end

    @staticmethod
    def _draw_circle_highlight(
        p: QPainter,
        center: QPointF,
        radius: float,
        color: QColor,
        pulse: float,
    ) -> None:
        # Radial translucent glow wash inside ring
        grad = QRadialGradient(center, radius + 14.0)
        c_inner = QColor(color.red(), color.green(), color.blue(), 18)
        c_mid = QColor(color.red(), color.green(), color.blue(), int(46 + pulse * 26))
        c_edge = QColor(color.red(), color.green(), color.blue(), 0)
        grad.setColorAt(0.0, c_inner)
        grad.setColorAt(0.76, c_mid)
        grad.setColorAt(1.0, c_edge)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawEllipse(center, radius + 14.0, radius + 14.0)

        # Outer pulse halo
        halo = QColor(color.red(), color.green(), color.blue(), int(65 + pulse * 55))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(halo, 7.0 + pulse * 2.5))
        p.drawEllipse(center, radius + 4.0 + pulse * 2.0, radius + 4.0 + pulse * 2.0)

        # Crisp dark contrast under-ring so cyan pops on light UIs too
        p.setPen(QPen(QColor(15, 23, 42, 200), 4.6))
        p.drawEllipse(center, radius, radius)

        # Primary luminous ring
        core = QColor(color)
        core.setAlpha(245)
        p.setPen(QPen(core, 2.6))
        p.drawEllipse(center, radius, radius)

        # Delicate cardinal reticle ticks
        tick_pen = QPen(QColor(224, 242, 254, 220), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(tick_pen)
        for dx, dy in ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0)):
            p.drawLine(
                QPointF(center.x() + dx * (radius - 4.0), center.y() + dy * (radius - 4.0)),
                QPointF(center.x() + dx * (radius + 6.0), center.y() + dy * (radius + 6.0)),
            )

    @staticmethod
    def _draw_box_highlight(
        p: QPainter,
        rect: QRectF,
        color: QColor,
        pulse: float,
    ) -> None:
        rad = 11.0
        # Soft outer glow
        outer = QColor(color.red(), color.green(), color.blue(), int(55 + pulse * 48))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(outer, 9.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawRoundedRect(rect.adjusted(-2.5, -2.5, 2.5, 2.5), rad + 2.0, rad + 2.0)

        # Subtle interior tint + dark outline + crisp inner frame
        p.setBrush(QColor(color.red(), color.green(), color.blue(), int(22 + pulse * 14)))
        p.setPen(QPen(QColor(15, 23, 42, 210), 4.2))
        p.drawRoundedRect(rect, rad, rad)

        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 245), 2.4))
        p.drawRoundedRect(rect, rad, rad)

        # Bright HUD corner brackets
        b_len = min(14.0, rect.width() * 0.25, rect.height() * 0.35)
        b_pen = QPen(QColor(224, 242, 254, 235), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(b_pen)
        left, top, right, bottom = rect.left(), rect.top(), rect.right(), rect.bottom()
        for x0, y0, sx, sy in (
            (left, top, 1.0, 1.0),
            (right, top, -1.0, 1.0),
            (left, bottom, 1.0, -1.0),
            (right, bottom, -1.0, -1.0),
        ):
            p.drawLine(QPointF(x0, y0), QPointF(x0 + sx * b_len, y0))
            p.drawLine(QPointF(x0, y0), QPointF(x0, y0 + sy * b_len))

    @staticmethod
    def _draw_anchor_beacon(p: QPainter, center: QPointF, color: QColor, pulse: float) -> None:
        halo = QColor(color.red(), color.green(), color.blue(), int(70 + pulse * 60))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(center, 11.0 + pulse * 4.0, 11.0 + pulse * 4.0)
        p.setBrush(QColor(15, 23, 42, 240))
        p.setPen(QPen(color, 2.2))
        p.drawEllipse(center, 6.0, 6.0)

    @staticmethod
    def _draw_directional_arrow(
        p: QPainter,
        start: QPointF,
        end: QPointF,
        color: QColor,
        *,
        bold: bool = False,
    ) -> None:
        dx = end.x() - start.x()
        dy = end.y() - start.y()
        dist = math.hypot(dx, dy)
        if dist < 8.0:
            return
        ux, uy = dx / dist, dy / dist
        head_len = 13.0 if bold else 10.5
        head_w = 6.5 if bold else 5.2
        shaft_end = QPointF(end.x() - ux * (head_len * 0.72), end.y() - uy * (head_len * 0.72))

        # Glow + contrast backing + crisp cyan shaft
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 85), 7.5 if bold else 5.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(start, shaft_end)
        p.setPen(QPen(QColor(15, 23, 42, 210), 4.6 if bold else 3.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(start, shaft_end)
        p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 245), 2.8 if bold else 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(start, shaft_end)

        # Arrowhead triangle
        px, py = -uy, ux
        head = QPainterPath()
        head.moveTo(end)
        head.lineTo(end.x() - ux * head_len + px * head_w, end.y() - uy * head_len + py * head_w)
        head.lineTo(end.x() - ux * head_len - px * head_w, end.y() - uy * head_len - py * head_w)
        head.closeSubpath()

        p.setPen(QPen(QColor(15, 23, 42, 220), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 250))
        p.drawPath(head)

    @staticmethod
    def _draw_step_badge(p: QPainter, center: QPointF, step_number: int, color: QColor) -> None:
        r = 13.0
        # Outer shadow/halo
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 125))
        p.drawEllipse(QPointF(center.x(), center.y() + 1.5), r + 2.5, r + 2.5)
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 90))
        p.drawEllipse(center, r + 4.0, r + 4.0)

        # Badge fill + crisp dark rim
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 250))
        p.setPen(QPen(QColor(15, 23, 42, 240), 2.2))
        p.drawEllipse(center, r, r)

        # Number glyph
        p.setFont(QFont("Segoe UI", 9, QFont.Weight.Black))
        p.setPen(QColor("#04111f"))
        text_rect = QRectF(center.x() - r, center.y() - r, r * 2.0, r * 2.0)
        p.drawText(text_rect, int(Qt.AlignmentFlag.AlignCenter), str(step_number))

    def _draw_glass_card(
        self,
        p: QPainter,
        rect: QRectF,
        *,
        ann: dict[str, Any],
        color: QColor,
        show_stop_hint: bool,
    ) -> None:
        rad = 11.0
        # Soft layered shadow
        for grow, alpha in ((6.0, 38), (3.0, 68)):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(2, 6, 23, alpha))
            p.drawRoundedRect(rect.adjusted(-grow, -grow + 2.0, grow, grow + 3.0), rad + grow * 0.5, rad + grow * 0.5)

        # Glassmorphic dark slate surface (#0f172a translucent)
        bg = QColor(15, 23, 42, 224)
        border = QColor(color.red(), color.green(), color.blue(), 208)
        p.setBrush(bg)
        p.setPen(QPen(border, 1.4))
        p.drawRoundedRect(rect, rad, rad)

        # Subtle top specular line
        p.setPen(QPen(QColor(224, 242, 254, 52), 1.0))
        p.drawLine(QPointF(rect.left() + 12.0, rect.top() + 1.5), QPointF(rect.right() - 12.0, rect.top() + 1.5))

        # Left accent stripe
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 235))
        p.drawRoundedRect(QRectF(rect.left() + 8.0, rect.top() + 11.0, 3.5, max(20.0, rect.height() - 22.0)), 1.8, 1.8)

        text_x = rect.left() + 20.0
        text_w = max(80.0, rect.width() - 32.0)
        y = rect.top() + 10.0

        # Eyebrow
        p.setFont(QFont("Segoe UI", 7, QFont.Weight.Bold))
        p.setPen(QColor(color.red(), color.green(), color.blue(), 240))
        eyebrow = f"NOVA GUÍA · PASO {ann['step_number']}"
        p.drawText(QRectF(text_x, y, text_w, 14.0), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), eyebrow)
        y += 16.0

        # Title
        label = ann["label"] or self._goal or "Guía visual"
        title_font = QFont("Segoe UI", 10, QFont.Weight.Bold)
        p.setFont(title_font)
        p.setPen(QColor("#f8fafc"))
        t_rect = QFontMetricsF(title_font).boundingRect(
            QRectF(text_x, y, text_w, 120.0),
            int(Qt.TextFlag.TextWordWrap),
            label,
        )
        p.drawText(QRectF(text_x, y, text_w, t_rect.height() + 2.0), int(Qt.TextFlag.TextWordWrap), label)
        y += t_rect.height() + 5.0

        # Note body in Spanish
        note = ann["note"]
        if note:
            body_font = QFont("Segoe UI", 9, QFont.Weight.Normal)
            p.setFont(body_font)
            p.setPen(QColor("#cbd5e1"))
            b_h = max(18.0, rect.bottom() - y - (20.0 if show_stop_hint else 10.0))
            p.drawText(QRectF(text_x, y, text_w, b_h), int(Qt.TextFlag.TextWordWrap), note)

        if show_stop_hint:
            hint_font = QFont("Segoe UI", 7, QFont.Weight.DemiBold)
            p.setFont(hint_font)
            p.setPen(QColor("#94a3b8"))
            p.drawText(
                QRectF(text_x, rect.bottom() - 18.0, text_w, 14.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                "ESC ×2 para detener al instante",
            )
