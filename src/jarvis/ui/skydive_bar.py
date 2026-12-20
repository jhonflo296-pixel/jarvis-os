from __future__ import annotations

import ctypes
import math
import os
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QWidget

_STATE_WAVE_COLORS: dict[str, str] = {
    "listening": "#f8fafc",
    "thinking": "#a5b4fc",
    "acting": "#a5b4fc",
    "writing": "#34d399",
    "reply": "#34d399",
    "stopped": "#f87171",
}

_STATE_DOT_COLORS: dict[str, str] = {
    "listening": "#e2e8f0",
    "thinking": "#a5b4fc",
    "acting": "#a5b4fc",
    "writing": "#34d399",
    "reply": "#34d399",
    "stopped": "#f87171",
}

_WAVE_ENVELOPE: tuple[float, ...] = (0.42, 0.70, 0.92, 1.00, 0.92, 0.70, 0.42)


class GlobalSkydiveHotkeyListener(QWidget):
    """Lightweight Windows global Ctrl+Space listener to summon Skydive from any app."""

    triggered = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        if self._thread is not None:
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="nova-skydive-hotkey")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        thr = self._thread
        self._thread = None
        if thr is not None and thr.is_alive():
            thr.join(timeout=0.25)

    def _poll_loop(self) -> None:
        user32 = ctypes.windll.user32
        prev_combo = False
        while not self._stop_evt.is_set():
            try:
                ctrl_down = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
                space_down = bool(user32.GetAsyncKeyState(0x20) & 0x8000)
                combo = ctrl_down and space_down
                if combo and not prev_combo:
                    try:
                        self.triggered.emit()
                    except RuntimeError:
                        return
                prev_combo = combo
            except Exception:
                return
            self._stop_evt.wait(0.04)


class SkydiveQuickComposerWidget(QWidget):
    """Detached frosted quick-type input capsule for seamless Skydive voice <-> text switching."""

    WIDTH = 392
    HEIGHT = 44

    def __init__(
        self,
        *,
        on_submit: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_submit = on_submit
        self.setWindowTitle("NOVA — Skydive Entrada Rápida")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(self.WIDTH, self.HEIGHT)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 6, 14, 6)
        self.input = QLineEdit(self)
        self.input.setPlaceholderText("Escribe a Skydive… (Enter para enviar · Esc para cerrar)")
        self.input.setStyleSheet(
            "QLineEdit {"
            " background: transparent;"
            " border: none;"
            " color: #f8fafc;"
            " font-family: 'Segoe UI';"
            " font-size: 13px;"
            " selection-background-color: #38bdf8;"
            "}"
        )
        self.input.returnPressed.connect(self._handle_submit)
        lay.addWidget(self.input)

    def open_below(self, anchor_x: int, anchor_y: int, anchor_w: int, anchor_h: int) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            left, top, width, height = geo.left(), geo.top(), geo.width(), geo.height()
        else:
            left, top, width, height = 0, 0, 1280, 720
        x = max(left + 8, min(left + width - self.WIDTH - 8, anchor_x + (anchor_w - self.WIDTH) // 2))
        y = max(top + 8, min(top + height - self.HEIGHT - 8, anchor_y + anchor_h + 8))
        self.setGeometry(x, y, self.WIDTH, self.HEIGHT)
        self.show()
        self.raise_()
        self.activateWindow()
        self.input.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

    def _handle_submit(self) -> None:
        txt = self.input.text().strip()
        self.input.clear()
        self.hide()
        if txt and self._on_submit is not None:
            self._on_submit(txt)

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() == Qt.Key.Key_Escape:
            self.input.clear()
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(1.0, 1.0, float(self.width()) - 2.0, float(self.height()) - 2.0)
        rad = rect.height() * 0.5
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 78))
        p.drawRoundedRect(rect.adjusted(-1.0, 1.0, 1.0, 2.0), rad, rad)
        grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        grad.setColorAt(0.0, QColor(24, 27, 37, 240))
        grad.setColorAt(1.0, QColor(15, 18, 26, 236))
        p.setBrush(grad)
        p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
        p.drawRoundedRect(rect, rad, rad)
        p.end()


class SkydiveFloatingBarWidget(QWidget):
    """Authentic OpenAI Skydive floating HUD: compact top capsule + detached response card."""

    TICK_MS = 60
    RESPONSE_TTL_S = 18.0
    CAPSULE_WIDTH = 392
    CAPSULE_HEIGHT = 42
    CAPSULE_TOP = 1
    CARD_GAP = 8
    CARD_MIN_WIDTH = 368
    CARD_MAX_WIDTH = 560
    COMPACT_WIDTH = 400
    COMPACT_HEIGHT = 44
    MAX_WIDTH = 576
    MIN_EXPANDED_HEIGHT = 116
    MAX_EXPANDED_HEIGHT = 264
    TOP_MARGIN = 14

    _wake_signal = Signal()

    def __init__(
        self,
        runtime: Any,
        *,
        on_exit_silent: Callable[[], None] | None = None,
        on_submit_text: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._on_exit_silent = on_exit_silent
        self._on_submit_text = on_submit_text
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._active = False
        self._state = "listening"
        self._status = "Escuchando"
        self._user_text = ""
        self._reply_text = ""
        self._streaming = False
        self._reply_expires_at = 0.0
        self._hovering_card = False
        self._phase = 0.0
        self._smoothed_level = 0.0
        self._pill_rect = QRectF()
        self._card_rect = QRectF()
        self._wave_rect = QRectF()
        self._mode_btn_rect = QRectF()
        self._type_btn_rect = QRectF()
        self._stop_btn_rect = QRectF()
        self._exit_btn_rect = QRectF()
        self._close_btn_rect = QRectF()
        self._hover_btn: str | None = None
        self._dragging = False
        self._drag_offset = QPoint()
        self._custom_anchor: tuple[int, int] | None = None
        self._custom_pos: tuple[int, int] | None = None
        self._closed = False
        self.composer = SkydiveQuickComposerWidget(on_submit=self._handle_composer_submit)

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
        self.setMouseTracking(True)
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

    @property
    def custom_position(self) -> tuple[int, int] | None:
        return self._custom_pos

    @property
    def action_mode(self) -> str:
        voice = getattr(self.runtime, "voice", None)
        raw = str(getattr(voice, "skydive_action_mode", "act") or "act").strip().lower()
        return "guide" if raw == "guide" else "act"

    def _is_mic_muted(self) -> bool:
        voice = getattr(self.runtime, "voice", None)
        gate = getattr(voice, "gate", None) if voice is not None else None
        return bool(getattr(gate, "muted", False)) if gate is not None else False

    def _handle_composer_submit(self, text: str) -> None:
        if self._on_submit_text is not None:
            self._on_submit_text(text)
            return
        lv = getattr(self.runtime, "live_voice", None)
        if lv is not None and hasattr(lv, "submit_text_command"):
            lv.submit_text_command(text)

    def toggle_quick_composer(self) -> bool:
        """Toggles the detached quick-type input capsule below the Skydive pill."""
        if self._closed:
            return False
        if not self._active:
            self._activate(status="Escuchando")
        if self.composer.isVisible():
            self.composer.hide()
            return False
        self.composer.open_below(self.x(), self.y(), self.width(), self.height())
        return True

    def _toggle_action_mode(self) -> str:
        nxt = "guide" if self.action_mode == "act" else "act"
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_action_mode"):
            chosen = voice.set_skydive_action_mode(nxt, event_bus=bus)
        else:
            if voice is not None:
                voice.skydive_action_mode = nxt
            chosen = nxt
        self._status = "Guía" if chosen == "guide" else "Escuchando"
        self.update()
        return chosen

    def _toggle_mic_mute(self) -> bool:
        voice = getattr(self.runtime, "voice", None)
        if voice is None or not hasattr(voice, "set_muted"):
            return False
        nxt = not self._is_mic_muted()
        voice.set_muted(nxt)
        self._status = "Mic silenciado" if nxt else "Escuchando"
        self.update()
        return nxt

    # ------------------------------------------------------------------ audio & waveform helpers
    def _read_mic_level(self) -> float:
        voice = getattr(self.runtime, "voice", None)
        gate = getattr(voice, "gate", None) if voice is not None else None
        raw = getattr(gate, "level", 0.0) if gate is not None else 0.0
        try:
            lvl = float(raw)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(lvl):
            return 0.0
        return max(0.0, min(1.0, lvl))

    def waveform_bar_heights(
        self,
        *,
        phase: float | None = None,
        mic_level: float | None = None,
    ) -> list[float]:
        """Returns 7 vertical bar heights (px) driven by mic level and current state."""
        cur_phase = self._phase if phase is None else float(phase)
        if mic_level is None:
            live = self._read_mic_level()
            lvl = self._smoothed_level if self._timer.isActive() else live
            lvl = max(live, lvl) if self._timer.isActive() else live
        else:
            lvl = max(0.0, min(1.0, float(mic_level)))

        heights: list[float] = []
        for idx, env in enumerate(_WAVE_ENVELOPE):
            if self._state == "stopped":
                heights.append(3.6)
                continue
            if self._state in ("thinking", "acting"):
                ripple = 0.5 + 0.5 * math.sin(cur_phase * 1.8 - idx * 0.72)
                heights.append(round(4.4 + env * (4.0 + ripple * 8.6), 2))
                continue
            if self._state in ("writing", "reply"):
                shimmer = 0.5 + 0.5 * math.sin(cur_phase * 2.2 + idx * 0.95)
                heights.append(round(4.2 + env * (3.2 + shimmer * 6.8), 2))
                continue

            # Listening state: live mic energy + subtle harmonic motion
            harmonic = 0.5 + 0.5 * (
                0.65 * math.sin(cur_phase * 2.1 + idx * 0.88)
                + 0.35 * math.cos(cur_phase * 3.3 - idx * 1.12)
            )
            idle_h = 3.8 + env * (2.0 + harmonic * 2.6)
            voice_boost = env * (lvl ** 0.78) * (7.5 + harmonic * 9.5)
            heights.append(round(min(22.0, idle_h + voice_boost), 2))
        return heights

    def _waveform_color(self) -> QColor:
        return QColor(_STATE_WAVE_COLORS.get(self._state, "#f8fafc"))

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

    def _screen_rect(self) -> tuple[int, int, int, int]:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return 0, 0, 1280, 720
        geo = screen.availableGeometry()
        if not geo.isValid() or geo.width() <= 0 or geo.height() <= 0:
            return 0, 0, 1280, 720
        return int(geo.left()), int(geo.top()), int(geo.width()), int(geo.height())

    def _screen_avail(self) -> tuple[int, int, int]:
        left, top, width, _height = self._screen_rect()
        return width, left + (width // 2), top

    def _compute_layout(self) -> tuple[int, int]:
        avail_w, _center_x, _top_y = self._screen_avail()
        max_allowed = max(240, min(self.MAX_WIDTH, avail_w - 48))
        if not self._reply_text:
            return min(self.COMPACT_WIDTH, max_allowed), self.COMPACT_HEIGHT

        body_font = QFont("Segoe UI", 10, QFont.Weight.Normal)
        fm = QFontMetricsF(body_font)
        display_txt = self._reply_text + (" ▍" if self._streaming else "")
        single_w = fm.horizontalAdvance(display_txt) + 44.0
        target_card_w = max(float(self.CARD_MIN_WIDTH), min(float(self.CARD_MAX_WIDTH), single_w))
        w = int(min(max_allowed, max(float(self.COMPACT_WIDTH), round(target_card_w + 12.0))))
        inner_w = float(max(140, w - 44))
        br = fm.boundingRect(
            QRectF(0.0, 0.0, inner_w, 320.0),
            int(Qt.TextFlag.TextWordWrap),
            display_txt,
        )
        card_top = float(self.CAPSULE_TOP + self.CAPSULE_HEIGHT + self.CARD_GAP)
        card_h = max(62.0, 11.0 + 19.0 + br.height() + 14.0)
        total_h = card_top + card_h + 6.0
        return w, int(max(self.MIN_EXPANDED_HEIGHT, min(self.MAX_EXPANDED_HEIGHT, round(total_h))))

    def _sync_geometry_and_visibility(self, *, should_show: bool) -> None:
        w, h = self._compute_layout()
        avail_left, avail_top, avail_w, avail_h = self._screen_rect()
        center_x = avail_left + (avail_w // 2)
        if self._custom_anchor is not None:
            anchor_cx, anchor_top_y = self._custom_anchor
            x = max(avail_left + 8, min(avail_left + avail_w - w - 8, anchor_cx - (w // 2)))
            y = max(avail_top + 4, min(avail_top + avail_h - h - 8, anchor_top_y))
            self._custom_pos = (x, y)
        else:
            x = center_x - (w // 2)
            y = avail_top + self.TOP_MARGIN
        self.setGeometry(x, y, w, h)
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
        self._status = status.strip()[:48] or "Escuchando"
        if text.strip():
            self._reply_text = text.strip()[:420]
            self._streaming = False
            self._reply_expires_at = ts + self.RESPONSE_TTL_S
        self._sync_geometry_and_visibility(should_show=True)

    def _deactivate(self) -> None:
        self._active = False
        self._state = "listening"
        self._status = "Escuchando"
        self._user_text = ""
        self._reply_text = ""
        self._streaming = False
        self._reply_expires_at = 0.0
        self._hover_btn = None
        self._hovering_card = False
        self._dragging = False
        if self.composer.isVisible():
            self.composer.hide()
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
                            self._status = "Escribiendo" if self._streaming else "Listo"
                            self._reply_expires_at = ts + self.RESPONSE_TTL_S
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "user":
                        if self._active:
                            u_txt = str(ev.get("text") or "").strip()[-90:]
                            if u_txt:
                                self._user_text = u_txt
                                if not self._streaming:
                                    self._state = "listening"
                                    self._status = "Escuchando"
                                # Keep compact pill if reply_text is empty — no user echo card
                                self._sync_geometry_and_visibility(should_show=True)
                    elif action == "status":
                        if self._active:
                            st_lbl = str(ev.get("status") or "").strip()[:48]
                            if st_lbl:
                                self._status = st_lbl
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "mode":
                        if self._active:
                            st_lbl = str(ev.get("status") or "").strip()[:48]
                            if st_lbl:
                                self._status = st_lbl
                            self.update()
                    elif action == "speed":
                        if self._active:
                            self.update()
                    elif action == "clear":
                        self._reply_text = ""
                        self._user_text = ""
                        self._streaming = False
                        self._reply_expires_at = 0.0
                        if self._active:
                            self._state = "listening"
                            self._status = "Escuchando"
                            self._sync_geometry_and_visibility(should_show=True)
                    continue

                if not self._active:
                    continue

                if topic == "agent.thinking":
                    if bool(ev.get("active")):
                        self._state = "thinking"
                        self._status = "Pensando"
                        self.update()
                    elif not self._streaming and self._state == "thinking":
                        self._state = "listening"
                        self._status = "Escuchando"
                        self.update()
                elif topic == "agent.cursor":
                    st_name = str(ev.get("state") or "idle").strip().lower()
                    lbl = str(ev.get("label") or "").strip()[:48]
                    if st_name != "idle":
                        self._state = "acting"
                        self._status = lbl or "Actuando"
                        self.update()
                    elif self._state == "acting":
                        self._state = "listening"
                        self._status = "Escuchando"
                        self.update()
                elif topic == "agent.safety_stop":
                    self._state = "stopped"
                    self._streaming = False
                    self._status = "Detenido"
                    self.update()
        except queue.Empty:
            pass
        return changed

    def expire_reply_if_needed(self, *, now: float | None = None) -> bool:
        if not self._active or self._streaming or not self._reply_text or self._hovering_card:
            return False
        ts = time.monotonic() if now is None else float(now)
        if self._reply_expires_at > 0.0 and ts >= self._reply_expires_at:
            self._reply_text = ""
            self._user_text = ""
            self._reply_expires_at = 0.0
            self._state = "listening"
            self._status = "Escuchando"
            self._sync_geometry_and_visibility(should_show=True)
            return True
        return False

    # ------------------------------------------------------------------ control actions
    def _trigger_stop_action(self) -> None:
        self._state = "stopped"
        self._streaming = False
        self._status = "Detenido"
        try:
            from jarvis.tools.visual_agent import trigger_visual_safety_stop

            trigger_visual_safety_stop(event_bus=None)
        except Exception:
            pass
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.safety_stop", {"source": "skydive_bar"})
            bus.publish("agent.guidance", {"action": "clear"})
        self.update()

    def _trigger_exit_silent_action(self) -> None:
        if self._on_exit_silent is not None:
            self._on_exit_silent()
            return
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_silent_mode"):
            voice.set_skydive_silent_mode(False, event_bus=bus, source="bar_click")

    def _hit_test_button(self, pos: QPointF) -> str | None:
        if self._wave_rect.contains(pos):
            return "mic"
        if self._mode_btn_rect.contains(pos):
            return "mode"
        if self._type_btn_rect.contains(pos):
            return "type"
        if self._stop_btn_rect.contains(pos):
            return "stop"
        if self._exit_btn_rect.contains(pos):
            return "exit"
        if self._close_btn_rect.contains(pos):
            return "close"
        return None

    # ------------------------------------------------------------------ Qt lifecycle
    def _tick(self) -> None:
        self._phase = (self._phase + 0.22) % (math.tau * 100.0)
        live = self._read_mic_level()
        self._smoothed_level = 0.42 * self._smoothed_level + 0.58 * live
        if self._smoothed_level < 0.004 and live == 0.0:
            self._smoothed_level = 0.0
        self.process_pending_events()
        if not self._active or self._closed:
            self._timer.stop()
            return
        self.expire_reply_if_needed()
        if self.isVisible():
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            if self._wave_rect.contains(pos):
                self._toggle_mic_mute()
                event.accept()
                return
            if self._mode_btn_rect.contains(pos):
                self._toggle_action_mode()
                event.accept()
                return
            if self._type_btn_rect.contains(pos):
                self.toggle_quick_composer()
                event.accept()
                return
            if self._stop_btn_rect.contains(pos):
                self._trigger_stop_action()
                event.accept()
                return
            if self._exit_btn_rect.contains(pos):
                self._trigger_exit_silent_action()
                event.accept()
                return
            if self._close_btn_rect.contains(pos):
                self._deactivate()
                event.accept()
                return
            if self._pill_rect.isEmpty() or self._pill_rect.contains(pos):
                self._dragging = True
                self._drag_offset = event.globalPosition().toPoint() - self.pos()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._dragging and bool(event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            avail_left, avail_top, avail_w, avail_h = self._screen_rect()
            clamped_x = max(avail_left + 8, min(avail_left + avail_w - self.width() - 8, target.x()))
            clamped_y = max(avail_top + 4, min(avail_top + avail_h - self.height() - 8, target.y()))
            self.move(clamped_x, clamped_y)
            self._custom_pos = (clamped_x, clamped_y)
            self._custom_anchor = (clamped_x + (self.width() // 2), clamped_y)
            event.accept()
            return

        self._hovering_card = (not self._card_rect.isEmpty()) and self._card_rect.contains(event.position())
        hit = self._hit_test_button(event.position())
        if hit != self._hover_btn:
            self._hover_btn = hit
            if hit is not None:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            elif self._pill_rect.contains(event.position()):
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            hit = self._hit_test_button(event.position())
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if hit is not None
                else Qt.CursorShape.OpenHandCursor
            )
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hovering_card = False
        if self._hover_btn is not None:
            self._hover_btn = None
            self.update()
        if not self._dragging:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().leaveEvent(event)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if not self._closed:
            self._closed = True
            self._active = False
            self._timer.stop()
            self.composer.close()
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and hasattr(bus, "unsubscribe"):
                for sub_id in self._sub_ids:
                    try:
                        bus.unsubscribe(sub_id)
                    except Exception:
                        pass
                self._sub_ids.clear()
        super().closeEvent(event)

    # ------------------------------------------------------------------ vector icon painters
    def _draw_stop_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        is_stopped = self._state == "stopped"
        bg_col = (
            QColor(248, 113, 113, 56)
            if (hovered or is_stopped)
            else QColor(255, 255, 255, 14)
        )
        rim_col = (
            QColor(248, 113, 113, 120)
            if (hovered or is_stopped)
            else QColor(255, 255, 255, 24)
        )
        p.setBrush(bg_col)
        p.setPen(QPen(rim_col, 0.9))
        p.drawEllipse(rect)

        sq = 7.4
        c = rect.center()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#f87171") if (hovered or is_stopped) else QColor("#fca5a5"))
        p.drawRoundedRect(QRectF(c.x() - sq * 0.5, c.y() - sq * 0.5, sq, sq), 1.8, 1.8)

    def _draw_speaker_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        p.setBrush(QColor(255, 255, 255, 34) if hovered else QColor(255, 255, 255, 14))
        p.setPen(QPen(QColor(255, 255, 255, 52) if hovered else QColor(255, 255, 255, 24), 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#f8fafc") if hovered else QColor("#cbd5e1")
        # Speaker cone polygon
        cone = QPainterPath()
        cone.moveTo(c.x() - 5.2, c.y() - 2.0)
        cone.lineTo(c.x() - 2.8, c.y() - 2.0)
        cone.lineTo(c.x() - 0.2, c.y() - 4.4)
        cone.lineTo(c.x() - 0.2, c.y() + 4.4)
        cone.lineTo(c.x() - 2.8, c.y() + 2.0)
        cone.lineTo(c.x() - 5.2, c.y() + 2.0)
        cone.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        p.drawPath(cone)

        # Two crisp sound arcs
        arc_pen = QPen(fg, 1.25, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(arc_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(QRectF(c.x() - 1.2, c.y() - 2.7, 4.4, 5.4), -48 * 16, 96 * 16)
        p.drawArc(QRectF(c.x() - 1.6, c.y() - 4.4, 7.2, 8.8), -45 * 16, 90 * 16)

    def _draw_type_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        is_open = self.composer.isVisible()
        bg = QColor(56, 189, 248, 52) if (hovered or is_open) else QColor(255, 255, 255, 14)
        rim = QColor(56, 189, 248, 128) if (hovered or is_open) else QColor(255, 255, 255, 24)
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#e0f2fe") if (hovered or is_open) else QColor("#cbd5e1")
        p.setPen(QPen(fg, 1.15))
        p.setBrush(Qt.BrushStyle.NoBrush)
        kb_rect = QRectF(c.x() - 5.6, c.y() - 3.6, 11.2, 7.2)
        p.drawRoundedRect(kb_rect, 1.4, 1.4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        for dx in (-3.2, -1.1, 1.1, 3.2):
            p.drawRect(QRectF(c.x() + dx - 0.55, c.y() - 1.5, 1.1, 1.1))
        p.drawRoundedRect(QRectF(c.x() - 3.2, c.y() + 0.9, 6.4, 1.15), 0.55, 0.55)

    def _draw_close_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        p.setBrush(QColor(255, 255, 255, 34) if hovered else QColor(255, 255, 255, 14))
        p.setPen(QPen(QColor(255, 255, 255, 52) if hovered else QColor(255, 255, 255, 24), 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        d = 3.6
        p.setPen(
            QPen(
                QColor("#f8fafc") if hovered else QColor("#94a3b8"),
                1.45,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
            )
        )
        p.drawLine(QPointF(c.x() - d, c.y() - d), QPointF(c.x() + d, c.y() + d))
        p.drawLine(QPointF(c.x() + d, c.y() - d), QPointF(c.x() - d, c.y() + d))

    # ------------------------------------------------------------------ rendering
    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        if not self._active:
            return
        p = QPainter(self)
        try:
            self.render_bar(p, float(self.width()), float(self.height()), phase=self._phase)
        finally:
            p.end()

    def _render_capsule(
        self,
        p: QPainter,
        pill_rect: QRectF,
        cur_phase: float,
    ) -> None:
        rad = pill_rect.height() * 0.5
        self._pill_rect = pill_rect

        # Tight ambient elevation shadow (never bleeds into the 8px transparent gap below)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 70))
        p.drawRoundedRect(pill_rect.adjusted(-1.0, 0.5, 1.0, 1.2), rad + 0.5, rad + 0.5)

        # Frosted charcoal glass capsule surface
        grad = QLinearGradient(pill_rect.left(), pill_rect.top(), pill_rect.left(), pill_rect.bottom())
        grad.setColorAt(0.0, QColor(24, 27, 37, 236))
        grad.setColorAt(1.0, QColor(16, 18, 26, 232))
        p.setBrush(grad)
        p.setPen(QPen(QColor(255, 255, 255, 36), 1.0))
        p.drawRoundedRect(pill_rect, rad, rad)

        # Whisper-thin top specular highlight
        p.setPen(QPen(QColor(255, 255, 255, 20), 0.9))
        p.drawLine(
            QPointF(pill_rect.left() + rad, pill_rect.top() + 1.0),
            QPointF(pill_rect.right() - rad, pill_rect.top() + 1.0),
        )

        cy = pill_rect.center().y()

        # Left: live 7-bar animated audio waveform (clickable to mute/unmute mic)
        mic_muted = self._is_mic_muted()
        bar_heights = [3.2] * 7 if mic_muted else self.waveform_bar_heights(phase=cur_phase)
        wave_col = QColor("#64748b") if mic_muted else self._waveform_color()
        bar_w = 2.4
        bar_gap = 3.0
        wave_x = pill_rect.left() + 14.0
        p.setPen(Qt.PenStyle.NoPen)
        for idx, bh in enumerate(bar_heights):
            bx = wave_x + idx * (bar_w + bar_gap)
            alpha = int(160 + 80 * _WAVE_ENVELOPE[idx]) if mic_muted else int(175 + 80 * _WAVE_ENVELOPE[idx])
            col = QColor(wave_col.red(), wave_col.green(), wave_col.blue(), alpha)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(bx, cy - bh * 0.5, bar_w, bh), bar_w * 0.5, bar_w * 0.5)

        wave_right = wave_x + len(bar_heights) * bar_w + (len(bar_heights) - 1) * bar_gap
        self._wave_rect = QRectF(wave_x - 6.0, pill_rect.top(), (wave_right - wave_x) + 10.0, pill_rect.height())

        # Right: subtle circular controls (⌨ Type, ■ Stop, 🔊 Voice/Exit, ✕ Close)
        btn_d = 23.0
        btn_gap = 4.0
        right_pad = 9.0
        close_x = pill_rect.right() - right_pad - btn_d
        exit_x = close_x - btn_gap - btn_d
        stop_x = exit_x - btn_gap - btn_d
        type_x = stop_x - btn_gap - btn_d
        btn_y = cy - btn_d * 0.5

        self._type_btn_rect = QRectF(type_x, btn_y, btn_d, btn_d)
        self._stop_btn_rect = QRectF(stop_x, btn_y, btn_d, btn_d)
        self._exit_btn_rect = QRectF(exit_x, btn_y, btn_d, btn_d)
        self._close_btn_rect = QRectF(close_x, btn_y, btn_d, btn_d)

        # Hairline divider between mode badge and controls
        div_x = type_x - 7.0
        p.setPen(QPen(QColor(255, 255, 255, 24), 1.0))
        p.drawLine(QPointF(div_x, cy - 8.5), QPointF(div_x, cy + 8.5))

        self._draw_type_icon(p, self._type_btn_rect, hovered=(self._hover_btn == "type"))
        self._draw_stop_icon(p, self._stop_btn_rect, hovered=(self._hover_btn == "stop"))
        self._draw_speaker_icon(p, self._exit_btn_rect, hovered=(self._hover_btn == "exit"))
        self._draw_close_icon(p, self._close_btn_rect, hovered=(self._hover_btn == "close"))

        # Interactive Act/Guide pill right before divider
        mode_lbl = "Guía" if self.action_mode == "guide" else "Act"
        mode_font = QFont("Segoe UI")
        mode_font.setPointSizeF(7.6)
        mode_font.setWeight(QFont.Weight.DemiBold)
        mode_w = max(32.0, QFontMetricsF(mode_font).horizontalAdvance(mode_lbl) + 12.0)
        mode_h = 19.0
        mode_rect = QRectF(div_x - 6.0 - mode_w, cy - mode_h * 0.5, mode_w, mode_h)
        self._mode_btn_rect = mode_rect
        is_guide = self.action_mode == "guide"
        m_bg = (
            QColor(168, 85, 247, 72 if self._hover_btn == "mode" else 48)
            if is_guide
            else QColor(56, 189, 248, 60 if self._hover_btn == "mode" else 34)
        )
        m_rim = QColor(192, 132, 252, 135) if is_guide else QColor(125, 211, 252, 115)
        p.setBrush(m_bg)
        p.setPen(QPen(m_rim, 0.9))
        p.drawRoundedRect(mode_rect, mode_h * 0.5, mode_h * 0.5)
        p.setFont(mode_font)
        p.setPen(QColor("#f5f3ff") if is_guide else QColor("#e0f2fe"))
        p.drawText(mode_rect, int(Qt.AlignmentFlag.AlignCenter), mode_lbl)

        # Center: minimal "Skydive" + muted status dot + short status
        title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        title_txt = "Skydive"
        title_w = QFontMetricsF(title_font).horizontalAdvance(title_txt)
        tx = wave_right + 10.0
        p.setFont(title_font)
        p.setPen(QColor("#f8fafc"))
        p.drawText(
            QRectF(tx, cy - 10.0, title_w + 3.0, 20.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            title_txt,
        )

        dot_x = tx + title_w + 7.5
        dot_col = QColor("#64748b") if mic_muted else QColor(_STATE_DOT_COLORS.get(self._state, "#e2e8f0"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(dot_x, cy), 2.3, 2.3)

        st_x = dot_x + 6.0
        st_w = max(8.0, mode_rect.left() - st_x - 6.0)
        if st_w >= 28.0:
            st_font = QFont("Segoe UI")
            st_font.setPointSizeF(8.5)
            st_font.setWeight(QFont.Weight.Normal)
            p.setFont(st_font)
            p.setPen(QColor("#94a3b8"))
            elided = QFontMetricsF(st_font).elidedText(
                self._status,
                Qt.TextElideMode.ElideRight,
                st_w,
            )
            p.drawText(
                QRectF(st_x, cy - 10.0, st_w, 20.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

    def _render_response_card(
        self,
        p: QPainter,
        card_rect: QRectF,
        cur_phase: float,
    ) -> None:
        self._card_rect = card_rect
        rad = 16.0
        pulse = 0.5 + 0.5 * math.sin(cur_phase)

        # Soft downward-only drop shadow (preserves clean transparent gap above card)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 78))
        p.drawRoundedRect(card_rect.adjusted(-1.0, 2.0, 1.0, 4.0), rad, rad)

        # Frosted dark popover card
        grad = QLinearGradient(card_rect.left(), card_rect.top(), card_rect.left(), card_rect.bottom())
        grad.setColorAt(0.0, QColor(20, 22, 32, 232))
        grad.setColorAt(1.0, QColor(14, 16, 24, 228))
        p.setBrush(grad)
        p.setPen(QPen(QColor(255, 255, 255, 28), 1.0))
        p.drawRoundedRect(card_rect, rad, rad)

        # Subtle top inner highlight
        p.setPen(QPen(QColor(255, 255, 255, 16), 0.9))
        p.drawLine(
            QPointF(card_rect.left() + rad, card_rect.top() + 1.0),
            QPointF(card_rect.right() - rad, card_rect.top() + 1.0),
        )

        inner_x = card_rect.left() + 16.0
        inner_w = max(100.0, card_rect.width() - 32.0)

        # Subtle top-left eyebrow: breathing dot + muted "NOVA"
        eye_cy = card_rect.top() + 16.5
        dot_col = QColor(_STATE_DOT_COLORS.get(self._state, "#34d399"))
        if self._state == "listening":
            dot_col = QColor("#34d399")
        p.setPen(Qt.PenStyle.NoPen)
        halo_alpha = int(42 + pulse * 48)
        p.setBrush(QColor(dot_col.red(), dot_col.green(), dot_col.blue(), halo_alpha))
        p.drawEllipse(QPointF(inner_x + 3.5, eye_cy), 5.2, 5.2)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(inner_x + 3.5, eye_cy), 2.7, 2.7)

        eye_font = QFont("Segoe UI")
        eye_font.setPointSizeF(7.5)
        eye_font.setWeight(QFont.Weight.DemiBold)
        eye_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 108.0)
        p.setFont(eye_font)
        p.setPen(QColor("#94a3b8"))
        eye_txt = "NOVA · escribiendo" if self._streaming else "NOVA"
        p.drawText(
            QRectF(inner_x + 12.0, eye_cy - 8.0, inner_w - 12.0, 16.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            eye_txt,
        )

        # Crisp wrapped NOVA response text (NEVER renders "Tú: ..." inside the card)
        body_y = card_rect.top() + 28.0
        body_h = max(18.0, card_rect.bottom() - body_y - 10.0)
        r_font = QFont("Segoe UI", 10, QFont.Weight.Normal)
        p.setFont(r_font)
        p.setPen(QColor("#f8fafc"))
        cursor_mark = " ▍" if (self._streaming and pulse > 0.35) else ""
        p.drawText(
            QRectF(inner_x, body_y, inner_w, body_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
            self._reply_text + cursor_mark,
        )

    def render_bar(
        self,
        p: QPainter,
        view_w: float,
        view_h: float,
        *,
        phase: float | None = None,
    ) -> None:
        """Draws the top Skydive capsule and optional detached response card."""
        if view_w <= 20.0 or view_h <= 20.0:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        cur_phase = self._phase if phase is None else float(phase)

        # 1. Top minimalist capsule pill, horizontally centered
        pill_h = min(float(self.CAPSULE_HEIGHT), max(28.0, view_h - 2.0))
        pill_w = min(max(180.0, view_w - 4.0), float(self.CAPSULE_WIDTH))
        pill_x = (view_w - pill_w) * 0.5
        pill_y = float(self.CAPSULE_TOP)
        pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)
        self._render_capsule(p, pill_rect, cur_phase)

        # 2. Detached floating response card (8px transparent gap below capsule, reply_text only)
        card_top = pill_rect.bottom() + float(self.CARD_GAP)
        if self._reply_text and (view_h - card_top) >= 36.0:
            card_w = min(view_w - 8.0, float(self.CARD_MAX_WIDTH))
            card_x = (view_w - card_w) * 0.5
            card_h = max(34.0, view_h - card_top - 5.0)
            card_rect = QRectF(card_x, card_top, card_w, card_h)
            self._render_response_card(p, card_rect, cur_phase)
        else:
            self._card_rect = QRectF()

        p.restore()
