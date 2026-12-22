from __future__ import annotations

import ctypes
import math
import os
import queue
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import QHBoxLayout, QInputDialog, QLineEdit, QMenu, QWidget

from jarvis.ui.minimal_orb import draw_red_skydive_badge

_STATE_WAVE_COLORS: dict[str, str] = {
    "listening": "#f8fafc",
    "thinking": "#a5b4fc",
    "acting": "#a5b4fc",
    "writing": "#34d399",
    "reply": "#34d399",
    "paused": "#fbbf24",
    "stopped": "#f87171",
}

_STATE_DOT_COLORS: dict[str, str] = {
    "listening": "#10b981",
    "thinking": "#6366f1",
    "acting": "#6366f1",
    "writing": "#10b981",
    "reply": "#10b981",
    "paused": "#f59e0b",
    "stopped": "#ef4444",
}

_WAVE_ENVELOPE: tuple[float, ...] = (0.42, 0.70, 0.92, 1.00, 0.92, 0.70, 0.42)


class GlobalSkydiveHotkeyListener(QWidget):
    """Lightweight Windows global summon hotkey (Ctrl+Space / Alt+Space / Ctrl+Shift+Space), Ctrl+Shift+D, Ctrl+Shift+C, Ctrl+Shift+X."""

    VALID_SUMMON_HOTKEYS: tuple[str, ...] = ("ctrl+space", "alt+space", "ctrl+shift+space")

    triggered = Signal()
    stop_triggered = Signal()
    toggle_input_triggered = Signal()
    clear_guidance_triggered = Signal()

    def __init__(self, parent: QWidget | None = None, *, summon_hotkey: str = "ctrl+space") -> None:
        super().__init__(parent)
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._summon_hotkey = self._normalize_summon_hotkey(summon_hotkey)

    @classmethod
    def _normalize_summon_hotkey(cls, combo: str) -> str:
        norm = str(combo or "ctrl+space").strip().lower().replace(" ", "")
        return norm if norm in cls.VALID_SUMMON_HOTKEYS else "ctrl+space"

    @property
    def summon_hotkey(self) -> str:
        return self._summon_hotkey

    def set_summon_hotkey(self, combo: str) -> str:
        self._summon_hotkey = self._normalize_summon_hotkey(combo)
        return self._summon_hotkey

    @staticmethod
    def _matches_summon_hotkey(
        preset: str,
        *,
        ctrl_down: bool,
        shift_down: bool,
        alt_down: bool,
        space_down: bool,
    ) -> bool:
        if not space_down:
            return False
        if preset == "alt+space":
            return alt_down and not ctrl_down and not shift_down
        if preset == "ctrl+shift+space":
            return ctrl_down and shift_down and not alt_down
        return ctrl_down and not shift_down and not alt_down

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
        prev_summon = False
        prev_stop = False
        prev_toggle_input = False
        prev_clear_guide = False
        while not self._stop_evt.is_set():
            try:
                ctrl_down = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
                shift_down = bool(user32.GetAsyncKeyState(0x10) & 0x8000)
                alt_down = bool(user32.GetAsyncKeyState(0x12) & 0x8000)
                space_down = bool(user32.GetAsyncKeyState(0x20) & 0x8000)
                x_down = bool(user32.GetAsyncKeyState(0x58) & 0x8000)
                d_down = bool(user32.GetAsyncKeyState(0x44) & 0x8000)
                c_down = bool(user32.GetAsyncKeyState(0x43) & 0x8000)
                summon_combo = self._matches_summon_hotkey(
                    self._summon_hotkey,
                    ctrl_down=ctrl_down,
                    shift_down=shift_down,
                    alt_down=alt_down,
                    space_down=space_down,
                )
                stop_combo = ctrl_down and shift_down and x_down
                toggle_input_combo = ctrl_down and shift_down and d_down
                clear_guide_combo = ctrl_down and shift_down and c_down
                if summon_combo and not prev_summon:
                    try:
                        self.triggered.emit()
                    except RuntimeError:
                        return
                if stop_combo and not prev_stop:
                    try:
                        self.stop_triggered.emit()
                    except RuntimeError:
                        return
                if toggle_input_combo and not prev_toggle_input:
                    try:
                        self.toggle_input_triggered.emit()
                    except RuntimeError:
                        return
                if clear_guide_combo and not prev_clear_guide:
                    try:
                        self.clear_guidance_triggered.emit()
                    except RuntimeError:
                        return
                prev_summon = summon_combo
                prev_stop = stop_combo
                prev_toggle_input = toggle_input_combo
                prev_clear_guide = clear_guide_combo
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
        pal = self.input.palette()
        pal.setColor(QPalette.ColorRole.Text, QColor("#0f172a"))
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor("#64748b"))
        self.input.setPalette(pal)
        self.input.setStyleSheet(
            "QLineEdit {"
            " background: transparent;"
            " border: none;"
            " color: #0f172a;"
            " font-family: 'Segoe UI';"
            " font-size: 13px;"
            " selection-background-color: #bae6fd;"
            " selection-color: #0f172a;"
            "}"
        )
        self.input.returnPressed.connect(self._handle_submit)
        lay.addWidget(self.input)

    def reposition_below(self, anchor_x: int, anchor_y: int, anchor_w: int, anchor_h: int) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            left, top, width, height = geo.left(), geo.top(), geo.width(), geo.height()
        else:
            left, top, width, height = 0, 0, 1280, 720
        x = max(left + 8, min(left + width - self.WIDTH - 8, anchor_x + (anchor_w - self.WIDTH) // 2))
        y = max(top + 8, min(top + height - self.HEIGHT - 8, anchor_y + anchor_h + 8))
        self.setGeometry(x, y, self.WIDTH, self.HEIGHT)

    def open_below(self, anchor_x: int, anchor_y: int, anchor_w: int, anchor_h: int) -> None:
        self.reposition_below(anchor_x, anchor_y, anchor_w, anchor_h)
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
        p.setBrush(QColor(15, 23, 42, 24))
        p.drawRoundedRect(rect.adjusted(-1.0, 1.0, 1.0, 2.0), rad, rad)
        grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        grad.setColorAt(0.0, QColor(255, 255, 255, 246))
        grad.setColorAt(1.0, QColor(246, 248, 252, 242))
        p.setBrush(grad)
        p.setPen(QPen(QColor(15, 23, 42, 30), 1.0))
        p.drawRoundedRect(rect, rad, rad)
        p.setPen(QPen(QColor(255, 255, 255, 220), 0.9))
        p.drawLine(
            QPointF(rect.left() + rad, rect.top() + 1.0),
            QPointF(rect.right() - rad, rect.top() + 1.0),
        )
        p.end()


class SkydiveFloatingBarWidget(QWidget):
    """Authentic OpenAI Skydive floating HUD: frosted white capsule + detached white response card."""

    TICK_MS = 60
    RESPONSE_TTL_S = 18.0
    MINIMAL_ICON_WIDTH = 136
    MINIMAL_ICON_HEIGHT = 104
    AUTO_COLLAPSE_DELAY_S = 1.1
    CAPSULE_WIDTH = 392
    CAPSULE_HEIGHT = 42
    CAPSULE_TOP = 1
    CARD_GAP = 8
    CARD_MIN_WIDTH = 340
    CARD_MAX_WIDTH = 468
    COMPACT_WIDTH = 400
    COMPACT_HEIGHT = 44
    MAX_WIDTH = 480
    MIN_EXPANDED_HEIGHT = 110
    MAX_EXPANDED_HEIGHT = 188
    TOP_MARGIN = 14

    _wake_signal = Signal()

    def __init__(
        self,
        runtime: Any,
        *,
        minimal_dock: bool = False,
        on_exit_silent: Callable[[], None] | None = None,
        on_submit_text: Callable[[str], None] | None = None,
        on_open_panel: Callable[[], None] | None = None,
        on_open_url: Callable[[str], None] | None = None,
        on_hotkey_changed: Callable[[str], None] | None = None,
        on_edit_instructions: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._minimal_dock = bool(minimal_dock)
        self._expanded = not self._minimal_dock
        self._hover_collapse_deadline: float = 0.0
        self._pinned_open: bool = False
        self._on_exit_silent = on_exit_silent
        self._on_submit_text = on_submit_text
        self._on_open_panel = on_open_panel
        self._on_open_url = on_open_url
        self._on_hotkey_changed = on_hotkey_changed
        self._on_edit_instructions = on_edit_instructions
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._active = False
        self._state = "listening"
        self._paused = False
        self._status = "Escuchando"
        self._user_text = ""
        self._reply_text = ""
        self._sources: list[dict[str, str]] = []
        self._source_rects: list[tuple[QRectF, str]] = []
        self._streaming = False
        self._reply_expires_at = 0.0
        self._hovering_card = False
        self._hovering_widget = False
        self._phase = 0.0
        self._smoothed_level = 0.0
        self._pill_rect = QRectF()
        self._badge_rect = QRectF()
        self._card_rect = QRectF()
        self._card_header_rect = QRectF()
        self._card_dismiss_rect = QRectF()
        self._wave_rect = QRectF()
        self._mode_btn_rect = QRectF()
        self._type_btn_rect = QRectF()
        self._stop_btn_rect = QRectF()
        self._exit_btn_rect = QRectF()
        self._close_btn_rect = QRectF()
        self._div_x = 0.0
        self._hover_btn: str | None = None
        self._dragging = False
        self._pressed_on_collapsed = False
        self._drag_moved = False
        self._drag_start_global = QPoint()
        self._drag_offset = QPoint()
        self._custom_anchor: tuple[int, int] | None = None
        self._custom_pos: tuple[int, int] | None = None
        self._last_menu: QMenu | None = None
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
        init_w, init_h = (
            (self.MINIMAL_ICON_WIDTH, self.MINIMAL_ICON_HEIGHT)
            if self._minimal_dock
            else (self.COMPACT_WIDTH, self.COMPACT_HEIGHT)
        )
        self.resize(init_w, init_h)
        self._layout_rects(float(init_w), float(init_h))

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
                "agent.redirecting",
                "agent.paused",
                "agent.guidance_interaction",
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
    def sources(self) -> list[dict[str, str]]:
        return [dict(item) for item in self._sources]

    @property
    def source_hit_rects(self) -> list[tuple[QRectF, str]]:
        return list(self._source_rects)

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def skydive_hotkey(self) -> str:
        voice = getattr(self.runtime, "voice", None)
        raw = str(getattr(voice, "skydive_hotkey", "ctrl+space") or "ctrl+space")
        return GlobalSkydiveHotkeyListener._normalize_summon_hotkey(raw)

    @property
    def skydive_custom_instructions(self) -> str:
        voice = getattr(self.runtime, "voice", None)
        return str(getattr(voice, "skydive_custom_instructions", "") or "").strip()[:600]

    @staticmethod
    def _is_safe_source_url(url: str) -> bool:
        raw = str(url or "").strip()
        low = raw.lower()
        if low.startswith("https://") and len(raw) > 10:
            return True
        if (low.startswith("http://127.0.0.1") or low.startswith("http://localhost")) and len(raw) > 16:
            return True
        return False

    @classmethod
    def _normalize_sources(cls, raw: Any) -> list[dict[str, str]]:
        if not isinstance(raw, list):
            return []
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not cls._is_safe_source_url(url) or url in seen:
                continue
            seen.add(url)
            title = str(item.get("title") or "").strip()
            if not title:
                parsed = urlparse(url)
                title = (parsed.netloc or url).replace("www.", "")
            out.append({"title": title[:32], "url": url})
            if len(out) >= 4:
                break
        return out

    def _open_source_url(self, url: str) -> bool:
        clean_url = str(url or "").strip()
        if not self._is_safe_source_url(clean_url):
            return False
        if self._on_open_url is not None:
            self._on_open_url(clean_url)
            return True
        return bool(QDesktopServices.openUrl(QUrl(clean_url)))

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
    def minimal_dock(self) -> bool:
        return self._minimal_dock

    @property
    def is_collapsed(self) -> bool:
        return (
            self._minimal_dock
            and not self._expanded
            and not self._reply_text
            and not self.composer.isVisible()
        )

    @property
    def action_mode(self) -> str:
        voice = getattr(self.runtime, "voice", None)
        raw = str(getattr(voice, "skydive_action_mode", "act") or "act").strip().lower()
        return "guide" if raw == "guide" else "act"

    @property
    def skydive_speed(self) -> str:
        voice = getattr(self.runtime, "voice", None)
        raw = str(getattr(voice, "skydive_speed", "turbo") or "turbo").strip().lower()
        if raw in ("normal", "fast", "turbo"):
            return raw
        return "turbo"

    def _is_mic_muted(self) -> bool:
        voice = getattr(self.runtime, "voice", None)
        gate = getattr(voice, "gate", None) if voice is not None else None
        return bool(getattr(gate, "muted", False)) if gate is not None else False

    def expand_bar(self, *, now: float | None = None) -> None:
        """Expands the minimal Skydive icon into the full capsule, preserving anchor."""
        self._expanded = True
        self._hover_collapse_deadline = 0.0
        if not self._active:
            self._activate(status=self._status, now=now)
            return
        self._sync_geometry_and_visibility(should_show=True)

    def set_minimal_dock(self, enabled: bool) -> bool:
        target = bool(enabled)
        self._minimal_dock = target
        self._hover_collapse_deadline = 0.0
        if not target:
            self._expanded = True
        elif not self._reply_text and not self.composer.isVisible() and not self._pinned_open:
            self._expanded = False
        self._sync_geometry_and_visibility(should_show=self._active)
        return self._minimal_dock

    def _set_minimal_dock_pref(self, enabled: bool) -> bool:
        target = bool(enabled)
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_minimal_icon"):
            chosen = bool(voice.set_skydive_minimal_icon(target, event_bus=bus))
        else:
            if voice is not None:
                voice.skydive_minimal_icon = target
            chosen = target
        return self.set_minimal_dock(chosen)

    def _handle_composer_submit(self, text: str) -> None:
        if (
            self._minimal_dock
            and not self._hovering_widget
            and not self._reply_text
            and not self._pinned_open
        ):
            self._hover_collapse_deadline = time.monotonic() + self.AUTO_COLLAPSE_DELAY_S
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
        self._expanded = True
        self._hover_collapse_deadline = 0.0
        if not self._active:
            self._activate(status="Escuchando")
        else:
            self._sync_geometry_and_visibility(should_show=True)
        if self.composer.isVisible():
            self.composer.hide()
            if (
                self._minimal_dock
                and not self._hovering_widget
                and not self._reply_text
                and not self._pinned_open
            ):
                self._hover_collapse_deadline = time.monotonic() + self.AUTO_COLLAPSE_DELAY_S
            return False
        self.composer.open_below(self.x(), self.y(), self.width(), self.height())
        return True

    def _set_action_mode(self, mode: str) -> str:
        target = "guide" if str(mode or "").strip().lower() == "guide" else "act"
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_action_mode"):
            chosen = voice.set_skydive_action_mode(target, event_bus=bus)
        else:
            if voice is not None:
                voice.skydive_action_mode = target
            chosen = target
        self._status = "Guía" if chosen == "guide" else "Escuchando"
        self._layout_rects(float(self.width()), float(self.height()))
        self.update()
        return chosen

    def _toggle_action_mode(self) -> str:
        return self._set_action_mode("guide" if self.action_mode == "act" else "act")

    def _set_skydive_speed(self, speed: str) -> str:
        target = str(speed or "turbo").strip().lower()
        if target not in ("normal", "fast", "turbo"):
            target = "turbo"
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_speed"):
            chosen = voice.set_skydive_speed(target, event_bus=bus)
        else:
            if voice is not None:
                voice.skydive_speed = target
            chosen = target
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
            if self._state == "paused":
                heights.append(4.0)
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
        if self.is_collapsed:
            return self.MINIMAL_ICON_WIDTH, self.MINIMAL_ICON_HEIGHT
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
        sources_extra = 28.0 if self._sources else 0.0
        card_h = max(62.0, 11.0 + 19.0 + br.height() + 14.0 + sources_extra)
        total_h = card_top + card_h + 6.0
        return w, int(max(self.MIN_EXPANDED_HEIGHT, min(self.MAX_EXPANDED_HEIGHT, round(total_h))))

    def _layout_rects(self, view_w: float, view_h: float) -> None:
        """Deterministically computes pill, button, card, header, and dismiss hitboxes."""
        if view_w <= 20.0 or view_h <= 20.0:
            self._pill_rect = QRectF()
            self._badge_rect = QRectF()
            self._card_rect = QRectF()
            self._card_header_rect = QRectF()
            self._card_dismiss_rect = QRectF()
            self._source_rects = []
            self._wave_rect = QRectF()
            self._mode_btn_rect = QRectF()
            self._type_btn_rect = QRectF()
            self._stop_btn_rect = QRectF()
            self._exit_btn_rect = QRectF()
            self._close_btn_rect = QRectF()
            self._div_x = 0.0
            return

        if self.is_collapsed:
            # Top/center red 7-lobed scalloped badge (~64x64 visual inside 68x68 box)
            badge_d = min(68.0, max(36.0, min(view_w - 16.0, view_h * 0.65)))
            badge_x = (view_w - badge_d) * 0.5
            badge_y = max(2.0, (view_h - (badge_d + 28.0)) * 0.25)
            self._badge_rect = QRectF(badge_x, badge_y, badge_d, badge_d)

            # Frosted status + Stop pill directly below, tucked slightly under the bottom scallop
            pill_w = min(max(96.0, view_w - 8.0), 128.0)
            pill_h = min(34.0, max(26.0, view_h * 0.33))
            pill_x = (view_w - pill_w) * 0.5
            pill_y = min(view_h - pill_h - 5.0, badge_y + badge_d - 9.0)
            self._pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)

            stop_d = min(24.0, max(18.0, pill_h - 10.0))
            stop_x = self._pill_rect.right() - 5.0 - stop_d
            stop_y = self._pill_rect.center().y() - stop_d * 0.5
            self._stop_btn_rect = QRectF(stop_x, stop_y, stop_d, stop_d)

            self._card_rect = QRectF()
            self._card_header_rect = QRectF()
            self._card_dismiss_rect = QRectF()
            self._source_rects = []
            self._wave_rect = QRectF()
            self._mode_btn_rect = QRectF()
            self._type_btn_rect = QRectF()
            self._exit_btn_rect = QRectF()
            self._close_btn_rect = QRectF()
            self._div_x = 0.0
            return

        self._badge_rect = QRectF()

        pill_h = min(float(self.CAPSULE_HEIGHT), max(28.0, view_h - 2.0))
        pill_w = min(max(180.0, view_w - 4.0), float(self.CAPSULE_WIDTH))
        pill_x = (view_w - pill_w) * 0.5
        pill_y = float(self.CAPSULE_TOP)
        pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)
        self._pill_rect = pill_rect
        cy = pill_rect.center().y()

        # Left dark obsidian waveform lozenge (54x24px)
        loz_w = 54.0
        loz_h = 24.0
        self._wave_rect = QRectF(pill_rect.left() + 10.0, cy - loz_h * 0.5, loz_w, loz_h)

        # Right light-theme circular controls (⌨ Type, ■ Stop, 🔊 Voice, ✕ Close)
        btn_d = 24.0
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
        self._div_x = type_x - 6.0

        # Mode badge (Act / Guía) right before hairline divider
        mode_lbl = "Guía" if self.action_mode == "guide" else "Act"
        mode_font = QFont("Segoe UI")
        mode_font.setPointSizeF(7.6)
        mode_font.setWeight(QFont.Weight.DemiBold)
        mode_w = max(32.0, QFontMetricsF(mode_font).horizontalAdvance(mode_lbl) + 12.0)
        mode_h = 20.0
        self._mode_btn_rect = QRectF(self._div_x - 6.0 - mode_w, cy - mode_h * 0.5, mode_w, mode_h)

        # Detached white response card + draggable eyebrow header + dismiss × button
        card_top = pill_rect.bottom() + float(self.CARD_GAP)
        if self._reply_text and (view_h - card_top) >= 36.0:
            card_w = min(view_w - 8.0, float(self.CARD_MAX_WIDTH))
            card_x = (view_w - card_w) * 0.5
            card_h = max(34.0, view_h - card_top - 5.0)
            self._card_rect = QRectF(card_x, card_top, card_w, card_h)
            dismiss_d = 18.0
            eye_cy = card_top + 16.0
            self._card_dismiss_rect = QRectF(
                self._card_rect.right() - 10.0 - dismiss_d,
                eye_cy - dismiss_d * 0.5,
                dismiss_d,
                dismiss_d,
            )
            hdr_w = max(0.0, self._card_dismiss_rect.left() - card_x - 4.0)
            self._card_header_rect = QRectF(card_x, card_top, hdr_w, min(28.0, card_h))
            self._source_rects = []
            if self._sources and card_h >= 64.0:
                chip_font = QFont("Segoe UI")
                chip_font.setPointSizeF(7.6)
                chip_font.setWeight(QFont.Weight.DemiBold)
                chip_fm = QFontMetricsF(chip_font)
                chip_h = 20.0
                chip_y = self._card_rect.bottom() - 8.0 - chip_h
                cur_x = self._card_rect.left() + 14.0
                max_right = self._card_rect.right() - 14.0
                for src in self._sources:
                    lbl = src["title"]
                    tw = chip_fm.horizontalAdvance(lbl) + 16.0
                    cw = min(132.0, max(54.0, tw))
                    if cur_x + cw > max_right:
                        rem = max_right - cur_x
                        if rem < 52.0:
                            break
                        cw = rem
                    self._source_rects.append((QRectF(cur_x, chip_y, cw, chip_h), src["url"]))
                    cur_x += cw + 6.0
        else:
            self._card_rect = QRectF()
            self._card_header_rect = QRectF()
            self._card_dismiss_rect = QRectF()
            self._source_rects = []

    def _ensure_layout_rects(self) -> None:
        if self._pill_rect.isEmpty():
            self._layout_rects(float(self.width()), float(self.height()))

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
        self._layout_rects(float(w), float(h))
        if should_show and not self._closed:
            if not self.isVisible():
                self.show()
            self.raise_()
            if self.composer.isVisible():
                self.composer.reposition_below(x, y, w, h)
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
            self._expanded = True
            self._hover_collapse_deadline = 0.0
        elif (
            self._minimal_dock
            and not self._pinned_open
            and not self._hovering_widget
            and not self.composer.isVisible()
            and not self._reply_text
        ):
            self._expanded = False
            self._hover_collapse_deadline = 0.0
        self._sync_geometry_and_visibility(should_show=True)

    def _deactivate(self) -> None:
        self._active = False
        self._state = "listening"
        self._paused = False
        self._status = "Escuchando"
        self._user_text = ""
        self._reply_text = ""
        self._sources = []
        self._source_rects = []
        self._streaming = False
        self._reply_expires_at = 0.0
        self._hover_btn = None
        self._hovering_card = False
        self._hovering_widget = False
        self._dragging = False
        self._pressed_on_collapsed = False
        self._drag_moved = False
        self._pinned_open = False
        self._hover_collapse_deadline = 0.0
        self._expanded = not self._minimal_dock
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
                            self._expanded = True
                            self._hover_collapse_deadline = 0.0
                            self._reply_text = txt
                            self._sources = (
                                self._normalize_sources(ev.get("sources"))
                                if "sources" in ev
                                else []
                            )
                            self._streaming = bool(ev.get("streaming", False))
                            self._state = "writing" if self._streaming else "reply"
                            self._status = "Escribiendo" if self._streaming else "Listo"
                            self._reply_expires_at = ts + self.RESPONSE_TTL_S
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "sources":
                        clean_sources = self._normalize_sources(ev.get("sources"))
                        summary = str(ev.get("summary") or ev.get("text") or "").strip()[:420]
                        if clean_sources or summary:
                            self._active = True
                            self._expanded = True
                            self._hover_collapse_deadline = 0.0
                            self._sources = clean_sources
                            if summary:
                                self._reply_text = summary
                            elif not self._reply_text:
                                self._reply_text = "Fuentes consultadas:"
                            self._streaming = False
                            self._state = "reply"
                            self._status = "Listo" if summary else "Fuentes"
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
                    elif action == "dock_mode":
                        self.set_minimal_dock(bool(ev.get("minimal", True)))
                    elif action == "theme":
                        self.update()
                    elif action == "guide_color":
                        self.update()
                    elif action == "hotkey":
                        hk = str(ev.get("hotkey") or "").strip()
                        if hk and self._on_hotkey_changed is not None:
                            self._on_hotkey_changed(hk)
                        self.update()
                    elif action == "clear":
                        self._reply_text = ""
                        self._user_text = ""
                        self._sources = []
                        self._source_rects = []
                        self._streaming = False
                        self._reply_expires_at = 0.0
                        if (
                            self._minimal_dock
                            and not self._hovering_widget
                            and not self._pinned_open
                            and not self.composer.isVisible()
                        ):
                            self._expanded = False
                            self._hover_collapse_deadline = 0.0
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
                    if st_name not in ("idle", "hide"):
                        self._state = "acting"
                        self._status = "Actuando"
                        self.update()
                    elif self._state == "acting":
                        self._state = "listening"
                        self._status = "Escuchando"
                        self.update()
                elif topic == "agent.safety_stop":
                    self._state = "stopped"
                    self._paused = False
                    self._streaming = False
                    self._status = "Detenido"
                    self.update()
                elif topic == "agent.redirecting":
                    self._state = "acting"
                    self._paused = False
                    st_redir = str(ev.get("status") or "Redirigiendo…").strip()[:48]
                    self._status = st_redir or "Redirigiendo…"
                    self.update()
                elif topic == "agent.paused":
                    paused = bool(ev.get("paused", True))
                    self._paused = paused
                    if paused:
                        self._state = "paused"
                        self._streaming = False
                        st_p = str(ev.get("status") or "Pausado").strip()[:48]
                        self._status = st_p or "Pausado"
                    else:
                        self._state = "listening"
                        st_r = str(ev.get("status") or "Escuchando").strip()[:48]
                        self._status = st_r or "Escuchando"
                    self.update()
                elif topic == "agent.guidance_interaction":
                    act_i = str(ev.get("action") or "").strip().lower()
                    if act_i == "completed":
                        self._state = "reply"
                        self._status = "Paso completado ✓"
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
            self._sources = []
            self._source_rects = []
            self._reply_expires_at = 0.0
            self._state = "listening"
            self._status = "Escuchando"
            if (
                self._minimal_dock
                and not self._hovering_widget
                and not self._pinned_open
                and not self.composer.isVisible()
            ):
                self._expanded = False
                self._hover_collapse_deadline = 0.0
            self._sync_geometry_and_visibility(should_show=True)
            return True
        return False

    def expire_collapse_if_needed(self, *, now: float | None = None) -> bool:
        if (
            not self._active
            or not self._minimal_dock
            or not self._expanded
            or self._hovering_widget
            or self._hovering_card
            or self._dragging
            or bool(self._reply_text)
            or self.composer.isVisible()
            or self._pinned_open
        ):
            return False
        if self._hover_collapse_deadline <= 0.0:
            return False
        ts = time.monotonic() if now is None else float(now)
        if ts >= self._hover_collapse_deadline:
            self._hover_collapse_deadline = 0.0
            self._expanded = False
            self._hover_btn = None
            self._sync_geometry_and_visibility(should_show=True)
            return True
        return False

    # ------------------------------------------------------------------ control actions
    def _trigger_stop_action(self) -> None:
        self._state = "stopped"
        self._paused = False
        self._streaming = False
        self._status = "Detenido"
        try:
            from jarvis.tools.visual_agent import trigger_visual_safety_stop

            trigger_visual_safety_stop(event_bus=None)
        except Exception:
            pass
        try:
            from jarvis.tools.windows_control import release_all_held_inputs

            release_all_held_inputs()
        except Exception:
            pass
        lv = getattr(self.runtime, "live_voice", None)
        if lv is not None and hasattr(lv, "interrupt_audio"):
            try:
                lv.interrupt_audio()
            except Exception:
                pass
        orch = getattr(self.runtime, "orchestrator", None)
        if orch is not None and hasattr(orch, "stop_all"):
            try:
                orch.stop_all("Botón STOP presionado en barra Skydive")
            except Exception:
                pass
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.safety_stop", {"source": "skydive_bar"})
            bus.publish("agent.guidance", {"action": "clear"})
        self.update()

    def _toggle_pause_task_action(self) -> bool:
        target_paused = not self._paused
        self._paused = target_paused
        bus = getattr(self.runtime, "event_bus", None)
        voice = getattr(self.runtime, "voice", None)
        cog = getattr(voice, "cognitive_state", None) if voice is not None else None
        if cog is not None and hasattr(cog, "update"):
            try:
                cog.update(paused=target_paused)
            except Exception:
                pass
        if target_paused:
            self._state = "paused"
            self._streaming = False
            self._status = "Pausado"
            try:
                from jarvis.tools.windows_control import release_all_held_inputs

                release_all_held_inputs()
            except Exception:
                pass
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.paused", {"paused": True, "source": "skydive_bar"})
        else:
            self._state = "listening"
            self._status = "Escuchando"
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.paused", {"paused": False, "source": "skydive_bar"})
        self.update()
        return target_paused

    def _set_skydive_hotkey(self, combo: str) -> str:
        target = GlobalSkydiveHotkeyListener._normalize_summon_hotkey(combo)
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_hotkey"):
            chosen = str(voice.set_skydive_hotkey(target, event_bus=bus) or target)
        else:
            if voice is not None:
                voice.skydive_hotkey = target
            chosen = target
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.skydive_bar", {"action": "hotkey", "hotkey": chosen})
        if self._on_hotkey_changed is not None:
            self._on_hotkey_changed(chosen)
        self.update()
        return chosen

    def set_custom_instructions(self, text: str) -> str:
        clean = str(text or "").strip()[:600]
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_custom_instructions"):
            return str(voice.set_skydive_custom_instructions(clean, event_bus=bus) or "")
        if voice is not None:
            voice.skydive_custom_instructions = clean
        return clean

    def _open_custom_instructions_dialog(self, *, text_override: str | None = None) -> str:
        if text_override is not None:
            return self.set_custom_instructions(text_override)
        if self._on_edit_instructions is not None:
            self._on_edit_instructions()
            return self.skydive_custom_instructions
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return self.skydive_custom_instructions
        cur = self.skydive_custom_instructions
        txt, ok = QInputDialog.getMultiLineText(
            self,
            "Instrucciones personalizadas de Skydive",
            "Indicaciones permanentes para NOVA (máx. 600 caracteres):",
            cur,
        )
        if ok:
            return self.set_custom_instructions(txt)
        return cur

    def _trigger_exit_silent_action(self) -> None:
        if self._on_exit_silent is not None:
            self._on_exit_silent()
            return
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_silent_mode"):
            voice.set_skydive_silent_mode(False, event_bus=bus, source="bar_click")

    def _toggle_spoken_voice_mode(self) -> None:
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        silent_now = bool(getattr(voice, "skydive_silent_mode", False))
        if silent_now:
            self._trigger_exit_silent_action()
        elif voice is not None and hasattr(voice, "set_skydive_silent_mode"):
            voice.set_skydive_silent_mode(True, event_bus=bus, source="bar_menu")

    def build_context_menu(self) -> QMenu:
        """Builds the compact light Skydive context menu shared by icon and capsule."""
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu {"
            " background-color: rgba(252, 253, 255, 248);"
            " border: 1px solid rgba(15, 23, 42, 32);"
            " border-radius: 10px;"
            " padding: 5px;"
            " color: #0f172a;"
            " font-family: 'Segoe UI';"
            " font-size: 12px;"
            "}"
            "QMenu::item {"
            " padding: 5px 18px 5px 10px;"
            " border-radius: 6px;"
            "}"
            "QMenu::item:selected {"
            " background-color: rgba(15, 23, 42, 16);"
            " color: #0f172a;"
            "}"
            "QMenu::separator {"
            " height: 1px;"
            " background: rgba(15, 23, 42, 22);"
            " margin: 4px 6px;"
            "}"
        )

        # Modo: Actuar / Guía
        mode_menu = menu.addMenu("Modo")
        cur_mode = self.action_mode
        for key, label in (("act", "Actuar"), ("guide", "Guía")):
            act = mode_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_mode == key)
            act.triggered.connect(lambda _checked=False, m=key: self._set_action_mode(m))

        # Velocidad: Normal / Rápido / Turbo
        speed_menu = menu.addMenu("Velocidad")
        cur_speed = self.skydive_speed
        for key, label in (("normal", "Normal"), ("fast", "Rápido"), ("turbo", "Turbo")):
            act = speed_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(cur_speed == key)
            act.triggered.connect(lambda _checked=False, sp=key: self._set_skydive_speed(sp))

        menu.addSeparator()

        mic_label = "Activar micrófono" if self._is_mic_muted() else "Silenciar micrófono"
        act_mic = menu.addAction(mic_label)
        act_mic.triggered.connect(lambda _checked=False: self._toggle_mic_mute())

        dock_label = "Barra siempre visible" if self._minimal_dock else "Icono mínimo"
        act_dock = menu.addAction(dock_label)
        act_dock.triggered.connect(lambda _checked=False: self._set_minimal_dock_pref(not self._minimal_dock))

        voice = getattr(self.runtime, "voice", None)
        # Color de guía personalizable (capa de dibujos y anotaciones)
        color_menu = menu.addMenu("Color de guía")
        cur_color = str(getattr(voice, "skydive_guide_color", "#38bdf8") or "#38bdf8").lower()
        for hex_col, lbl_col in (
            ("#38bdf8", "Cian"),
            ("#22c55e", "Verde"),
            ("#a855f7", "Violeta"),
            ("#facc15", "Amarillo"),
            ("#f43f5e", "Rojo"),
            ("#f8fafc", "Blanco"),
        ):
            act_c = color_menu.addAction(lbl_col)
            act_c.setCheckable(True)
            act_c.setChecked(cur_color == hex_col)
            act_c.triggered.connect(lambda _checked=False, c=hex_col: self._set_guide_color(c))

        # Tema visual de la barra (contraste y legibilidad estilo Skydive)
        theme_menu = menu.addMenu("Tema barra")
        cur_theme = self._bar_theme()
        for t_key, t_lbl in (("light", "Claro esmerilado"), ("dark", "Oscuro alto contraste")):
            act_t = theme_menu.addAction(t_lbl)
            act_t.setCheckable(True)
            act_t.setChecked(cur_theme == t_key)
            act_t.triggered.connect(lambda _checked=False, tk=t_key: self._set_bar_theme(tk))

        # Atajo global personalizable de invocación Skydive
        hotkey_menu = menu.addMenu("Atajo Skydive")
        cur_hk = self.skydive_hotkey
        for hk_key, hk_lbl in (
            ("ctrl+space", "Ctrl+Space"),
            ("alt+space", "Alt+Space"),
            ("ctrl+shift+space", "Ctrl+Shift+Space"),
        ):
            act_hk = hotkey_menu.addAction(hk_lbl)
            act_hk.setCheckable(True)
            act_hk.setChecked(cur_hk == hk_key)
            act_hk.triggered.connect(lambda _checked=False, hk=hk_key: self._set_skydive_hotkey(hk))

        act_instr = menu.addAction("Instrucciones personalizadas…")
        act_instr.triggered.connect(lambda _checked=False: self._open_custom_instructions_dialog())

        # Consentimiento de visión de pantalla
        cap = getattr(self.runtime, "capture", None)
        if cap is not None and hasattr(cap, "screen_enabled"):
            scr_on = bool(getattr(cap, "screen_enabled", False))
            act_scr = menu.addAction("Pausar visión de pantalla" if scr_on else "Permitir ver pantalla")
            act_scr.triggered.connect(lambda _checked=False: self._toggle_screen_consent())

        silent_now = bool(getattr(voice, "skydive_silent_mode", False))
        voice_label = "Activar voz hablada" if silent_now else "Desactivar voz hablada"
        act_voice = menu.addAction(voice_label)
        act_voice.triggered.connect(lambda _checked=False: self._toggle_spoken_voice_mode())

        menu.addSeparator()

        act_panel = menu.addAction("Abrir panel completo NOVA")
        if self._on_open_panel is not None:
            act_panel.triggered.connect(lambda _checked=False: self._on_open_panel())
        else:
            act_panel.setEnabled(False)

        act_pause = menu.addAction("Reanudar tarea" if self._paused else "Pausar tarea")
        act_pause.triggered.connect(lambda _checked=False: self._toggle_pause_task_action())

        act_clear_guide = menu.addAction("Limpiar pizarra (Ctrl+Shift+C)")
        act_clear_guide.triggered.connect(lambda _checked=False: self._clear_guidance_action())

        act_stop = menu.addAction("Detener acción (Esc×2 · Ctrl+Shift+X)")
        act_stop.triggered.connect(lambda _checked=False: self._trigger_stop_action())
        return menu

    def _clear_guidance_action(self) -> None:
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.guidance", {"action": "clear"})
        self.update()

    def _bar_theme(self) -> str:
        voice = getattr(self.runtime, "voice", None)
        return "dark" if str(getattr(voice, "skydive_bar_theme", "light") or "light").lower() == "dark" else "light"

    def _set_guide_color(self, hex_color: str) -> None:
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_guide_color"):
            voice.set_skydive_guide_color(hex_color, event_bus=bus)
        elif voice is not None:
            voice.skydive_guide_color = hex_color
        self.update()

    def _set_bar_theme(self, theme: str) -> None:
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_bar_theme"):
            voice.set_skydive_bar_theme(theme, event_bus=bus)
        elif voice is not None:
            voice.skydive_bar_theme = theme
        self.update()

    def _toggle_screen_consent(self) -> bool:
        cap = getattr(self.runtime, "capture", None)
        if cap is None:
            return False
        nxt = not bool(getattr(cap, "screen_enabled", False))
        if hasattr(cap, "set_screen_enabled"):
            cap.set_screen_enabled(nxt)
        else:
            cap.screen_enabled = nxt
        self._status = "Escuchando" if nxt else "Pantalla pausada"
        self.update()
        return nxt

    def _dismiss_reply_card(self) -> None:
        """Dismisses the floating response card while keeping the top Skydive pill active."""
        self._reply_text = ""
        self._user_text = ""
        self._sources = []
        self._source_rects = []
        self._streaming = False
        self._reply_expires_at = 0.0
        self._hovering_card = False
        if self._hover_btn == "card_dismiss":
            self._hover_btn = None
        if (
            self._minimal_dock
            and not self._hovering_widget
            and not self._pinned_open
            and not self.composer.isVisible()
        ):
            self._expanded = False
            self._hover_collapse_deadline = 0.0
        if self._active:
            self._state = "listening"
            self._status = "Escuchando"
            self._sync_geometry_and_visibility(should_show=True)

    def _hit_test_button(self, pos: QPointF) -> str | None:
        self._ensure_layout_rects()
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
        if (not self._card_dismiss_rect.isEmpty()) and self._card_dismiss_rect.contains(pos):
            return "card_dismiss"
        for idx, (srect, _url) in enumerate(self._source_rects):
            if srect.contains(pos):
                return f"source:{idx}"
        return None

    def _is_drag_zone(self, pos: QPointF) -> bool:
        self._ensure_layout_rects()
        if self._hit_test_button(pos) is not None:
            return False
        if self._pill_rect.contains(pos):
            return True
        if (not self._card_header_rect.isEmpty()) and self._card_header_rect.contains(pos):
            return True
        return False

    # ------------------------------------------------------------------ Qt lifecycle
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._layout_rects(float(self.width()), float(self.height()))
        super().resizeEvent(event)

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
        self.expire_collapse_if_needed()
        if self.isVisible():
            self.update()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hovering_widget = True
        self._hover_collapse_deadline = 0.0
        if self.is_collapsed and not self._dragging:
            self._ensure_layout_rects()
            pos = event.position() if hasattr(event, "position") else QPointF()
            if (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
                self._hover_btn = "stop"
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                self.update()
            else:
                self.expand_bar()
        super().enterEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt API
        menu = self.build_context_menu()
        self._last_menu = menu
        self._hover_collapse_deadline = 0.0
        menu.exec(event.globalPos())
        if (
            self._minimal_dock
            and self._expanded
            and not self._hovering_widget
            and not self._reply_text
            and not self.composer.isVisible()
            and not self._pinned_open
        ):
            self._hover_collapse_deadline = time.monotonic() + self.AUTO_COLLAPSE_DELAY_S
        event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton:
            self._ensure_layout_rects()
            pos = event.position()
            if self.is_collapsed:
                if (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
                    self._trigger_stop_action()
                    event.accept()
                    return
                bounds = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
                if self._badge_rect.contains(pos) or self._pill_rect.contains(pos) or bounds.contains(pos):
                    self._dragging = True
                    self._pressed_on_collapsed = True
                    self._drag_moved = False
                    self._drag_start_global = event.globalPosition().toPoint()
                    self._drag_offset = self._drag_start_global - self.pos()
                    self.setCursor(Qt.CursorShape.ClosedHandCursor)
                    event.accept()
                    return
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
            if (not self._card_dismiss_rect.isEmpty()) and self._card_dismiss_rect.contains(pos):
                self._dismiss_reply_card()
                event.accept()
                return
            for srect, src_url in self._source_rects:
                if srect.contains(pos):
                    self._open_source_url(src_url)
                    event.accept()
                    return
            if self._is_drag_zone(pos):
                self._dragging = True
                self._pressed_on_collapsed = False
                self._drag_moved = False
                self._drag_start_global = event.globalPosition().toPoint()
                self._drag_offset = self._drag_start_global - self.pos()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._ensure_layout_rects()
        if self._dragging and bool(event.buttons() & Qt.MouseButton.LeftButton):
            g_pt = event.globalPosition().toPoint()
            if (g_pt - self._drag_start_global).manhattanLength() >= 4:
                self._drag_moved = True
            if self._pressed_on_collapsed and not self._drag_moved:
                event.accept()
                return
            target = g_pt - self._drag_offset
            avail_left, avail_top, avail_w, avail_h = self._screen_rect()
            clamped_x = max(avail_left + 8, min(avail_left + avail_w - self.width() - 8, target.x()))
            clamped_y = max(avail_top + 4, min(avail_top + avail_h - self.height() - 8, target.y()))
            self.move(clamped_x, clamped_y)
            self._custom_pos = (clamped_x, clamped_y)
            self._custom_anchor = (clamped_x + (self.width() // 2), clamped_y)
            if self.composer.isVisible():
                self.composer.reposition_below(clamped_x, clamped_y, self.width(), self.height())
            event.accept()
            return

        self._hovering_widget = True
        self._hover_collapse_deadline = 0.0
        pos = event.position()
        if self.is_collapsed:
            if (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
                if self._hover_btn != "stop":
                    self._hover_btn = "stop"
                    self.update()
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                event.accept()
                return
            self.expand_bar()
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return

        self._hovering_card = (not self._card_rect.isEmpty()) and self._card_rect.contains(pos)
        hit = self._hit_test_button(pos)
        if hit is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif self._is_drag_zone(pos):
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        if hit != self._hover_btn:
            self._hover_btn = hit
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            was_collapsed_click = self._pressed_on_collapsed and not self._drag_moved
            self._dragging = False
            self._pressed_on_collapsed = False
            self._drag_moved = False
            if was_collapsed_click:
                self.expand_bar()
                self.setCursor(Qt.CursorShape.OpenHandCursor)
                event.accept()
                return
            pos = event.position()
            hit = self._hit_test_button(pos)
            if hit is not None:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            elif self._is_drag_zone(pos):
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hovering_widget = False
        self._hovering_card = False
        if self._hover_btn is not None:
            self._hover_btn = None
            self.update()
        if not self._dragging:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        if (
            self._minimal_dock
            and self._expanded
            and not self._reply_text
            and not self.composer.isVisible()
            and not self._pinned_open
        ):
            self._hover_collapse_deadline = time.monotonic() + self.AUTO_COLLAPSE_DELAY_S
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
            QColor(239, 68, 68, 34)
            if (hovered or is_stopped)
            else QColor(239, 68, 68, 16)
        )
        rim_col = (
            QColor(239, 68, 68, 115)
            if (hovered or is_stopped)
            else QColor(239, 68, 68, 50)
        )
        p.setBrush(bg_col)
        p.setPen(QPen(rim_col, 0.9))
        p.drawEllipse(rect)

        sq = 7.4
        c = rect.center()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#dc2626") if (hovered or is_stopped) else QColor("#ef4444"))
        p.drawRoundedRect(QRectF(c.x() - sq * 0.5, c.y() - sq * 0.5, sq, sq), 1.8, 1.8)

    def _draw_speaker_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        p.setBrush(QColor(15, 23, 42, 18) if hovered else QColor(15, 23, 42, 8))
        p.setPen(QPen(QColor(15, 23, 42, 36) if hovered else QColor(15, 23, 42, 22), 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#0f172a") if hovered else QColor("#334155")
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
        bg = QColor(14, 165, 233, 28) if (hovered or is_open) else QColor(15, 23, 42, 8)
        rim = QColor(14, 165, 233, 96) if (hovered or is_open) else QColor(15, 23, 42, 22)
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#0284c7") if (hovered or is_open) else QColor("#334155")
        p.setPen(QPen(fg, 1.15))
        p.setBrush(Qt.BrushStyle.NoBrush)
        kb_rect = QRectF(c.x() - 5.6, c.y() - 3.6, 11.2, 7.2)
        p.drawRoundedRect(kb_rect, 1.4, 1.4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        for dx in (-3.2, -1.1, 1.1, 3.2):
            p.drawRect(QRectF(c.x() + dx - 0.55, c.y() - 1.5, 1.1, 1.1))
        p.drawRoundedRect(QRectF(c.x() - 3.2, c.y() + 0.9, 6.4, 1.15), 0.55, 0.55)

    def _draw_close_icon(
        self,
        p: QPainter,
        rect: QRectF,
        *,
        hovered: bool,
        subtle: bool = False,
    ) -> None:
        if subtle:
            bg = QColor(15, 23, 42, 18) if hovered else QColor(15, 23, 42, 0)
            rim = QColor(15, 23, 42, 28) if hovered else QColor(15, 23, 42, 0)
            p.setBrush(bg)
            p.setPen(QPen(rim, 0.8) if hovered else Qt.PenStyle.NoPen)
            p.drawEllipse(rect)
            d = 3.1
        else:
            p.setBrush(QColor(15, 23, 42, 18) if hovered else QColor(15, 23, 42, 8))
            p.setPen(QPen(QColor(15, 23, 42, 36) if hovered else QColor(15, 23, 42, 22), 0.9))
            p.drawEllipse(rect)
            d = 3.6

        c = rect.center()
        p.setPen(
            QPen(
                QColor("#0f172a") if hovered else QColor("#64748b"),
                1.4,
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

    def _collapsed_status_label(self) -> str:
        if self._is_mic_muted():
            return "Silenciado"
        if self._state == "stopped":
            return "Detenido"
        if self._state == "paused":
            return "Pausado"
        if self._state == "acting":
            raw_act = str(self._status or "").strip()
            if "redirig" in raw_act.lower():
                return raw_act
            return "Actuando"
        if self._state == "thinking":
            return "Pensando"
        if self._state == "writing":
            return "Escribiendo"
        if self.action_mode == "guide" and self._status in ("", "Escuchando", "Guía"):
            return "Guía"
        raw = str(self._status or "Escuchando").strip()
        if raw.lower() == "mic silenciado":
            return "Silenciado"
        return raw or "Escuchando"

    def _render_minimal_icon(
        self,
        p: QPainter,
        rect: QRectF,
        cur_phase: float,
    ) -> None:
        rad = rect.height() * 0.5
        is_dark = self._bar_theme() == "dark"
        mic_muted = self._is_mic_muted()

        # 1. Soft elevation shadow under the frosted status+Stop pill
        p.setPen(Qt.PenStyle.NoPen)
        for dy, spread, alpha in ((3.2, 2.0, 14), (1.8, 1.0, 22), (0.8, 0.4, 20)):
            p.setBrush(QColor(15, 23, 42, alpha))
            p.drawRoundedRect(
                rect.adjusted(-spread, dy, spread, dy + spread * 0.6),
                rad + spread * 0.5,
                rad + spread * 0.5,
            )

        # 2. Frosted white (default) or dark obsidian rounded pill
        grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        if is_dark:
            grad.setColorAt(0.0, QColor(18, 24, 38, 244))
            grad.setColorAt(1.0, QColor(30, 39, 56, 240))
            border_col = QColor(248, 250, 252, 48)
            hi_col = QColor(255, 255, 255, 32)
            txt_col = QColor("#f8fafc")
        else:
            grad.setColorAt(0.0, QColor(252, 253, 255, 244))
            grad.setColorAt(1.0, QColor(238, 243, 250, 238))
            border_col = QColor(15, 23, 42, 28)
            hi_col = QColor(255, 255, 255, 232)
            txt_col = QColor("#111827")

        p.setBrush(grad)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(rect, rad, rad)

        # Subtle top glass inner highlight wrapping smoothly around pill corners
        hi_grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.center().y())
        hi_grad.setColorAt(0.0, hi_col)
        hi_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(hi_grad, 1.0))
        p.drawRoundedRect(rect.adjusted(0.8, 0.8, -0.8, -0.8), max(1.0, rad - 0.8), max(1.0, rad - 0.8))

        # 3. Clickable dark circular Stop button on the right of the pill
        stop_rect = self._stop_btn_rect
        if not stop_rect.isEmpty():
            hovered = self._hover_btn == "stop"
            is_stopped = self._state == "stopped"
            if is_stopped:
                stop_bg = QColor("#dc2626")
                stop_rim = QColor(254, 202, 202, 130)
            elif is_dark:
                stop_bg = QColor("#52525b") if hovered else QColor("#3f3f46")
                stop_rim = QColor(248, 250, 252, 95 if hovered else 65)
            else:
                stop_bg = QColor("#18181b") if hovered else QColor("#27272a")
                stop_rim = QColor(15, 23, 42, 70 if hovered else 45)
            p.setBrush(stop_bg)
            p.setPen(QPen(stop_rim, 0.9))
            p.drawEllipse(stop_rect)

            sq = max(6.8, min(9.2, stop_rect.width() * 0.355))
            sc = stop_rect.center()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffffff"))
            p.drawRoundedRect(QRectF(sc.x() - sq * 0.5, sc.y() - sq * 0.5, sq, sq), 2.1, 2.1)

        # 4. Crisp live Spanish status label on the left of the pill
        lbl_left = rect.left() + 12.0
        lbl_right = (stop_rect.left() - 5.0) if not stop_rect.isEmpty() else (rect.right() - 10.0)
        lbl_w = max(24.0, lbl_right - lbl_left)
        st_font = QFont("Segoe UI")
        st_font.setPointSizeF(9.5)
        st_font.setWeight(QFont.Weight.Medium)
        p.setFont(st_font)
        p.setPen(txt_col)
        status_lbl = self._collapsed_status_label()
        elided = QFontMetricsF(st_font).elidedText(
            status_lbl,
            Qt.TextElideMode.ElideRight,
            lbl_w,
        )
        p.drawText(
            QRectF(lbl_left, rect.top() - 0.5, lbl_w, rect.height() - 1.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided,
        )

        # 5. Red 7-lobed scalloped cloud badge + centered dark rounded pointer arrow
        # Drawn ON TOP so the bottom scallop gently tucks over the pill's top edge (matching reference)
        if not self._badge_rect.isEmpty():
            draw_red_skydive_badge(
                p,
                self._badge_rect,
                phase=cur_phase,
                state=self._state,
                muted=mic_muted,
            )

    def _render_capsule(
        self,
        p: QPainter,
        pill_rect: QRectF,
        cur_phase: float,
    ) -> None:
        rad = pill_rect.height() * 0.5

        # Soft ambient elevation shadow (kept tight so 8px gap below stays 100% transparent)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 24))
        p.drawRoundedRect(pill_rect.adjusted(-1.0, 0.5, 1.0, 1.3), rad + 0.5, rad + 0.5)

        is_dark = self._bar_theme() == "dark"
        # Frosted porcelain-white (default) or high-contrast obsidian glass capsule
        grad = QLinearGradient(pill_rect.left(), pill_rect.top(), pill_rect.left(), pill_rect.bottom())
        if is_dark:
            grad.setColorAt(0.0, QColor(15, 23, 42, 252))
            grad.setColorAt(1.0, QColor(24, 34, 52, 250))
            border_col = QColor(248, 250, 252, 54)
            hi_col = QColor(255, 255, 255, 65)
        else:
            grad.setColorAt(0.0, QColor(255, 255, 255, 252))
            grad.setColorAt(1.0, QColor(247, 249, 252, 250))
            border_col = QColor(15, 23, 42, 34)
            hi_col = QColor(255, 255, 255, 235)
        p.setBrush(grad)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(pill_rect, rad, rad)

        # Crisp top specular highlight
        p.setPen(QPen(hi_col, 0.9))
        p.drawLine(
            QPointF(pill_rect.left() + rad, pill_rect.top() + 1.0),
            QPointF(pill_rect.right() - rad, pill_rect.top() + 1.0),
        )

        cy = pill_rect.center().y()

        # Left: dark obsidian waveform lozenge (54x24px) housing live 7-bar animated waveform
        mic_muted = self._is_mic_muted()
        loz_rect = self._wave_rect
        loz_rad = loz_rect.height() * 0.5
        loz_bg = (
            QColor("#334155")
            if mic_muted
            else (QColor("#1e293b") if self._hover_btn == "mic" else QColor("#111827"))
        )
        p.setBrush(loz_bg)
        p.setPen(QPen(QColor(15, 23, 42, 48), 0.8))
        p.drawRoundedRect(loz_rect, loz_rad, loz_rad)

        bar_heights = [3.2] * 7 if mic_muted else self.waveform_bar_heights(phase=cur_phase)
        wave_col = QColor("#94a3b8") if mic_muted else self._waveform_color()
        bar_w = 2.4
        bar_gap = 3.0
        total_wave_w = len(bar_heights) * bar_w + (len(bar_heights) - 1) * bar_gap
        wave_x = loz_rect.center().x() - total_wave_w * 0.5
        p.setPen(Qt.PenStyle.NoPen)
        for idx, bh in enumerate(bar_heights):
            draw_h = min(17.5, max(3.0, bh * 0.82))
            bx = wave_x + idx * (bar_w + bar_gap)
            alpha = int(170 + 75 * _WAVE_ENVELOPE[idx]) if mic_muted else int(190 + 65 * _WAVE_ENVELOPE[idx])
            col = QColor(wave_col.red(), wave_col.green(), wave_col.blue(), alpha)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(bx, cy - draw_h * 0.5, bar_w, draw_h), bar_w * 0.5, bar_w * 0.5)

        # Hairline divider between mode badge and right controls
        p.setPen(QPen(QColor(15, 23, 42, 24), 1.0))
        p.drawLine(QPointF(self._div_x, cy - 8.5), QPointF(self._div_x, cy + 8.5))

        self._draw_type_icon(p, self._type_btn_rect, hovered=(self._hover_btn == "type"))
        self._draw_stop_icon(p, self._stop_btn_rect, hovered=(self._hover_btn == "stop"))
        self._draw_speaker_icon(p, self._exit_btn_rect, hovered=(self._hover_btn == "exit"))
        self._draw_close_icon(p, self._close_btn_rect, hovered=(self._hover_btn == "close"))

        # Interactive Act/Guía light frosted chip right before divider
        mode_rect = self._mode_btn_rect
        mode_lbl = "Guía" if self.action_mode == "guide" else "Act"
        mode_font = QFont("Segoe UI")
        mode_font.setPointSizeF(7.6)
        mode_font.setWeight(QFont.Weight.DemiBold)
        is_guide = self.action_mode == "guide"
        m_bg = (
            QColor(124, 58, 237, 28 if self._hover_btn == "mode" else 16)
            if is_guide
            else QColor(15, 23, 42, 20 if self._hover_btn == "mode" else 10)
        )
        m_rim = QColor(124, 58, 237, 72) if is_guide else QColor(15, 23, 42, 34)
        p.setBrush(m_bg)
        p.setPen(QPen(m_rim, 0.9))
        p.drawRoundedRect(mode_rect, mode_rect.height() * 0.5, mode_rect.height() * 0.5)
        p.setFont(mode_font)
        p.setPen(QColor("#5b21b6") if is_guide else QColor("#0f172a"))
        p.drawText(mode_rect, int(Qt.AlignmentFlag.AlignCenter), mode_lbl)

        # Center draggable label region: crisp dark slate "Skydive" + status dot + muted status
        title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        title_txt = "Skydive"
        title_w = QFontMetricsF(title_font).horizontalAdvance(title_txt)
        tx = loz_rect.right() + 9.0
        p.setFont(title_font)
        p.setPen(QColor("#f8fafc") if is_dark else QColor("#0f172a"))
        p.drawText(
            QRectF(tx, cy - 10.0, title_w + 3.0, 20.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            title_txt,
        )

        dot_x = tx + title_w + 7.5
        dot_col = QColor("#94a3b8") if mic_muted else QColor(_STATE_DOT_COLORS.get(self._state, "#10b981"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(dot_x, cy), 2.4, 2.4)

        st_x = dot_x + 6.0
        st_w = max(8.0, mode_rect.left() - st_x - 6.0)
        if st_w >= 28.0:
            st_font = QFont("Segoe UI")
            st_font.setPointSizeF(8.5)
            st_font.setWeight(QFont.Weight.Normal)
            p.setFont(st_font)
            p.setPen(QColor("#cbd5e1") if is_dark else QColor("#475569"))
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
        rad = 15.0
        pulse = 0.5 + 0.5 * math.sin(cur_phase)

        # Soft downward-only drop shadow (preserves strictly transparent 8px gap above card)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 24))
        p.drawRoundedRect(card_rect.adjusted(-1.0, 2.0, 1.0, 4.0), rad, rad)

        is_dark = self._bar_theme() == "dark"
        # Frosted white (default) or dark high-contrast popover response card
        grad = QLinearGradient(card_rect.left(), card_rect.top(), card_rect.left(), card_rect.bottom())
        if is_dark:
            grad.setColorAt(0.0, QColor(15, 23, 42, 252))
            grad.setColorAt(1.0, QColor(24, 34, 52, 248))
            card_border = QColor(248, 250, 252, 48)
            card_hi = QColor(255, 255, 255, 60)
        else:
            grad.setColorAt(0.0, QColor(255, 255, 255, 252))
            grad.setColorAt(1.0, QColor(248, 250, 252, 248))
            card_border = QColor(15, 23, 42, 30)
            card_hi = QColor(255, 255, 255, 235)
        p.setBrush(grad)
        p.setPen(QPen(card_border, 1.0))
        p.drawRoundedRect(card_rect, rad, rad)

        # Subtle top inner highlight
        p.setPen(QPen(card_hi, 0.9))
        p.drawLine(
            QPointF(card_rect.left() + rad, card_rect.top() + 1.0),
            QPointF(card_rect.right() - rad, card_rect.top() + 1.0),
        )

        inner_x = card_rect.left() + 14.0
        inner_w = max(100.0, card_rect.width() - 28.0)

        # Draggable top eyebrow: breathing status dot + muted "NOVA" + top-right dismiss ×
        eye_cy = card_rect.top() + 16.0
        dot_col = QColor(_STATE_DOT_COLORS.get(self._state, "#10b981"))
        if self._state == "listening":
            dot_col = QColor("#10b981")
        p.setPen(Qt.PenStyle.NoPen)
        halo_alpha = int(34 + pulse * 40)
        p.setBrush(QColor(dot_col.red(), dot_col.green(), dot_col.blue(), halo_alpha))
        p.drawEllipse(QPointF(inner_x + 3.5, eye_cy), 5.0, 5.0)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(inner_x + 3.5, eye_cy), 2.6, 2.6)

        eye_font = QFont("Segoe UI")
        eye_font.setPointSizeF(7.5)
        eye_font.setWeight(QFont.Weight.DemiBold)
        eye_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 108.0)
        p.setFont(eye_font)
        p.setPen(QColor("#64748b"))
        eye_txt = "NOVA · escribiendo" if self._streaming else "NOVA"
        eye_w = max(40.0, self._card_dismiss_rect.left() - (inner_x + 12.0) - 6.0)
        p.drawText(
            QRectF(inner_x + 12.0, eye_cy - 8.0, eye_w, 16.0),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            eye_txt,
        )

        if not self._card_dismiss_rect.isEmpty():
            self._draw_close_icon(
                p,
                self._card_dismiss_rect,
                hovered=(self._hover_btn == "card_dismiss"),
                subtle=True,
            )

        # Crisp dark readable NOVA response text (NEVER renders "Tú: ..." inside the card)
        body_y = card_rect.top() + 28.0
        sources_reserve = 28.0 if self._source_rects else 0.0
        body_h = max(18.0, card_rect.bottom() - body_y - 10.0 - sources_reserve)
        r_font = QFont("Segoe UI", 10, QFont.Weight.Normal)
        p.setFont(r_font)
        p.setPen(QColor("#f8fafc") if is_dark else QColor("#0f172a"))
        cursor_mark = " ▍" if (self._streaming and pulse > 0.35) else ""
        p.drawText(
            QRectF(inner_x, body_y, inner_w, body_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
            self._reply_text + cursor_mark,
        )

        # Compact clickable source chips inside bottom of card when sources are attached
        if self._source_rects:
            chip_font = QFont("Segoe UI")
            chip_font.setPointSizeF(7.6)
            chip_font.setWeight(QFont.Weight.DemiBold)
            chip_fm = QFontMetricsF(chip_font)
            p.setFont(chip_font)
            for idx, (srect, _url) in enumerate(self._source_rects):
                hovered = self._hover_btn == f"source:{idx}"
                if is_dark:
                    bg = QColor(30, 58, 138, 165 if hovered else 115)
                    rim = QColor(125, 211, 252, 165 if hovered else 95)
                    fg = QColor("#e0f2fe")
                else:
                    bg = QColor(219, 234, 254, 240 if hovered else 205)
                    rim = QColor(37, 99, 235, 130 if hovered else 70)
                    fg = QColor("#1d4ed8")
                p.setBrush(bg)
                p.setPen(QPen(rim, 0.9))
                p.drawRoundedRect(srect, srect.height() * 0.5, srect.height() * 0.5)
                p.setPen(fg)
                src_title = self._sources[idx]["title"] if idx < len(self._sources) else "Fuente"
                elided = chip_fm.elidedText(src_title, Qt.TextElideMode.ElideRight, max(20.0, srect.width() - 12.0))
                p.drawText(srect.adjusted(6.0, 0.0, -6.0, 0.0), int(Qt.AlignmentFlag.AlignCenter), elided)

    def render_bar(
        self,
        p: QPainter,
        view_w: float,
        view_h: float,
        *,
        phase: float | None = None,
    ) -> None:
        """Draws the top frosted-white Skydive capsule and optional detached white response card."""
        if view_w <= 20.0 or view_h <= 20.0:
            return
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        self._layout_rects(view_w, view_h)
        cur_phase = self._phase if phase is None else float(phase)

        if self.is_collapsed:
            self._render_minimal_icon(p, self._pill_rect, cur_phase)
        else:
            # 1. Top minimalist frosted-white capsule pill, horizontally centered
            self._render_capsule(p, self._pill_rect, cur_phase)

            # 2. Detached floating white response card (8px transparent gap below capsule, reply_text only)
            if not self._card_rect.isEmpty():
                self._render_response_card(p, self._card_rect, cur_phase)

        p.restore()
