from __future__ import annotations

import math
import os
import time
from typing import Any

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

# Paleta por estado del asistente
_COLORS = {
    "muted": "#64748b",
    "idle": "#38bdf8",
    "listening": "#38bdf8",
    "thinking": "#a5b4fc",
    "speaking": "#fbbf24",
}
_ALPHA = {"muted": 110, "idle": 80, "listening": 225, "thinking": 200, "speaking": 235}


class DesktopIndicatorWidget(QWidget):
    """Rayita holográfica anclada al borde del escritorio.

    Se dibuja sobre el borde (por defecto justo encima de la barra de tareas),
    no roba foco, no figura en Alt+Tab ni en la barra de tareas y es
    transparente al ratón (click-through): nunca estorba a las aplicaciones.
    """

    SEGMENTS = 40
    TICK_MS = 50
    ACTIVE_TICK_MS = 50
    IDLE_TICK_MS = 150

    def __init__(self, runtime: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._phase = 0.0
        self._smooth_level = 0.0
        self._edge = os.environ.get("JARVIS_INDICATOR_POS", "bottom").strip().lower()
        self._margin = 6
        self._thinking_until = 0.0
        self._active_thinking = False
        self._idle_skip_counter = 0
        self._closed = False
        self._cur_interval_ms = self.IDLE_TICK_MS

        try:
            raw_w = int(os.environ.get("JARVIS_INDICATOR_WIDTH", "320") or 320)
        except ValueError:
            raw_w = 320
        width = max(120, min(1200, raw_w))

        self.setWindowTitle("Nova Agent — Indicador de escritorio")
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
        self.resize(width, 24)

        self._sub_id: str | None = None
        self._think_sub_id: str | None = None
        bus = getattr(runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "subscribe"):
            self._sub_id = bus.subscribe("voice.transcript", self._on_transcript)
            self._think_sub_id = bus.subscribe("agent.thinking", self._on_thinking)
        self._timer = QTimer(self)
        self._timer.setInterval(self._cur_interval_ms)
        self._timer.timeout.connect(self._tick)

    # ------------------------------------------------------------------ estado
    def _on_transcript(self, _topic: str, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        speaker = str(payload.get("speaker") or "")
        if speaker == "Tú":
            self._thinking_until = time.monotonic() + 12.0
        elif speaker.upper().startswith(("NOVA", "JARVIS")):
            self._thinking_until = 0.0

    def _on_thinking(self, _topic: str, payload: dict[str, Any]) -> None:
        active = bool(payload.get("active")) if isinstance(payload, dict) else False
        self._active_thinking = active
        self._thinking_until = (time.monotonic() + 20.0) if active else 0.0

    def _read_state(self) -> tuple[str, float]:
        gate = getattr(getattr(self.runtime, "voice", None), "gate", None)
        if gate is None:
            return "idle", 0.0
        if bool(getattr(gate, "muted", False)):
            return "muted", 0.0
        level = float(getattr(gate, "level", 0.0) or 0.0)
        now = time.monotonic()
        if now - float(getattr(gate, "last_frame_ts", 0.0) or 0.0) > 0.4:
            level = 0.0
        if bool(getattr(gate, "is_speaking", False)):
            return "speaking", max(level, 0.55)
        if self._active_thinking:
            return "thinking", 0.38
        if now - float(getattr(gate, "last_user_ts", 0.0) or 0.0) < 1.4 or level > 0.06:
            return "listening", level
        if now < self._thinking_until:
            return "thinking", 0.3
        return "idle", 0.0

    # ------------------------------------------------------------------ dibujo
    def _tick(self) -> None:
        state, lvl = self._read_state()
        target_ms = self.IDLE_TICK_MS if state in ("idle", "muted") else self.ACTIVE_TICK_MS
        if target_ms != self._cur_interval_ms:
            self._cur_interval_ms = target_ms
            self._timer.setInterval(target_ms)
        self._smooth_level = self._smooth_level * 0.62 + lvl * 0.38
        step = 0.18 if state in ("idle", "muted") else 0.22
        self._phase = (self._phase + step) % (math.tau * 200.0)
        if self.isVisible():
            self.update()

    def _screen_rect(self) -> QRect:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return QRect(0, 0, 1280, 720)
        return screen.availableGeometry()

    def _place(self) -> None:
        geo = self._screen_rect()
        w, h = self.width(), self.height()
        x = geo.center().x() - w // 2
        if self._edge == "top":
            y = geo.top() + self._margin
        else:
            y = geo.bottom() - h - self._margin
        self.move(max(geo.left(), x), max(geo.top(), y))

    def showEvent(self, event) -> None:  # noqa: N802 - API de Qt
        self._place()
        if not self._closed and not self._timer.isActive():
            self._timer.start(self._cur_interval_ms)
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - API de Qt
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 - API de Qt
        state, raw_level = self._read_state()
        level = max(self._smooth_level, raw_level * 0.65)
        color = QColor(_COLORS[state])
        base_alpha = _ALPHA[state]

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        cy = h / 2.0
        left, right = 8.0, w - 8.0
        step = (right - left) / (self.SEGMENTS - 1)

        comet = (self._phase * 0.045) % 1.0 if state == "thinking" else -1.0
        speaking = state == "speaking"
        idle = state in ("idle", "muted")

        bars: list[tuple[float, float, int]] = []
        for i in range(self.SEGMENTS):
            t = i / (self.SEGMENTS - 1)
            env = math.sin(math.pi * t) ** 0.7
            if idle:
                height = 0.9 + 0.7 * abs(math.sin(i * 0.35 + self._phase * 0.9)) * env
            elif state == "thinking":
                height = 1.0 + 1.4 * abs(math.sin(i * 0.28 + self._phase * 2.2)) * env
            else:
                wobble = abs(math.sin(i * 0.62 + self._phase * (2.4 if speaking else 3.1)))
                height = 1.2 + (1.0 + 9.5 * min(1.0, level + 0.12)) * wobble * env
            alpha = base_alpha
            if comet >= 0.0:
                dist = abs(t - comet)
                alpha = int(min(255, base_alpha + 120 * max(0.0, 1.0 - dist * 9.0)))
            bars.append((left + i * step, height, alpha))

        # Halo suave
        glow = QColor(color)
        glow.setAlpha(42)
        p.setPen(QPen(glow, 7.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for x, height, _alpha in bars:
            p.drawLine(int(x), int(cy - height), int(x), int(cy + height))

        # Núcleo brillante
        for x, height, alpha in bars:
            core = QColor(color)
            core.setAlpha(alpha)
            p.setPen(QPen(core, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(int(x), int(cy - height), int(x), int(cy + height))

        p.end()

    # ------------------------------------------------------------------ ciclo
    def closeEvent(self, event) -> None:  # noqa: N802 - API de Qt
        self._closed = True
        self._timer.stop()
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "unsubscribe"):
            for attr in ("_sub_id", "_think_sub_id"):
                sub_id = getattr(self, attr, None)
                if sub_id is not None:
                    try:
                        bus.unsubscribe(sub_id)
                    except Exception:
                        pass
                    setattr(self, attr, None)
        super().closeEvent(event)


def indicator_enabled() -> bool:
    raw = os.environ.get("JARVIS_INDICATOR", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")
