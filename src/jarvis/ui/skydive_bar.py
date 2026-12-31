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

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QUrl, Signal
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

from jarvis.core.desktop_turn import current_turn
from jarvis.core.skydive_v127 import ZeroRetentionStatus, format_zero_retention_badge
from jarvis.core.skydive_v132_handoff import create_skydive_session_state
from jarvis.ui.minimal_orb import draw_red_skydive_badge
from jarvis.ui.session_controls import BRAND, ComposeFocus, SessionControls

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

_TASK_PILL_DOT_COLORS: dict[str, str] = {
    "running": "#0ea5e9",
    "succeeded": "#10b981",
    "uncertain": "#f59e0b",
    "unverified": "#f59e0b",
    "paused": "#f59e0b",
    "waiting_approval": "#f59e0b",
    "failed": "#ef4444",
    "blocked": "#ef4444",
    "cancelled": "#ef4444",
}

_FORBIDDEN_NON_SUCCESS_TOKENS: tuple[str, ...] = (
    "completado",
    "listo",
    "✓",
    "hecho",
    "éxito",
    "exito",
    "respondida",
)

_TRIAL_BANNER_TOKENS: tuple[str, ...] = (
    "trial",
    "preview",
    "experimental",
    "prueba gratuita",
    "versión de prueba",
    "version de prueba",
    "beta",
)

_WAVE_ENVELOPE: tuple[float, ...] = (0.42, 0.70, 0.92, 1.00, 0.92, 0.70, 0.42)
_BACKDROP_LUMINANCE_THRESHOLD: float = 140.0


def _sample_win32_backdrop_luminance(
    points: list[tuple[int, int]],
    *,
    user32: Any = None,
    gdi32: Any = None,
) -> float | None:
    """Samples a handful of desktop pixels via Win32 GetDC(0)+GetPixel (<0.5 ms, 0 screenshots, 0 disk/cloud)."""
    if not points:
        return None
    if user32 is None or gdi32 is None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        try:
            user32 = user32 or ctypes.windll.user32
            gdi32 = gdi32 or ctypes.windll.gdi32
        except Exception:
            return None
    hdc = 0
    try:
        hdc = int(user32.GetDC(0) or 0)
        if hdc == 0:
            return None
        samples: list[float] = []
        for px, py in points:
            cref = int(gdi32.GetPixel(hdc, int(px), int(py)))
            if cref < 0 or cref == 0xFFFFFFFF:
                continue
            r = cref & 0xFF
            g = (cref >> 8) & 0xFF
            b = (cref >> 16) & 0xFF
            samples.append(0.299 * float(r) + 0.587 * float(g) + 0.114 * float(b))
        if not samples:
            return None
        samples.sort()
        return samples[len(samples) // 2]
    except Exception:
        return None
    finally:
        if hdc:
            try:
                user32.ReleaseDC(0, hdc)
            except Exception:
                pass


class GlobalSkydiveHotkeyListener(QWidget):
    """Lightweight Windows global summon hotkey (Ctrl+Space / Alt+Space / Ctrl+Shift+Space), Ctrl+Shift+D, Ctrl+Shift+C, Ctrl+Shift+X."""

    VALID_SUMMON_HOTKEYS: tuple[str, ...] = ("ctrl+space", "alt+space", "ctrl+shift+space")

    triggered = Signal()
    stop_triggered = Signal()
    double_escape = Signal()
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
        from jarvis.ui.guidance_overlay import DoubleEscapeStopDetector

        escapes = DoubleEscapeStopDetector(window_s=1.0)
        prev_escape = False
        prev_summon = False
        prev_stop = False
        prev_toggle_input = False
        prev_clear_guide = False
        while not self._stop_evt.is_set():
            try:
                esc_down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
                if esc_down and not prev_escape and escapes.record_escape():
                    self.double_escape.emit()
                prev_escape = esc_down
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
            self._stop_evt.wait(0.02)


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
        self.setWindowTitle(f"{BRAND} — Entrada rápida")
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
        self.input.setPlaceholderText("Escribe a Nova Agent… (Enter para enviar · Esc para cerrar)")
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


class SkydiveTaskStatusPillWidget(QWidget):
    """Compact under-bar / under-cloud status pill with inline circular STOP button."""

    MIN_WIDTH = 132
    MAX_WIDTH = 340
    HEIGHT = 28
    STOP_BTN_DIAMETER = 18.0
    _INTERACTIVE_STOP_STATES: frozenset[str] = frozenset({"running", "paused", "waiting_approval"})

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        on_stop_clicked: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._text: str = ""
        self._state: str = "idle"
        self._kind: str = ""
        self._verified: bool | None = None
        self._theme: str = "light"
        self._phase: float = 0.0
        self._on_stop_clicked = on_stop_clicked
        self._stop_btn_rect = QRectF()
        self._hover_stop: bool = False

        self.setWindowTitle(f"{BRAND} — Estado de la tarea")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.resize(self.MIN_WIDTH, self.HEIGHT)

    @property
    def pill_text(self) -> str:
        return self._text

    @property
    def pill_state(self) -> str:
        return self._state

    @property
    def pill_kind(self) -> str:
        return self._kind

    @property
    def pill_verified(self) -> bool | None:
        return self._verified

    @classmethod
    def _has_stop_button_for_state(cls, state: str) -> bool:
        return str(state or "").strip().lower() in cls._INTERACTIVE_STOP_STATES

    @property
    def stop_button_visible(self) -> bool:
        return bool(self._text and self._has_stop_button_for_state(self._state))

    @property
    def stop_btn_rect(self) -> QRectF:
        if self.stop_button_visible and self._stop_btn_rect.isEmpty():
            self._layout_stop_btn_rect(float(self.width()), float(self.height()))
        return QRectF(self._stop_btn_rect)

    def set_on_stop_clicked(self, callback: Callable[[], None] | None) -> None:
        self._on_stop_clicked = callback

    def _sync_mouse_interactivity(self) -> None:
        interactive = self.stop_button_visible
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not interactive)
        if not interactive and self._hover_stop:
            self._hover_stop = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.setToolTip("")

    def _layout_stop_btn_rect(self, view_w: float, view_h: float) -> QRectF:
        if not self.stop_button_visible or view_w <= 48.0 or view_h <= 16.0:
            self._stop_btn_rect = QRectF()
            return QRectF()
        rect = QRectF(1.0, 1.0, view_w - 2.0, view_h - 2.0)
        stop_d = min(self.STOP_BTN_DIAMETER, max(14.0, rect.height() - 6.0))
        stop_x = rect.right() - 4.0 - stop_d
        stop_y = rect.center().y() - stop_d * 0.5
        self._stop_btn_rect = QRectF(stop_x, stop_y, stop_d, stop_d)
        return QRectF(self._stop_btn_rect)

    def set_theme(self, theme: str) -> None:
        nxt = "dark" if str(theme or "light").strip().lower() == "dark" else "light"
        if nxt != self._theme:
            self._theme = nxt
            self.update()

    def set_phase(self, phase: float) -> None:
        self._phase = float(phase)
        if self.isVisible() and self._state == "running":
            self.update()

    def _compute_width(self, text: str) -> int:
        font = QFont("Segoe UI")
        font.setPointSizeF(8.4)
        font.setWeight(QFont.Weight.DemiBold)
        tw = QFontMetricsF(font).horizontalAdvance(str(text or ""))
        extra = 62.0 if (text and self._has_stop_button_for_state(self._state)) else 38.0
        return int(max(self.MIN_WIDTH, min(self.MAX_WIDTH, round(tw + extra))))

    def set_status(
        self,
        *,
        text: str,
        state: str,
        kind: str = "task",
        verified: bool | None = None,
        theme: str | None = None,
        resize_now: bool = True,
    ) -> None:
        self._text = str(text or "").strip()[:44]
        self._state = str(state or "idle").strip().lower()
        self._kind = str(kind or "").strip().lower()
        self._verified = verified
        if theme is not None:
            self._theme = "dark" if str(theme).strip().lower() == "dark" else "light"
        self._sync_mouse_interactivity()
        if resize_now:
            w = self._compute_width(self._text)
            if self.width() != w or self.height() != self.HEIGHT:
                self.resize(w, self.HEIGHT)
            self._layout_stop_btn_rect(float(self.width()), float(self.height()))
            self.update()

    def clear(self) -> None:
        self._text = ""
        self._state = "idle"
        self._kind = ""
        self._verified = None
        self._stop_btn_rect = QRectF()
        self._hover_stop = False
        self._sync_mouse_interactivity()
        if self.isVisible():
            self.hide()

    def reposition_below(
        self,
        anchor_x: int,
        anchor_y: int,
        anchor_w: int,
        anchor_h: int,
        *,
        gap: int = 6,
    ) -> None:
        w = self._compute_width(self._text)
        h = self.HEIGHT
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            left, top, sw, sh = geo.left(), geo.top(), geo.width(), geo.height()
        else:
            left, top, sw, sh = 0, 0, 1280, 720
        x = max(left + 8, min(left + sw - w - 8, anchor_x + (anchor_w - w) // 2))
        y = max(top + 8, min(top + sh - h - 8, anchor_y + anchor_h + gap))
        self.setGeometry(x, y, w, h)
        self._layout_stop_btn_rect(float(w), float(h))

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._layout_stop_btn_rect(float(self.width()), float(self.height()))
        super().resizeEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self.stop_button_visible:
            stop_rect = self.stop_btn_rect
            if not stop_rect.isEmpty() and stop_rect.adjusted(-2.5, -2.5, 2.5, 2.5).contains(event.position()):
                self._hover_stop = False
                self.update()
                if self._on_stop_clicked is not None:
                    self._on_stop_clicked()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self.stop_button_visible:
            stop_rect = self.stop_btn_rect
            over = not stop_rect.isEmpty() and stop_rect.adjusted(-2.5, -2.5, 2.5, 2.5).contains(event.position())
            if over != self._hover_stop:
                self._hover_stop = over
                self.setCursor(Qt.CursorShape.PointingHandCursor if over else Qt.CursorShape.ArrowCursor)
                self.setToolTip("Detener (STOP)" if over else "")
                self.update()
            if over:
                event.accept()
                return
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._hover_stop:
            self._hover_stop = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.setToolTip("")
            self.update()
        super().leaveEvent(event)

    def render_pill(
        self,
        p: QPainter,
        view_w: float,
        view_h: float,
        *,
        phase: float | None = None,
    ) -> None:
        if view_w <= 20.0 or view_h <= 12.0 or not self._text:
            return
        cur_phase = self._phase if phase is None else float(phase)
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        rect = QRectF(1.0, 1.0, view_w - 2.0, view_h - 2.0)
        rad = rect.height() * 0.5
        is_dark = self._theme == "dark"
        stop_rect = self._layout_stop_btn_rect(view_w, view_h)

        # Subtle ambient shadow
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(15, 23, 42, 22))
        p.drawRoundedRect(rect.adjusted(-0.8, 1.0, 0.8, 2.0), rad, rad)

        grad = QLinearGradient(rect.left(), rect.top(), rect.left(), rect.bottom())
        if is_dark:
            grad.setColorAt(0.0, QColor(15, 23, 42, 246))
            grad.setColorAt(1.0, QColor(24, 34, 52, 242))
            border_col = QColor(248, 250, 252, 46)
            txt_col = QColor("#f8fafc")
        else:
            grad.setColorAt(0.0, QColor(255, 255, 255, 248))
            grad.setColorAt(1.0, QColor(244, 247, 252, 244))
            border_col = QColor(15, 23, 42, 30)
            txt_col = QColor("#0f172a")

        p.setBrush(grad)
        p.setPen(QPen(border_col, 1.0))
        p.drawRoundedRect(rect, rad, rad)

        # Status dot (animated breathing halo while running)
        dot_hex = _TASK_PILL_DOT_COLORS.get(self._state, "#6366f1")
        if self._state == "running" and self._kind != "query":
            dot_hex = "#6366f1"
        dot_col = QColor(dot_hex)
        cy = rect.center().y()
        dot_cx = rect.left() + 13.0
        p.setPen(Qt.PenStyle.NoPen)
        if self._state == "running":
            pulse = 0.5 + 0.5 * math.sin(cur_phase * 2.4)
            halo_alpha = int(42 + pulse * 68)
            p.setBrush(QColor(dot_col.red(), dot_col.green(), dot_col.blue(), halo_alpha))
            p.drawEllipse(QPointF(dot_cx, cy), 5.2 + pulse * 1.4, 5.2 + pulse * 1.4)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(dot_cx, cy), 3.1, 3.1)

        # Crisp status label
        font = QFont("Segoe UI")
        font.setPointSizeF(8.4)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        if self._state in ("failed", "blocked", "cancelled"):
            p.setPen(QColor("#fca5a5") if is_dark else QColor("#b91c1c"))
        elif self._state in ("uncertain", "unverified", "paused", "waiting_approval"):
            p.setPen(QColor("#fcd34d") if is_dark else QColor("#b45309"))
        elif self._state == "succeeded" and self._verified is True:
            p.setPen(QColor("#6ee7b7") if is_dark else QColor("#047857"))
        else:
            p.setPen(txt_col)

        lbl_left = dot_cx + 8.5
        lbl_right = (stop_rect.left() - 6.0) if not stop_rect.isEmpty() else (rect.right() - 10.0)
        lbl_w = max(24.0, lbl_right - lbl_left)
        elided = QFontMetricsF(font).elidedText(self._text, Qt.TextElideMode.ElideRight, lbl_w)
        p.drawText(
            QRectF(lbl_left, rect.top(), lbl_w, rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided,
        )

        # Inline circular STOP button (●■) on the right edge while task is active/paused
        if not stop_rect.isEmpty():
            if self._hover_stop:
                stop_bg = QColor("#dc2626")
                stop_rim = QColor(254, 202, 202, 130)
            elif is_dark:
                stop_bg = QColor("#3f3f46")
                stop_rim = QColor(248, 250, 252, 72)
            else:
                stop_bg = QColor("#18181b")
                stop_rim = QColor(15, 23, 42, 48)
            p.setBrush(stop_bg)
            p.setPen(QPen(stop_rim, 0.85))
            p.drawEllipse(stop_rect)

            sq = max(5.4, min(7.2, stop_rect.width() * 0.36))
            sc = stop_rect.center()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffffff"))
            p.drawRoundedRect(QRectF(sc.x() - sq * 0.5, sc.y() - sq * 0.5, sq, sq), 1.4, 1.4)

        p.restore()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        if not self._text:
            return
        p = QPainter(self)
        try:
            self.render_pill(p, float(self.width()), float(self.height()), phase=self._phase)
        finally:
            p.end()


class SkydiveFloatingBarWidget(QWidget):
    """Minimal Skydive-style floating capsule bar with discreet menu, on-demand reply card, and collapsible cloud."""

    TICK_MS = 60
    RESPONSE_TTL_S = 18.0
    STREAMING_RESPONSE_TTL_S = 6.5
    THINKING_WATCHDOG_S = 20.0
    ORPHAN_STREAM_WATCHDOG_S = 20.0
    STALE_STREAM_WATCHDOG_S = 45.0
    BACKDROP_LUMINANCE_THRESHOLD = _BACKDROP_LUMINANCE_THRESHOLD
    TASK_PILL_DONE_TTL_S = 2.2
    TASK_PILL_ERROR_TTL_S = 3.2
    TASK_PILL_GAP = 6
    MINIMAL_ICON_WIDTH = 136
    MINIMAL_ICON_HEIGHT = 104
    MINIMAL_ICON_HEIGHT_WITH_MARKS = 132
    AUTO_COLLAPSE_DELAY_S = 1.1
    CAPSULE_WIDTH = 340
    CAPSULE_WIDTH_WITH_MARKS = 404
    CAPSULE_HEIGHT = 42
    CAPSULE_TOP = 1
    CARD_GAP = 8
    CARD_MIN_WIDTH = 340
    CARD_MAX_WIDTH = 468
    COMPACT_WIDTH = 344
    COMPACT_WIDTH_WITH_MARKS = 408
    COMPACT_HEIGHT = 44
    MAX_WIDTH = 492
    MIN_EXPANDED_HEIGHT = 110
    MIN_LIVE_PILL_HEIGHT = 96
    MAX_EXPANDED_HEIGHT = 188
    TOP_MARGIN = 14
    _VALID_MOUSE_SPEED_PRESETS: tuple[str, ...] = ("deliberate", "balanced", "fast")

    def set_keep_focus_in_bar(self, enabled: bool) -> None:
        """Keep text composer focus inside the bar while NOVA operates other apps."""
        self.keep_focus_in_bar = bool(enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not self.keep_focus_in_bar)

    def set_mouse_speed_preset(self, preset: str) -> str:
        """Set visual cursor/interaction speed preset ('deliberate', 'balanced', 'fast')."""
        norm = str(preset or "").strip().lower()
        if norm not in self._VALID_MOUSE_SPEED_PRESETS:
            norm = "fast"
        self.mouse_speed_preset = norm
        try:
            from jarvis.tools import windows_control

            windows_control.set_mouse_speed_preset(norm)
        except Exception:
            pass
        return self.mouse_speed_preset

    STREAMING_CURSOR_DOT = "●"

    _wake_signal = Signal()

    def __init__(
        self,
        runtime: Any,
        *,
        minimal_dock: bool = False,
        auto_show_reply_card: bool = False,
        suppress_live_stream_card: bool = False,
        on_exit_silent: Callable[[], None] | None = None,
        on_submit_text: Callable[[str], None] | None = None,
        on_new_note: Callable[[], None] | None = None,
        on_open_panel: Callable[[], None] | None = None,
        on_open_url: Callable[[str], None] | None = None,
        on_hotkey_changed: Callable[[str], None] | None = None,
        on_edit_instructions: Callable[[], None] | None = None,
        on_toggle_cloud_screen: Callable[[], None] | None = None,
        on_quick_toggle_screen_ai: Callable[[], bool] | None = None,
        on_cloud_screen_changed: Callable[[], None] | None = None,
        backdrop_luminance_probe: Callable[[], float | None] | None = None,
        keep_visible_in_voice_mode: Callable[[], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self._minimal_dock = bool(minimal_dock)
        self.auto_show_reply_card = bool(auto_show_reply_card)
        self.suppress_live_stream_card = bool(suppress_live_stream_card)
        self._expanded = not self._minimal_dock
        self._cloud_mode: bool = False
        self._auto_collapse_on_work: bool = False
        self._hover_collapse_deadline: float = 0.0
        self._pinned_open: bool = False
        self._user_dismissed: bool = False
        self._stopped_dismissed: bool = False
        self._suppress_mode_hide_until: float = 0.0
        self._keep_visible_in_voice_mode = keep_visible_in_voice_mode
        self._on_exit_silent = on_exit_silent
        self._on_submit_text = on_submit_text
        self._on_new_note = on_new_note
        self._on_open_panel = on_open_panel
        self._on_open_url = on_open_url
        self._on_hotkey_changed = on_hotkey_changed
        self._on_edit_instructions = on_edit_instructions
        self._on_toggle_cloud_screen = on_toggle_cloud_screen
        self._on_quick_toggle_screen_ai = on_quick_toggle_screen_ai
        self._on_cloud_screen_changed = on_cloud_screen_changed
        self._backdrop_luminance_probe = backdrop_luminance_probe
        self._adaptive_card_theme: str | None = None
        self._live_stream_card: bool = False
        self._q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._active = False
        self._state = "listening"
        self._paused = False
        _init_voice = getattr(runtime, "voice", None)
        self._voice_passive_snapshot: bool | None = (
            bool(_init_voice.passive_listening)
            if _init_voice is not None and hasattr(_init_voice, "passive_listening")
            else None
        )
        self._passive_listening: bool = (
            True if self._voice_passive_snapshot is None else self._voice_passive_snapshot
        )
        self._status = "Escuchando"
        self._user_text = ""
        self._reply_text = ""
        self._reply_card_open = False
        self._last_reply_text = ""
        self._last_sources: list[dict[str, str]] = []
        self._reply_history: list[str] = []
        self._sources: list[dict[str, str]] = []
        self._source_rects: list[tuple[QRectF, str]] = []
        self._streaming = False
        self._thinking_since: float = 0.0
        self._streaming_last_chunk_ts: float = 0.0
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
        self._inline_input_rect = QRectF()
        self._clear_marks_btn_rect = QRectF()
        self._mode_btn_rect = QRectF()
        self._screen_ai_btn_rect = QRectF()
        self._pause_btn_rect = QRectF()
        self._type_btn_rect = QRectF()
        self._stop_btn_rect = QRectF()
        self._exit_btn_rect = QRectF()
        self._expand_panel_btn_rect = QRectF()
        self._collapse_cloud_btn_rect = QRectF()
        self._menu_btn_rect = QRectF()
        self._close_btn_rect = QRectF()
        self._div_x = 0.0
        self._active_annotations_count = 0
        self._task_pill_visible: bool = False
        self._task_pill_text: str = ""
        self.keep_focus_in_bar: bool = False
        self.mouse_speed_preset: str = "fast"
        self.skydive_session_state = create_skydive_session_state()
        self._task_pill_state: str = "idle"
        self._task_pill_kind: str = ""
        self._task_pill_verified: bool | None = None
        self._task_pill_task_id: str = ""
        self._task_pill_expires_at: float = 0.0
        self._task_pill_owned_ids: set[str] = set()
        self._active_task_pills: dict[str, dict[str, Any]] = {}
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
        self.task_pill = SkydiveTaskStatusPillWidget(on_stop_clicked=self._trigger_stop)
        self._composing = False
        self._return_pressed = False
        self._compose_focus = ComposeFocus()
        self.controls = SessionControls(self)
        self.inline_input = QLineEdit(self)
        self.inline_input.setAccessibleName(f"Habla o escribe a {BRAND}")
        self.inline_input.setToolTip("Escribe o corrige una orden · Ctrl+D micrófono · Ctrl+G guía · Ctrl+R respuesta")
        self.inline_input.setPlaceholderText("Habla o escribe")
        self.inline_input.returnPressed.connect(self._handle_inline_submit)
        self.inline_input.installEventFilter(self)
        self._sync_inline_input_style()
        self.inline_input.hide()

        self.setWindowTitle(f"{BRAND} — Barra flotante")
        self.setAccessibleName(self.windowTitle())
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
                "agent.task_pill",
                "task.updated",
                "agent.thinking",
                "agent.cursor",
                "agent.safety_stop",
                "agent.redirecting",
                "agent.paused",
                "agent.voice_state",
                "agent.passive_listening",
                "agent.guidance",
                "agent.guidance_interaction",
            ):
                self._sub_ids.append(bus.subscribe(topic, self._on_bus_event))

    # ------------------------------------------------------------------ state properties
    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def has_active_annotations(self) -> bool:
        return self._active_annotations_count > 0

    @property
    def active_annotations_count(self) -> int:
        return self._active_annotations_count

    @property
    def clear_marks_btn_rect(self) -> QRectF:
        return QRectF(self._clear_marks_btn_rect)

    @property
    def reply_text(self) -> str:
        return self._reply_text

    @property
    def last_reply_text(self) -> str:
        return self._last_reply_text

    @property
    def reply_history(self) -> list[str]:
        return list(self._reply_history)

    @property
    def reply_card_visible(self) -> bool:
        return bool(
            self._active
            and not self._user_dismissed
            and not self.is_collapsed
            and self._reply_card_open
            and bool(self._reply_text)
            and not self._card_rect.isEmpty()
        )

    @property
    def adaptive_card_theme(self) -> str:
        if (
            self._backdrop_luminance_probe is None
            and self._reply_card_open
            and self._adaptive_card_theme in ("dark", "light")
        ):
            return self._adaptive_card_theme
        return self._resolve_adaptive_card_theme(refresh=False)

    @property
    def streaming_reply_active(self) -> bool:
        return bool(self.reply_card_visible and self._streaming)

    @property
    def streaming_cursor_dot_visible(self) -> bool:
        return bool(self.reply_card_visible and self._streaming)

    @property
    def response_card_eyebrow_visible(self) -> bool:
        return bool(self.reply_card_visible and not self._live_stream_card and not self._streaming)

    def live_stream_pill_text_with_cursor(self) -> str:
        txt = str(self._reply_text or "")
        if not txt:
            return ""
        if self.streaming_cursor_dot_visible:
            return f"{txt} {self.STREAMING_CURSOR_DOT}"
        return txt

    def set_backdrop_luminance_probe(self, probe: Callable[[], float | None] | None) -> None:
        """Injects a deterministic luminance probe (0..255) for adaptive black/white bubble contrast."""
        self._backdrop_luminance_probe = probe
        self._adaptive_card_theme = None

    def _backdrop_sample_points_physical(self) -> list[tuple[int, int]]:
        screen = self.screen() or QGuiApplication.primaryScreen()
        try:
            raw_dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
        except Exception:
            raw_dpr = 1.0
        dpr = raw_dpr if math.isfinite(raw_dpr) and raw_dpr >= 1.0 else 1.0
        avail_left, avail_top, avail_w, avail_h = self._screen_rect()
        bar_w = max(self.COMPACT_WIDTH, self.width())
        cx = self.x() + (bar_w // 2) if self.isVisible() else (avail_left + avail_w // 2)
        bar_top = self.y() if self.isVisible() else (avail_top + self.TOP_MARGIN)
        pill_bottom = bar_top + self.CAPSULE_TOP + self.CAPSULE_HEIGHT
        band_y1 = max(avail_top + 4, min(avail_top + avail_h - 8, pill_bottom + self.CARD_GAP + 14))
        band_y2 = max(avail_top + 4, min(avail_top + avail_h - 8, pill_bottom + self.CARD_GAP + 44))
        dx = max(44, min(140, bar_w // 3))
        logical_pts = [
            (cx, band_y1),
            (max(avail_left + 4, cx - dx), band_y1),
            (min(avail_left + avail_w - 4, cx + dx), band_y1),
            (max(avail_left + 4, cx - dx // 2), band_y2),
            (min(avail_left + avail_w - 4, cx + dx // 2), band_y2),
        ]
        return [(int(round(lx * dpr)), int(round(ly * dpr))) for lx, ly in logical_pts]

    def _sample_backdrop_luminance(self) -> float | None:
        if self._backdrop_luminance_probe is not None:
            try:
                raw = self._backdrop_luminance_probe()
            except Exception:
                return None
            if raw is None:
                return None
            try:
                val = float(raw)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(val):
                return None
            return max(0.0, min(255.0, val))
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return None
        return _sample_win32_backdrop_luminance(self._backdrop_sample_points_physical())

    def _resolve_adaptive_card_theme(self, *, refresh: bool = False) -> str:
        """Selects dark (#0f172a) bubble on bright backdrop (>=140) and white (#ffffff) on dark backdrop (<140)."""
        if (
            not refresh
            and self._backdrop_luminance_probe is None
            and self._reply_card_open
            and self._adaptive_card_theme in ("dark", "light")
        ):
            return self._adaptive_card_theme
        lum = self._sample_backdrop_luminance()
        if lum is not None:
            theme = "dark" if lum >= self.BACKDROP_LUMINANCE_THRESHOLD else "light"
            self._adaptive_card_theme = theme
            return theme
        fallback = self._bar_theme()
        self._adaptive_card_theme = fallback
        return fallback

    def _hide_reply_bubble_state(self) -> bool:
        """Clears transient bubble state while preserving `_last_reply_text` and `_reply_history`."""
        was_open = bool(self._reply_card_open or self._reply_text or self._streaming)
        self._reply_text = ""
        self._reply_card_open = False
        self._live_stream_card = False
        self._adaptive_card_theme = None
        self._sources = []
        self._source_rects = []
        self._streaming = False
        self._streaming_last_chunk_ts = 0.0
        self._reply_expires_at = 0.0
        self._hovering_card = False
        if self._hover_btn == "card_dismiss":
            self._hover_btn = None
        return was_open

    @property
    def is_user_dismissed(self) -> bool:
        return self._user_dismissed

    @property
    def is_stopped_dismissed(self) -> bool:
        return self._stopped_dismissed

    @property
    def voice_pause_btn_rect(self) -> QRectF:
        return QRectF(self._wave_rect)

    @property
    def visible_bar_controls(self) -> dict[str, QRectF]:
        self._ensure_layout_rects()
        controls: dict[str, QRectF] = {}
        if self.is_collapsed:
            if not self._badge_rect.isEmpty():
                controls["cloud_badge"] = QRectF(self._badge_rect)
            if not self._stop_btn_rect.isEmpty():
                controls["stop"] = QRectF(self._stop_btn_rect)
            if not self._clear_marks_btn_rect.isEmpty():
                controls["clear_marks"] = QRectF(self._clear_marks_btn_rect)
            return controls
        if not self._wave_rect.isEmpty():
            controls["voice_pause"] = QRectF(self._wave_rect)
        if not self._inline_input_rect.isEmpty():
            controls["inline_input"] = QRectF(self._inline_input_rect)
        if not self._clear_marks_btn_rect.isEmpty():
            controls["clear_marks"] = QRectF(self._clear_marks_btn_rect)
        if not self._stop_btn_rect.isEmpty():
            controls["stop"] = QRectF(self._stop_btn_rect)
        if not self._menu_btn_rect.isEmpty():
            controls["menu"] = QRectF(self._menu_btn_rect)
        if not self._close_btn_rect.isEmpty():
            controls["close"] = QRectF(self._close_btn_rect)
        return controls

    @property
    def sources(self) -> list[dict[str, str]]:
        return [dict(item) for item in self._sources]

    @property
    def source_hit_rects(self) -> list[tuple[QRectF, str]]:
        return list(self._source_rects)

    @property
    def is_paused(self) -> bool:
        return self._paused

    def _sync_passive_listening_from_voice(self) -> bool:
        voice = getattr(self.runtime, "voice", None)
        if voice is not None and hasattr(voice, "passive_listening"):
            cur = bool(getattr(voice, "passive_listening"))
            if cur != self._voice_passive_snapshot:
                self._voice_passive_snapshot = cur
                self._passive_listening = cur
        return bool(self._passive_listening)

    @property
    def passive_listening_enabled(self) -> bool:
        return self._sync_passive_listening_from_voice()

    @property
    def live_state(self) -> str:
        return self._state

    @property
    def live_state_label(self) -> str:
        if self._state == "stopped":
            return "Detenido (STOP)"
        if self._state == "paused" or self._paused:
            return "Pausado"
        if self._is_mic_muted():
            return "Silenciado"
        if self._state == "thinking":
            return "Pensando"
        if self._state == "acting":
            raw_act = str(self._status or "").strip()
            return raw_act or "Actuando"
        if self._state == "writing":
            return "Escribiendo"
        if self._state == "reply":
            return str(self._status or "Listo").strip() or "Listo"
        raw = str(self._status or "Escuchando").strip()
        if raw.lower() == "mic silenciado":
            return "Silenciado"
        return raw or "Escuchando"

    @property
    def screen_ai_active(self) -> bool:
        consent = getattr(self.runtime, "screen_consent", None)
        if consent is None or not consent.is_active():
            return False
        router = getattr(self.runtime, "router", None)
        if router is not None and hasattr(router, "screen_cloud_allowed"):
            try:
                return bool(router.screen_cloud_allowed())
            except Exception:
                return False
        return True

    @property
    def screen_ai_label(self) -> str:
        consent = getattr(self.runtime, "screen_consent", None)
        enabled = bool(consent and consent.is_active())
        if not enabled:
            return "Pantalla IA: OFF"
        if self.screen_ai_active:
            return "Pantalla IA: ON"
        return "Pantalla IA: BLOQUEADA"

    @property
    def screen_ai_menu_status(self) -> str:
        consent = getattr(self.runtime, "screen_consent", None)
        enabled = bool(consent and consent.is_active())
        if not enabled:
            return "Desactivada"
        if self.screen_ai_active:
            return "Activa"
        return "Bloqueada"

    def _sync_accessible_identity(self, screen: str | None = None) -> None:
        cloud = self.is_collapsed
        title = f"{BRAND} — " + ("Nube flotante" if cloud else "Barra flotante")
        state = self._collapsed_status_label() if cloud else self.live_state_label
        info = f"{title} · {state} · {screen or self.screen_ai_label}"
        if cloud:
            info += "\nHaz clic para abrir la barra o arrastra para mover la nube."
        if self.windowTitle() != title:
            self.setWindowTitle(title)
        if self.accessibleName() != title:
            self.setAccessibleName(title)
        if self.accessibleDescription() != info:
            self.setAccessibleDescription(info)
        if not self._hover_btn:
            self.setToolTip(info)

    def refresh_screen_ai_indicator(self) -> str:
        lbl = self.screen_ai_label
        self._sync_accessible_identity(lbl)
        self.update()
        return lbl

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
            and not (self._reply_card_open and bool(self._reply_text))
            and not self.composer.isVisible()
        )

    @property
    def is_cloud_mode(self) -> bool:
        return self.is_collapsed

    @property
    def is_bar_mode(self) -> bool:
        return not self.is_collapsed

    @property
    def auto_collapse_on_work(self) -> bool:
        return self._auto_collapse_on_work

    @property
    def task_pill_visible(self) -> bool:
        return self._task_pill_visible

    @property
    def task_pill_text(self) -> str:
        return self._task_pill_text

    @property
    def task_pill_state(self) -> str:
        return self._task_pill_state

    @property
    def task_pill_kind(self) -> str:
        return self._task_pill_kind

    @property
    def task_pill_verified(self) -> bool | None:
        return self._task_pill_verified

    @property
    def menu_btn_rect(self) -> QRectF:
        return QRectF(self._menu_btn_rect)

    @property
    def collapse_cloud_btn_rect(self) -> QRectF:
        return QRectF(self._collapse_cloud_btn_rect)

    @property
    def inline_input_rect(self) -> QRectF:
        return QRectF(self._inline_input_rect)

    @property
    def has_trial_notice(self) -> bool:
        samples = (
            self.windowTitle(),
            self.toolTip(),
            self.inline_input.placeholderText(),
            self._status,
            self._task_pill_text,
        )
        blob = " ".join(str(s or "").lower() for s in samples)
        return any(tok in blob for tok in _TRIAL_BANNER_TOKENS)

    def set_auto_collapse_on_work(self, enabled: bool) -> bool:
        self._auto_collapse_on_work = bool(enabled)
        return self._auto_collapse_on_work

    @staticmethod
    def _is_explicit_user_summon(ev: dict[str, Any]) -> bool:
        return bool(ev.get("user_initiated") or ev.get("force_show"))

    def _record_reply(
        self,
        text: str,
        *,
        sources: list[dict[str, str]] | None = None,
        streaming: bool = False,
    ) -> str:
        clean = str(text or "").strip()[:420]
        if clean:
            self._last_reply_text = clean
            if not streaming and (not self._reply_history or self._reply_history[-1] != clean):
                self._reply_history.append(clean)
                if len(self._reply_history) > 50:
                    self._reply_history = self._reply_history[-50:]
        if sources is not None:
            self._last_sources = list(sources)
        return clean

    def show_reply_card_now(self, *, now: float | None = None) -> bool:
        """Explicitly opens the detached reply card on demand for the latest stored response."""
        if self._closed or not self._last_reply_text:
            return False
        self._finish_composing(restore=True)
        ts = time.monotonic() if now is None else float(now)
        self._user_dismissed = False
        self._stopped_dismissed = False
        self._active = True
        self._cloud_mode = False
        self._minimal_dock = False
        self._expanded = True
        self._hover_collapse_deadline = 0.0
        self._reply_text = self._last_reply_text
        self._sources = list(self._last_sources)
        self._resolve_adaptive_card_theme(refresh=True)
        self._reply_card_open = True
        self._live_stream_card = False
        self._streaming = False
        self._reply_expires_at = ts + self.RESPONSE_TTL_S
        self._sync_geometry_and_visibility(should_show=True)
        return True

    def hide_reply_card(self) -> None:
        """Closes the on-demand reply card while preserving `_last_reply_text` and history."""
        self._dismiss_reply_card()

    def dismiss_bar(self, *, reason: str = "user_close") -> None:
        """Explicitly closes/hides the floating bar, task pill, and composer until user summons it again."""
        lv = getattr(self.runtime, "live_voice", None)
        lv_state = str(getattr(lv, "voice_control_state", "") or "").strip().lower() if lv is not None else ""
        is_stopped = (self._state == "stopped") or (lv_state == "stopped")
        self._finish_composing(restore=False)
        self._user_dismissed = True
        self._stopped_dismissed = bool(is_stopped)
        self._deactivate(preserve_state=True)
        if lv is not None and hasattr(lv, "on_bar_dismissed"):
            try:
                lv.on_bar_dismissed(stopped=self._stopped_dismissed)
            except TypeError:
                try:
                    lv.on_bar_dismissed()
                except Exception:
                    pass
            except Exception:
                pass

    def close_bar(self, *, reason: str = "user_close") -> None:
        """Alias for `dismiss_bar()`."""
        self.dismiss_bar(reason=reason)

    def summon_bar(self, *, user_initiated: bool = True, now: float | None = None) -> bool:
        """Explicit user-initiated reopen of the clean floating bar without reactivating revoked Screen AI."""
        if self._closed or not user_initiated:
            return False
        self._user_dismissed = False
        self._stopped_dismissed = False
        lv = getattr(self.runtime, "live_voice", None)
        if lv is not None and hasattr(lv, "on_bar_shown"):
            try:
                lv.on_bar_shown()
            except Exception:
                pass
        self.expand_to_bar(now=now, user_initiated=True)
        return True

    def expand_to_bar(self, *, now: float | None = None, user_initiated: bool = True) -> None:
        """Switches cleanly to persistent compact horizontal Skydive capsule bar mode."""
        if self._user_dismissed and not user_initiated:
            return
        if user_initiated:
            self._user_dismissed = False
            self._stopped_dismissed = False
        self._cloud_mode = False
        self._minimal_dock = False
        self._expanded = True
        self._hover_collapse_deadline = 0.0
        if not self._active:
            self._activate(status=self._status, now=now, user_initiated=user_initiated)
            return
        self._sync_geometry_and_visibility(should_show=True)

    def collapse_to_cloud(self) -> None:
        """Collapses the horizontal bar into the compact floating red cloud/flower with STOP & state accessible."""
        self._finish_composing(restore=True)
        self._cloud_mode = True
        self._hover_btn = None
        self._minimal_dock = True
        self._expanded = False
        self._hover_collapse_deadline = 0.0
        self._hide_reply_bubble_state()
        if self.composer.isVisible():
            self.composer.hide()
        self.inline_input.clearFocus()
        self.inline_input.hide()
        if self._active and not self._user_dismissed:
            self._sync_geometry_and_visibility(should_show=True)
        else:
            self._layout_rects(float(self.MINIMAL_ICON_WIDTH), float(self.MINIMAL_ICON_HEIGHT))
            self._sync_task_pill_position()

    def collapse_for_active_work(self) -> None:
        """Alias for collapsing into cloud/flower mode while NOVA executes work."""
        self.collapse_to_cloud()

    def focus_inline_input(self) -> bool:
        """Expands to bar mode if needed and focuses the embedded talk/type input."""
        if self._closed:
            return False
        if self.is_collapsed or not self._active:
            self.expand_to_bar()
        if not self.inline_input.isVisible():
            self._sync_inline_input_geometry()
        self._begin_composing()
        self.inline_input.setFocus(Qt.FocusReason.MouseFocusReason)
        return True

    def microphone_available(self) -> bool:
        lv = getattr(self.runtime, "live_voice", None)
        return bool(lv and (getattr(lv, "_mic_stream_open", False) or getattr(lv, "_local_stream_open", False))
                    and self._state not in ("stopped", "paused") and not self._paused)

    def connection_label(self) -> str:
        if self._state == "stopped":
            return "Detenido · Pantalla desconectada"
        if self._paused or self._state == "paused":
            return "En pausa · Reanuda con ▶"
        if self._task_pill_state == "running":
            return "Trabajando · Escribe para corregir"
        if self._is_mic_muted():
            return "Solo texto · Micrófono silenciado"
        lv = getattr(self.runtime, "live_voice", None)
        if lv is None:
            return "Texto disponible · Voz sin conexión"
        if getattr(lv, "_local_stream_open", False):
            return "Voz local · Reconocimiento sin Live"
        if getattr(lv, "_live_connected", False) and getattr(lv, "_mic_stream_open", False):
            return "Voz en vivo · Escuchando"
        if getattr(lv, "_voice_unavailable", False) or not getattr(lv, "running", False):
            return "Voz sin conexión · Puedes escribir"
        return "Conectando voz · Puedes escribir"

    def _begin_composing(self) -> None:
        self._compose_focus.remember(self)
        if not self._composing:
            self._composing = True
            self.inline_input.setPlaceholderText("Habla o escribe")
            self._hide_reply_bubble_state()
            # A passive overlay cannot accept keyboard input on Windows.
            # Switch only on an explicit click or summon, never on a bus event.
            self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, False)
        self._sync_geometry_and_visibility(should_show=True)
        self.activateWindow()

    def _finish_composing(self, *, restore: bool) -> None:
        if not self._composing:
            return
        if restore:
            self._compose_focus.release(self)
        self._composing = False
        self.inline_input.setPlaceholderText("Señala un control" if self.action_mode == "guide" else "Habla o escribe")
        self._compose_focus.target = None
        self.controls.hide()
        self.inline_input.clearFocus()
        self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)
        self._sync_geometry_and_visibility(should_show=self._active)

    def _sync_inline_input_style(self) -> None:
        is_dark = self._bar_theme() == "dark"
        pal = self.inline_input.palette()
        if is_dark:
            pal.setColor(QPalette.ColorRole.Text, QColor("#f8fafc"))
            pal.setColor(QPalette.ColorRole.PlaceholderText, QColor("#94a3b8"))
            self.inline_input.setStyleSheet(
                "QLineEdit {"
                " background: rgba(30, 41, 59, 215);"
                " border: 1px solid rgba(248, 250, 252, 38);"
                " border-radius: 12px;"
                " padding: 0px 9px;"
                " color: #f8fafc;"
                " font-family: 'Segoe UI';"
                " font-size: 11.5px;"
                " selection-background-color: #0284c7;"
                " selection-color: #f8fafc;"
                "}"
            )
        else:
            pal.setColor(QPalette.ColorRole.Text, QColor("#0f172a"))
            pal.setColor(QPalette.ColorRole.PlaceholderText, QColor("#64748b"))
            self.inline_input.setStyleSheet(
                "QLineEdit {"
                " background: rgba(255, 255, 255, 225);"
                " border: 1px solid rgba(15, 23, 42, 26);"
                " border-radius: 12px;"
                " padding: 0px 9px;"
                " color: #0f172a;"
                " font-family: 'Segoe UI';"
                " font-size: 11.5px;"
                " selection-background-color: #bae6fd;"
                " selection-color: #0f172a;"
                "}"
            )
        self.inline_input.setPalette(pal)

    def _sync_inline_input_geometry(self) -> None:
        if (
            self._closed
            or self._user_dismissed
            or self.is_collapsed
            or not self._active
            or self._inline_input_rect.width() < 48.0
        ):
            if self.inline_input.isVisible():
                self.inline_input.hide()
            return
        r = self._inline_input_rect
        self.inline_input.setGeometry(
            QRect(int(round(r.left())), int(round(r.top())), int(round(r.width())), int(round(r.height())))
        )
        if not self.inline_input.isVisible():
            self.inline_input.show()

    def _handle_inline_submit(self) -> None:
        txt = self.inline_input.text().strip()
        if not txt:
            return
        control = txt.casefold().strip(" .!?¡¿") in (
            "stop", "para", "detente", "cancela", "cancelar", "pausa", "pausar", "reanuda", "continuar", "continúa",
        )
        if not control and (self._paused or self._state == "stopped"):
            self._begin_composing()
            self.controls.notice("Pulsa ▶ para reanudar. Guardé el borrador.")
            return
        if not control and not self._compose_focus.release(self):
            self.controls.notice("Vuelve a la aplicación y abre Nova Agent.")
            return
        submit = self._on_submit_text or getattr(getattr(self.runtime, "live_voice", None), "submit_text_command", None)
        try:
            result = submit(txt) if submit else {"ok": False}
        except Exception:
            result = {"ok": False}
        if isinstance(result, dict) and (result.get("ok") is False or result.get("blocked")):
            self._begin_composing()
            self.inline_input.setFocus()
            reason = "Orden no aceptada. Conservé el borrador."
            if result.get("paused") or result.get("stopped"):
                reason = "Pulsa ▶ para reanudar. Guardé el borrador."
            elif result.get("error") == "visual_operation_busy":
                reason = "Edición en curso. Revisa antes de repetir."
            self.controls.notice(reason)
            return
        self.inline_input.clear()
        self._finish_composing(restore=True)
        if self._reply_card_open:
            self._dismiss_reply_card()

    def eventFilter(self, watched: Any, event: Any) -> bool:  # noqa: N802 - Qt API
        if watched is self.inline_input:
            ev_type = event.type()
            if ev_type in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease) and event.key() in (
                Qt.Key.Key_Return, Qt.Key.Key_Enter
            ):
                # Dispatch once on release. Enter still held down would be detected
                # as a human takeover by a fast local UIA step.
                if not event.isAutoRepeat():
                    if ev_type == QEvent.Type.KeyPress:
                        self._return_pressed = True
                    elif self._return_pressed:
                        self._return_pressed = False
                        self._handle_inline_submit()
                return True
            if ev_type == QEvent.Type.FocusOut:
                self._return_pressed = False
            if ev_type == QEvent.Type.KeyPress:
                if event.key() == Qt.Key.Key_Escape:
                    self._finish_composing(restore=True)
                    return True
                if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
                    if event.key() == Qt.Key.Key_R:
                        if self._last_reply_text:
                            self._finish_composing(restore=True)
                            self.show_reply_card_now()
                        else:
                            self.controls.notice("Todavía no hay respuestas.")
                        return True
                    if event.isAutoRepeat() and event.key() in (Qt.Key.Key_G, Qt.Key.Key_D):
                        return True
                    if event.key() == Qt.Key.Key_D:
                        self.controls.toggle_mic()
                        return True
                    if event.key() == Qt.Key.Key_G:
                        self.controls.switch()
                        return True
            if ev_type == QEvent.Type.MouseButtonPress:
                self._hover_collapse_deadline = 0.0
                self._begin_composing()
                self.inline_input.setFocus(Qt.FocusReason.MouseFocusReason)
        return super().eventFilter(watched, event)

    def clear_task_pill(self) -> None:
        self._task_pill_visible = False
        self._task_pill_text = ""
        self._task_pill_state = "idle"
        self._task_pill_kind = ""
        self._task_pill_verified = None
        self._task_pill_task_id = ""
        self._task_pill_expires_at = 0.0
        self.task_pill.clear()

    def _sync_task_pill_position(self) -> None:
        if (
            self._closed
            or self._user_dismissed
            or not self._active
            or not self._task_pill_visible
            or not self._task_pill_text
        ):
            if self.task_pill.isVisible():
                self.task_pill.hide()
            return
        self.task_pill.set_status(
            text=self._task_pill_text,
            state=self._task_pill_state,
            kind=self._task_pill_kind,
            verified=self._task_pill_verified,
            theme=self._bar_theme(),
            resize_now=False,
        )
        anchor_x, anchor_y, anchor_w, anchor_h = self.x(), self.y(), self.width(), self.height()
        if self.composer.isVisible():
            anchor_x = self.composer.x()
            anchor_y = self.composer.y()
            anchor_w = self.composer.width()
            anchor_h = self.composer.height()
        self.task_pill.reposition_below(
            anchor_x,
            anchor_y,
            anchor_w,
            anchor_h,
            gap=self.TASK_PILL_GAP,
        )
        self.task_pill.update()
        if self._active and not self._closed and not self._user_dismissed:
            if not self.task_pill.isVisible():
                self.task_pill.show()
            self.task_pill.raise_()
        elif self.task_pill.isVisible():
            self.task_pill.hide()

    @staticmethod
    def _sanitize_non_success_label(raw_label: str, default_label: str) -> str:
        clean = str(raw_label or "").strip()[:44]
        if not clean:
            return default_label
        low = clean.lower()
        if low.startswith("no completado") or low.startswith("sin verificar"):
            return clean
        if any(tok in low for tok in _FORBIDDEN_NON_SUCCESS_TOKENS):
            return default_label
        return clean

    def _apply_task_pill_event(self, ev: dict[str, Any], *, ts: float, from_primary: bool = True) -> None:
        phase = str(ev.get("phase") or "").strip().lower()
        task_id = str(ev.get("task_id") or "").strip()
        if phase == "clear":
            if task_id:
                self._active_task_pills.pop(task_id, None)
                if self._task_pill_task_id and task_id != self._task_pill_task_id:
                    return
                if self._active_task_pills:
                    fb_id, fb = next(reversed(self._active_task_pills.items()))
                    self._task_pill_task_id = fb_id
                    self._task_pill_state = fb["state"]
                    self._task_pill_kind = fb["kind"]
                    self._task_pill_verified = None
                    self._task_pill_text = fb["label"]
                    self._task_pill_expires_at = 0.0
                    self._task_pill_visible = True
                    self._sync_task_pill_position()
                    return
            else:
                self._active_task_pills.clear()
            self.clear_task_pill()
            return
        if self._user_dismissed or self._closed:
            self._active_task_pills.clear()
            self.clear_task_pill()
            return

        if self._state in ("paused", "stopped") and ev.get("status") not in (
            "paused",
            "cancelled",
            "stopped",
            "failed",
            "blocked",
            "error",
            "unverified",
            "waiting_approval",
        ):
            return
        raw_status = str(ev.get("status") or ("running" if phase == "running" else "")).strip().lower()
        is_terminal = (phase == "done") or raw_status in (
            "cancelled",
            "stopped",
            "paused",
            "interrupted",
            "paused_human_takeover",
            "waiting_approval",
            "uncertain",
            "failed",
            "blocked",
            "error",
            "unverified",
            "verification_failed",
            "succeeded",
        )
        if is_terminal and task_id and self._task_pill_state == "running" and self._task_pill_task_id and task_id != self._task_pill_task_id:
            self._active_task_pills.pop(task_id, None)
            if task_id in self._task_pill_owned_ids or not self._active_task_pills:
                return
            return
        if (
            is_terminal
            and task_id
            and self._task_pill_task_id
            and task_id != self._task_pill_task_id
            and task_id in self._task_pill_owned_ids
        ):
            return
        if from_primary and task_id:
            self._task_pill_owned_ids.add(task_id)
            if len(self._task_pill_owned_ids) > 128:
                keep = set(self._active_task_pills.keys()) | {task_id}
                self._task_pill_owned_ids = keep

        kind = str(ev.get("kind") or ("task" if not self._task_pill_visible else self._task_pill_kind) or "task").strip().lower()
        if kind not in ("query", "task", "guidance"):
            kind = "task"
        verified = ev.get("verified", None)
        ok = ev.get("ok", None)
        raw_label = str(ev.get("label") or "").strip()[:44]

        if phase == "running" or raw_status in ("running", "in_progress", "executing", "planning"):
            default_run = "Consultando..." if kind == "query" else "Ejecutando tarea..."
            eff_label = raw_label or default_run
            if task_id:
                self._active_task_pills[task_id] = {"label": eff_label, "kind": kind, "state": "running"}
            self._task_pill_state = "running"
            self._task_pill_kind = kind
            self._task_pill_verified = None
            self._task_pill_task_id = task_id
            self._task_pill_text = eff_label
            self._task_pill_expires_at = 0.0
            self._task_pill_visible = True
            if self._auto_collapse_on_work and self._active and not self.is_collapsed:
                self.collapse_for_active_work()
            self._sync_task_pill_position()
            return

        if task_id:
            self._active_task_pills.pop(task_id, None)
        # If another tracked task is still actively running, fall back to it instead of hiding the cloud!
        if self._active_task_pills and raw_status not in ("cancelled", "stopped", "paused", "waiting_approval"):
            fb_id, fb = next(reversed(self._active_task_pills.items()))
            self._task_pill_task_id = fb_id
            self._task_pill_state = fb["state"]
            self._task_pill_kind = fb["kind"]
            self._task_pill_verified = None
            self._task_pill_text = fb["label"]
            self._task_pill_expires_at = 0.0
            self._task_pill_visible = True
            self._sync_task_pill_position()
            return

        # Terminal phase: strictly enforce truthful non-success states!
        keep_persistent = False
        if raw_status in ("cancelled", "stopped"):
            norm_state = "cancelled"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "Detenido")
            ttl = self.TASK_PILL_DONE_TTL_S
        elif raw_status in ("paused", "interrupted", "paused_human_takeover"):
            norm_state = "paused"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "Pausado")
            ttl = 0.0
            keep_persistent = True
        elif raw_status == "waiting_approval":
            norm_state = "waiting_approval"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "Esperando aprobación")
            ttl = 0.0
            keep_persistent = True
        elif raw_status == "uncertain":
            norm_state = "uncertain"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "Objetivo incierto")
            ttl = self.TASK_PILL_ERROR_TTL_S
        elif raw_status in ("failed", "blocked", "error"):
            norm_state = "blocked" if raw_status == "blocked" else "failed"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "No completado")
            ttl = self.TASK_PILL_ERROR_TTL_S
        elif verified is False or raw_status in ("unverified", "verification_failed"):
            norm_state = "unverified"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "Sin verificar")
            ttl = self.TASK_PILL_ERROR_TTL_S
        elif ok is False:
            norm_state = "failed"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "No completado")
            ttl = self.TASK_PILL_ERROR_TTL_S
        elif raw_status == "succeeded" and (verified is True or (kind == "query" and ok is not False)):
            norm_state = "succeeded"
            norm_verified = True
            default_ok = "Consulta respondida" if kind == "query" else "Completado"
            final_label = raw_label or default_ok
            ttl = self.TASK_PILL_DONE_TTL_S
        else:
            norm_state = "unverified"
            norm_verified = False
            final_label = self._sanitize_non_success_label(raw_label, "Sin verificar")
            ttl = self.TASK_PILL_ERROR_TTL_S

        self._task_pill_state = norm_state
        self._task_pill_kind = kind
        self._task_pill_verified = norm_verified
        self._task_pill_task_id = task_id
        self._task_pill_text = final_label
        self._task_pill_expires_at = 0.0 if keep_persistent else (ts + ttl)
        self._task_pill_visible = True
        self._sync_task_pill_position()

    def _apply_task_updated_event(self, ev: dict[str, Any], *, ts: float) -> None:
        task_id = str(ev.get("task_id") or "").strip()
        if task_id and task_id in self._task_pill_owned_ids:
            return
        raw_status = str(ev.get("status") or "").strip().lower()
        if not raw_status:
            return
        goal = str(ev.get("label") or ev.get("title") or ev.get("goal") or "").strip()[:44]
        if raw_status in ("running", "in_progress", "executing", "planning"):
            self._apply_task_pill_event(
                {
                    "phase": "running",
                    "task_id": task_id,
                    "kind": str(ev.get("kind") or "task"),
                    "label": goal or "Ejecutando tarea...",
                    "status": "running",
                    "verified": None,
                },
                ts=ts,
                from_primary=False,
            )
            return
        if raw_status in (
            "succeeded",
            "failed",
            "blocked",
            "unverified",
            "verification_failed",
            "uncertain",
            "cancelled",
            "interrupted",
            "paused",
            "paused_human_takeover",
            "waiting_approval",
        ):
            self._apply_task_pill_event(
                {
                    "phase": "done",
                    "task_id": task_id,
                    "kind": str(ev.get("kind") or "task"),
                    "label": str(ev.get("label") or ""),
                    "status": raw_status,
                    "verified": ev.get("verified", None),
                    "ok": ev.get("ok", None),
                },
                ts=ts,
                from_primary=False,
            )

    def expire_task_pill_if_needed(self, *, now: float | None = None) -> bool:
        if not self._task_pill_visible or self._task_pill_expires_at <= 0.0:
            return False
        ts = time.monotonic() if now is None else float(now)
        if ts >= self._task_pill_expires_at:
            self.clear_task_pill()
            return True
        return False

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

    def expand_bar(self, *, now: float | None = None, user_initiated: bool = True) -> None:
        """Expands the minimal Skydive icon into the full capsule, preserving anchor."""
        if self._user_dismissed and not user_initiated:
            return
        if user_initiated:
            self._user_dismissed = False
            self._stopped_dismissed = False
        self._expanded = True
        self._hover_collapse_deadline = 0.0
        if not self._active:
            self._activate(status=self._status, now=now, user_initiated=user_initiated)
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
        if self._reply_card_open:
            self._dismiss_reply_card()
        if (
            self._minimal_dock
            and not self._hovering_widget
            and not (self._reply_card_open and bool(self._reply_text))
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
        self._user_dismissed = False
        self._stopped_dismissed = False
        self._expanded = True
        self._hover_collapse_deadline = 0.0
        if not self._active:
            self._activate(status="Escuchando", user_initiated=True)
        else:
            self._sync_geometry_and_visibility(should_show=True)
        if self.composer.isVisible():
            self.composer.hide()
            if (
                self._minimal_dock
                and not self._hovering_widget
                and not (self._reply_card_open and bool(self._reply_text))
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
        permissions = getattr(self.runtime, "persistent_permissions", None)
        if not nxt and permissions and not permissions.is_resource_enabled("microphone"):
            return True
        voice.set_muted(nxt)
        self._status = "Mic silenciado" if nxt else "Escuchando"
        self._sync_accessible_identity()
        self.update()
        return nxt

    def toggle_passive_listening(self, enabled: bool | None = None) -> bool:
        """Toggles Skydive passive listening ON/OFF cleanly via live_voice or voice fallback."""
        current = self._sync_passive_listening_from_voice()
        target = (not current) if enabled is None else bool(enabled)
        lv = getattr(self.runtime, "live_voice", None)
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        chosen = target
        if lv is not None and hasattr(lv, "set_passive_listening"):
            try:
                res = lv.set_passive_listening(target, source="skydive_bar")
            except TypeError:
                res = lv.set_passive_listening(target)
            if isinstance(res, dict):
                if "passive_listening" in res:
                    chosen = bool(res["passive_listening"])
                elif "enabled" in res:
                    chosen = bool(res["enabled"])
            elif isinstance(res, bool):
                chosen = res
        elif voice is not None and hasattr(voice, "set_passive_listening"):
            try:
                res = voice.set_passive_listening(target, event_bus=bus, source="skydive_bar")
            except TypeError:
                try:
                    res = voice.set_passive_listening(target, event_bus=bus)
                except TypeError:
                    res = voice.set_passive_listening(target)
            if isinstance(res, dict):
                if "passive_listening" in res:
                    chosen = bool(res["passive_listening"])
                elif "enabled" in res:
                    chosen = bool(res["enabled"])
            elif isinstance(res, bool):
                chosen = res
        else:
            if voice is not None:
                try:
                    voice.passive_listening = target
                except Exception:
                    pass
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.passive_listening", {"enabled": target, "source": "skydive_bar"})
        if voice is not None and hasattr(voice, "passive_listening"):
            self._voice_passive_snapshot = bool(getattr(voice, "passive_listening"))
        self._passive_listening = bool(chosen)
        if (
            self._active
            and not self._user_dismissed
            and self._state not in ("stopped", "paused")
            and self.isVisible()
        ):
            self.update()
        return self._passive_listening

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
        # Keep cancellation state in the private Qt queue, never in logs or IPC.
        safe_payload["_origin_turn"] = current_turn()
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
            h = self.MINIMAL_ICON_HEIGHT_WITH_MARKS if self.has_active_annotations else self.MINIMAL_ICON_HEIGHT
            return self.MINIMAL_ICON_WIDTH, h
        avail_w, _center_x, _top_y = self._screen_avail()
        max_allowed = max(240, min(self.MAX_WIDTH, avail_w - 48))
        base_compact_w = self.COMPACT_WIDTH_WITH_MARKS if self.has_active_annotations else self.COMPACT_WIDTH
        if self._composing:
            return min(max(392, base_compact_w), max_allowed), self.COMPACT_HEIGHT + 5 + self.controls.HEIGHT
        if not (self._reply_card_open and self._reply_text):
            return min(base_compact_w, max_allowed), self.COMPACT_HEIGHT

        body_font = QFont("Segoe UI", 10, QFont.Weight.Normal)
        fm = QFontMetricsF(body_font)
        show_eyebrow = bool(not self._live_stream_card and not self._streaming)
        display_txt = (
            f"{self._reply_text} {self.STREAMING_CURSOR_DOT}"
            if self._streaming
            else self._reply_text
        )
        single_w = fm.horizontalAdvance(display_txt) + (44.0 if show_eyebrow else 48.0)
        target_card_w = max(float(self.CARD_MIN_WIDTH), min(float(self.CARD_MAX_WIDTH), single_w))
        w = int(min(max_allowed, max(float(base_compact_w), round(target_card_w + 12.0))))
        inner_w = float(max(140, w - (44 if show_eyebrow else 52)))
        br = fm.boundingRect(
            QRectF(0.0, 0.0, inner_w, 320.0),
            int(Qt.TextFlag.TextWordWrap),
            display_txt,
        )
        card_top = float(self.CAPSULE_TOP + self.CAPSULE_HEIGHT + self.CARD_GAP)
        sources_extra = 28.0 if self._sources else 0.0
        if show_eyebrow:
            card_h = max(62.0, 11.0 + 19.0 + br.height() + 14.0 + sources_extra)
            min_h = self.MIN_EXPANDED_HEIGHT
        else:
            card_h = max(44.0, 12.0 + br.height() + 12.0 + sources_extra)
            min_h = self.MIN_LIVE_PILL_HEIGHT
        total_h = card_top + card_h + 6.0
        return w, int(max(min_h, min(self.MAX_EXPANDED_HEIGHT, round(total_h))))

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
            self._inline_input_rect = QRectF()
            self._clear_marks_btn_rect = QRectF()
            self._mode_btn_rect = QRectF()
            self._screen_ai_btn_rect = QRectF()
            self._pause_btn_rect = QRectF()
            self._type_btn_rect = QRectF()
            self._stop_btn_rect = QRectF()
            self._exit_btn_rect = QRectF()
            self._expand_panel_btn_rect = QRectF()
            self._collapse_cloud_btn_rect = QRectF()
            self._menu_btn_rect = QRectF()
            self._close_btn_rect = QRectF()
            self._div_x = 0.0
            self._sync_inline_input_geometry()
            return

        if self.is_collapsed:
            # Top/center red 7-lobed scalloped badge (~64x64 visual inside 68x68 box)
            base_h = min(view_h, float(self.MINIMAL_ICON_HEIGHT))
            badge_d = min(64.0, max(36.0, min(view_w - 16.0, base_h * 0.61)))
            badge_x = (view_w - badge_d) * 0.5
            badge_y = 1.0
            self._badge_rect = QRectF(badge_x, badge_y, badge_d, badge_d)

            # Frosted status + Stop pill directly below, tucked slightly under the bottom scallop
            pill_w = min(max(96.0, view_w - 8.0), 128.0)
            pill_h = min(42.0, max(30.0, base_h * 0.40))
            pill_x = (view_w - pill_w) * 0.5
            pill_y = min(base_h - pill_h - 5.0, badge_y + badge_d - 9.0)
            self._pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)

            stop_d = min(24.0, max(18.0, pill_h - 10.0))
            stop_x = self._pill_rect.right() - 5.0 - stop_d
            stop_y = self._pill_rect.center().y() - stop_d * 0.5
            self._stop_btn_rect = QRectF(stop_x, stop_y, stop_d, stop_d)

            if self.has_active_annotations:
                cm_w = min(98.0, max(72.0, view_w - 16.0))
                cm_h = 22.0
                cm_x = (view_w - cm_w) * 0.5
                cm_y = min(max(self._pill_rect.bottom() + 4.0, view_h - cm_h - 4.0), view_h - cm_h - 3.0)
                self._clear_marks_btn_rect = QRectF(cm_x, cm_y, cm_w, cm_h)
            else:
                self._clear_marks_btn_rect = QRectF()

            self._card_rect = QRectF()
            self._card_header_rect = QRectF()
            self._card_dismiss_rect = QRectF()
            self._source_rects = []
            self._wave_rect = QRectF()
            self._inline_input_rect = QRectF()
            self._mode_btn_rect = QRectF()
            self._screen_ai_btn_rect = QRectF()
            self._pause_btn_rect = QRectF()
            self._type_btn_rect = QRectF()
            self._exit_btn_rect = QRectF()
            self._expand_panel_btn_rect = QRectF()
            self._collapse_cloud_btn_rect = QRectF()
            self._menu_btn_rect = QRectF()
            self._close_btn_rect = QRectF()
            self._div_x = 0.0
            self._sync_inline_input_geometry()
            return

        self._badge_rect = QRectF()

        pill_h = min(float(self.CAPSULE_HEIGHT), max(28.0, view_h - 2.0))
        cap_w_limit = float(self.CAPSULE_WIDTH_WITH_MARKS if self.has_active_annotations else self.CAPSULE_WIDTH)
        pill_w = min(max(220.0, view_w - 4.0), cap_w_limit)
        pill_x = (view_w - pill_w) * 0.5
        pill_y = float(self.CAPSULE_TOP)
        pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)
        self._pill_rect = pill_rect
        cy = pill_rect.center().y()

        # Left: compact Voice / Pause control (46x26px) — clicking toggles Pause/Resume
        loz_w = 46.0
        loz_h = 26.0
        self._wave_rect = QRectF(pill_rect.left() + 8.0, cy - loz_h * 0.5, loz_w, loz_h)
        self._pause_btn_rect = QRectF(self._wave_rect)

        # Right: compact STOP (■), discreet Menu (⋯), and discreet Close (×) — ZERO extra button row!
        close_d = 18.0
        menu_d = 20.0
        stop_d = 22.0
        btn_gap = 4.0
        right_pad = 8.0
        close_x = pill_rect.right() - right_pad - close_d
        menu_x = close_x - btn_gap - menu_d
        stop_x = menu_x - btn_gap - stop_d

        self._stop_btn_rect = QRectF(stop_x, cy - stop_d * 0.5, stop_d, stop_d)
        self._menu_btn_rect = QRectF(menu_x, cy - menu_d * 0.5, menu_d, menu_d)
        self._close_btn_rect = QRectF(close_x, cy - close_d * 0.5, close_d, close_d)

        # Removed extra buttons & chips stay strictly empty on the visible bar surface
        self._screen_ai_btn_rect = QRectF()
        self._mode_btn_rect = QRectF()
        self._type_btn_rect = QRectF()
        self._exit_btn_rect = QRectF()
        self._expand_panel_btn_rect = QRectF()
        self._collapse_cloud_btn_rect = QRectF()
        self._div_x = 0.0

        # Unobtrusive 1-click clear-marks pill ("✕ Marcas") visible ONLY when whiteboard marks are active
        if self.has_active_annotations:
            cm_font = QFont("Segoe UI")
            cm_font.setPointSizeF(7.0)
            cm_font.setWeight(QFont.Weight.DemiBold)
            cm_w = max(56.0, QFontMetricsF(cm_font).horizontalAdvance("✕ Marcas") + 10.0)
            cm_h = 22.0
            self._clear_marks_btn_rect = QRectF(
                stop_x - 5.0 - cm_w,
                cy - cm_h * 0.5,
                cm_w,
                cm_h,
            )
        else:
            self._clear_marks_btn_rect = QRectF()

        # Center: clean inline input ("Talk or type") with generous left drag handle [pill_left+54 .. +72]
        in_left = pill_rect.left() + 72.0
        in_right = (
            self._clear_marks_btn_rect.left()
            if not self._clear_marks_btn_rect.isEmpty()
            else stop_x
        ) - 6.0
        in_w = in_right - in_left
        if in_w >= 48.0:
            in_h = 26.0
            self._inline_input_rect = QRectF(in_left, cy - in_h * 0.5, in_w, in_h)
        else:
            self._inline_input_rect = QRectF()
        self._sync_inline_input_geometry()

        # Detached white response card — ONLY shown on explicit on-demand request (or auto_show_reply_card=True)
        card_top = pill_rect.bottom() + float(self.CARD_GAP)
        if self._reply_card_open and self._reply_text and (view_h - card_top) >= 36.0:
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
        if should_show and (self._closed or self._user_dismissed):
            should_show = False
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
        self._sync_accessible_identity()
        if self._composing and not self.is_collapsed and should_show:
            self.controls.setGeometry(2, self.COMPACT_HEIGHT + 5, w - 4, self.controls.HEIGHT)
            self.controls.refresh()
            self.controls.show()
        else:
            self.controls.hide()
        if should_show and not self._closed and not self._user_dismissed:
            if not self.isVisible():
                self.show()
            self.raise_()
            if self.composer.isVisible():
                self.composer.reposition_below(x, y, w, h)
            self._sync_inline_input_geometry()
            self._sync_task_pill_position()
            if not self._timer.isActive():
                self._timer.start(self.TICK_MS)
            self.update()
        else:
            self._timer.stop()
            if self.inline_input.isVisible():
                self.inline_input.hide()
            if self.task_pill.isVisible():
                self.task_pill.hide()
            if self.composer.isVisible():
                self.composer.hide()
            if self.isVisible():
                self.hide()

    def _activate(
        self,
        *,
        status: str = "",
        text: str = "",
        now: float | None = None,
        user_initiated: bool = False,
        show_card: bool = False,
    ) -> None:
        ts = time.monotonic() if now is None else float(now)
        if text.strip():
            self._record_reply(text, streaming=False)
        if self._user_dismissed and not user_initiated:
            return
        if user_initiated:
            self._user_dismissed = False
            self._stopped_dismissed = False
        self._active = True
        lv = getattr(self.runtime, "live_voice", None)
        v_ctrl = str(getattr(lv, "voice_control_state", "") or "").strip().lower() if lv is not None else ""
        if v_ctrl == "stopped" or self._state == "stopped":
            self._state = "stopped"
            self._paused = False
            self._status = "Detenido"
        elif v_ctrl == "paused" or self._paused or self._state == "paused":
            self._state = "paused"
            self._paused = True
            self._status = "Pausado"
        else:
            self._state = "listening"
            self._status = status.strip()[:48] or "Escuchando"
        if text.strip() and (self.auto_show_reply_card or show_card):
            self._resolve_adaptive_card_theme(refresh=True)
            self._reply_text = text.strip()[:420]
            self._reply_card_open = True
            self._live_stream_card = False
            self._streaming = False
            self._reply_expires_at = ts + self.RESPONSE_TTL_S
            self._expanded = True
            self._hover_collapse_deadline = 0.0
        elif (
            self._minimal_dock
            and not self._pinned_open
            and not self._hovering_widget
            and not self.composer.isVisible()
            and not (self._reply_card_open and bool(self._reply_text))
        ):
            self._expanded = False
            self._hover_collapse_deadline = 0.0
        self._sync_geometry_and_visibility(should_show=True)

    def _should_stay_visible_in_voice_mode(self) -> bool:
        if self._closed or self._user_dismissed:
            return False
        cb = self._keep_visible_in_voice_mode
        if cb is None:
            return False
        try:
            return bool(cb())
        except Exception:
            return False

    def _deactivate(self, *, preserve_state: bool = False) -> None:
        self._active = False
        if not preserve_state:
            self._state = "listening"
            self._paused = False
            self._status = "Escuchando"
        self._user_text = ""
        self._thinking_since = 0.0
        self._hide_reply_bubble_state()
        self._hover_btn = None
        self._hovering_card = False
        self._hovering_widget = False
        self._dragging = False
        self._pressed_on_collapsed = False
        self._drag_moved = False
        self._pinned_open = False
        self._cloud_mode = False
        self._hover_collapse_deadline = 0.0
        self._expanded = not self._minimal_dock
        self.inline_input.clear()
        self.inline_input.hide()
        self.clear_task_pill()
        if self.composer.isVisible():
            self.composer.hide()
        self._sync_geometry_and_visibility(should_show=False)

    def process_pending_events(self, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        changed = False
        try:
            while True:
                topic, ev = self._q.get_nowait()
                origin = ev.pop("_origin_turn", None)
                if origin and origin.cancelled() and topic in (
                    "agent.guidance", "agent.task_pill", "agent.thinking", "agent.skydive_bar", "agent.acting"
                ):
                    is_clearing_or_terminal = (
                        ev.get("action") in ("clear", "hide", "stop", "delete", "remove")
                        or (topic == "agent.task_pill" and str(ev.get("phase") or "").strip().lower() in ("done", "clear"))
                    )
                    if not is_clearing_or_terminal:
                        continue
                changed = True
                explicit_summon = self._is_explicit_user_summon(ev)

                if topic == "agent.skydive_mode":
                    if bool(ev.get("enabled")):
                        if self._user_dismissed and not explicit_summon:
                            continue
                        self._activate(now=ts, user_initiated=explicit_summon)
                    else:
                        if self._should_stay_visible_in_voice_mode():
                            self._suppress_mode_hide_until = ts + 1.5
                            if self._active:
                                if self._state not in ("paused", "stopped"):
                                    self._status = "Escuchando"
                                self._sync_geometry_and_visibility(should_show=True)
                            else:
                                self._activate(status="Escuchando", now=ts, user_initiated=False)
                        else:
                            self._deactivate(preserve_state=True)
                    continue

                if topic == "agent.skydive_bar":
                    action = str(ev.get("action") or "show").strip().lower()
                    if action in ("text", "sources") and self._state in ("paused", "stopped") and not explicit_summon:
                        continue
                    if action == "hide":
                        reason = str(ev.get("reason") or "bus_hide").strip() or "bus_hide"
                        is_explicit_user_hide = bool(ev.get("user_initiated", False)) or reason in (
                            "user_close",
                            "bar_close_button",
                            "menu_hide",
                        )
                        if not is_explicit_user_hide and (
                            ts <= self._suppress_mode_hide_until or self._should_stay_visible_in_voice_mode()
                        ):
                            continue
                        if is_explicit_user_hide:
                            self.dismiss_bar(reason=reason)
                        else:
                            self._deactivate(preserve_state=True)
                    elif action == "show":
                        raw_txt = str(ev.get("text") or "")
                        if raw_txt.strip():
                            self._record_reply(raw_txt, streaming=False)
                        if self._user_dismissed and not explicit_summon:
                            continue
                        self._activate(
                            status=str(ev.get("status") or ""),
                            text=raw_txt,
                            now=ts,
                            user_initiated=explicit_summon,
                            show_card=bool(ev.get("show_card", False)),
                        )
                    elif action == "text":
                        txt = str(ev.get("text") or "").strip()[:420]
                        if txt:
                            src_list = self._normalize_sources(ev.get("sources")) if "sources" in ev else None
                            streaming = bool(ev.get("streaming", False))
                            live_stream = bool(ev.get("live_stream", False))
                            self._record_reply(txt, sources=src_list, streaming=streaming)
                            if self._user_dismissed and not explicit_summon:
                                continue
                            lv = getattr(self.runtime, "live_voice", None)
                            lv_state = (
                                str(getattr(lv, "voice_control_state", "") or "").strip().lower()
                                if lv is not None
                                else ""
                            )
                            lv_stopped = lv_state == "stopped"
                            lv_paused = lv_state == "paused"
                            if (not explicit_summon) and (
                                self._state in ("stopped", "paused") or lv_stopped or lv_paused
                            ):
                                continue
                            suppress_card = bool(
                                ev.get("suppress_card", False)
                                or ev.get("mirrored_to_overlay", False)
                                or (live_stream and self.suppress_live_stream_card)
                            )
                            show_card = bool(
                                not suppress_card
                                and (self.auto_show_reply_card or ev.get("show_card", False) or live_stream)
                                and not self._composing
                            )
                            if show_card:
                                was_open = self._reply_card_open
                                if not was_open:
                                    self._resolve_adaptive_card_theme(refresh=True)
                                self._active = True
                                self._expanded = True
                                self._hover_collapse_deadline = 0.0
                                self._thinking_since = 0.0
                                self._reply_text = txt
                                self._reply_card_open = True
                                self._live_stream_card = live_stream
                                if src_list is not None:
                                    self._sources = src_list
                                elif not (live_stream and was_open):
                                    self._sources = []
                                self._streaming = streaming
                                self._streaming_last_chunk_ts = ts if streaming else 0.0
                                self._state = "writing" if streaming else "reply"
                                self._status = "Escribiendo" if streaming else "Listo"
                                ttl_s = self.STREAMING_RESPONSE_TTL_S if live_stream else self.RESPONSE_TTL_S
                                self._reply_expires_at = 0.0 if streaming else (ts + ttl_s)
                                self._sync_geometry_and_visibility(should_show=True)
                            elif self._active or suppress_card:
                                was_card_open = self._reply_card_open or self._live_stream_card
                                if suppress_card and was_card_open:
                                    self._reply_card_open = False
                                    self._live_stream_card = False
                                    self._reply_expires_at = 0.0
                                self._thinking_since = 0.0
                                self._streaming = streaming
                                self._streaming_last_chunk_ts = ts if streaming else 0.0
                                if self._state not in ("stopped", "paused"):
                                    self._state = "writing" if streaming else "listening"
                                    self._status = "Escribiendo" if streaming else "Escuchando"
                                if suppress_card and was_card_open:
                                    self._sync_geometry_and_visibility(should_show=self._active)
                                else:
                                    self.update()
                    elif action == "sources":
                        clean_sources = self._normalize_sources(ev.get("sources"))
                        summary = str(ev.get("summary") or ev.get("text") or "").strip()[:420]
                        if clean_sources or summary:
                            self._record_reply(
                                summary or "Fuentes consultadas:",
                                sources=clean_sources,
                                streaming=False,
                            )
                            if self._user_dismissed and not explicit_summon:
                                continue
                            lv = getattr(self.runtime, "live_voice", None)
                            lv_stopped = (
                                str(getattr(lv, "voice_control_state", "") or "").strip().lower() == "stopped"
                                if lv is not None
                                else False
                            )
                            if (not self._active) and (not explicit_summon) and (self._state == "stopped" or lv_stopped):
                                continue
                            if not self._reply_card_open:
                                self._resolve_adaptive_card_theme(refresh=True)
                            self._active = True
                            self._expanded = True
                            self._hover_collapse_deadline = 0.0
                            self._thinking_since = 0.0
                            self._sources = clean_sources
                            self._reply_text = summary or self._reply_text or "Fuentes consultadas:"
                            self._reply_card_open = True
                            self._live_stream_card = False
                            self._streaming = False
                            self._streaming_last_chunk_ts = 0.0
                            self._state = "reply"
                            self._status = "Listo" if summary else "Fuentes"
                            self._reply_expires_at = ts + self.RESPONSE_TTL_S
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "user":
                        if self._active and not self._user_dismissed:
                            u_txt = str(ev.get("text") or "").strip()[-90:]
                            if u_txt:
                                self._user_text = u_txt
                                self._thinking_since = 0.0
                                if self._reply_card_open or self._streaming:
                                    self._hide_reply_bubble_state()
                                if self._state not in ("stopped", "paused"):
                                    self._state = "listening"
                                    self._status = "Escuchando"
                                # Keep compact pill — no user echo card
                                self._sync_geometry_and_visibility(should_show=True)
                    elif action == "status":
                        if self._active and not self._user_dismissed:
                            st_lbl = str(ev.get("status") or "").strip()[:48]
                            if st_lbl:
                                self._status = st_lbl
                                if (
                                    self._task_pill_visible
                                    and self._task_pill_state == "running"
                                    and st_lbl.lower() not in ("escuchando", "listo", "silenciado")
                                ):
                                    self._task_pill_text = st_lbl[:44]
                                    if self._task_pill_task_id in self._active_task_pills:
                                        self._active_task_pills[self._task_pill_task_id]["label"] = st_lbl[:44]
                                    self._sync_task_pill_position()
                            self._sync_geometry_and_visibility(should_show=True)
                    elif action == "mode":
                        if self._active and not self._user_dismissed:
                            st_lbl = str(ev.get("status") or "").strip()[:48]
                            if st_lbl:
                                self._status = st_lbl
                            self.update()
                    elif action == "speed":
                        if self._active and not self._user_dismissed:
                            self.update()
                    elif action == "dock_mode":
                        self._cloud_mode = False
                        self.set_minimal_dock(bool(ev.get("minimal", True)))
                    elif action == "theme":
                        self._sync_inline_input_style()
                        self.task_pill.set_theme(self._bar_theme())
                        self.update()
                    elif action == "guide_color":
                        self.update()
                    elif action == "hotkey":
                        hk = str(ev.get("hotkey") or "").strip()
                        if hk and self._on_hotkey_changed is not None:
                            self._on_hotkey_changed(hk)
                        self.update()
                    elif action == "clear":
                        self._thinking_since = 0.0
                        self._hide_reply_bubble_state()
                        self._user_text = ""
                        if (
                            self._minimal_dock
                            and not self._hovering_widget
                            and not self._pinned_open
                            and not self.composer.isVisible()
                        ):
                            self._expanded = False
                            self._hover_collapse_deadline = 0.0
                        if self._active and not self._user_dismissed:
                            if self._state not in ("stopped", "paused"):
                                self._state = "listening"
                                self._status = "Escuchando"
                            self._sync_geometry_and_visibility(should_show=True)
                    continue

                if topic == "agent.task_pill":
                    self._apply_task_pill_event(ev, ts=ts, from_primary=True)
                    continue

                if topic == "task.updated":
                    self._apply_task_updated_event(ev, ts=ts)
                    continue

                if topic == "agent.guidance":
                    g_act = str(ev.get("action") or "show").strip().lower()
                    prev_count = self._active_annotations_count
                    if g_act == "show":
                        raw_anns = ev.get("annotations")
                        self._active_annotations_count = len(raw_anns) if isinstance(raw_anns, list) else 0
                    elif g_act in ("clear", "hide", "stop"):
                        self._active_annotations_count = 0
                    elif g_act in ("delete", "remove"):
                        self._active_annotations_count = max(0, self._active_annotations_count - 1)
                    if self._active_annotations_count != prev_count:
                        if self._active and not self._user_dismissed:
                            self._sync_geometry_and_visibility(should_show=True)
                        else:
                            self._layout_rects(float(self.width()), float(self.height()))
                    continue

                if topic == "agent.safety_stop":
                    self._state = "stopped"
                    self._paused = False
                    self._thinking_since = 0.0
                    self.skydive_session_state.apply_bar_state(
                        "stopped",
                        reason=str(ev.get("source") or "safety_stop"),
                    )
                    had_card = self._hide_reply_bubble_state()
                    self._status = "Detenido"
                    had_marks = self._active_annotations_count > 0
                    self._active_annotations_count = 0
                    if self._user_dismissed:
                        self._stopped_dismissed = True
                        self.clear_task_pill()
                        if self._on_cloud_screen_changed is not None:
                            self._on_cloud_screen_changed()
                        continue
                    if not self._active:
                        continue
                    if self._task_pill_visible:
                        self._apply_task_pill_event(
                            {
                                "phase": "done",
                                "status": "cancelled",
                                "verified": False,
                                "ok": False,
                                "label": "Detenido",
                            },
                            ts=ts,
                            from_primary=True,
                        )
                    if self._on_cloud_screen_changed is not None:
                        self._on_cloud_screen_changed()
                    if had_marks or had_card:
                        self._sync_geometry_and_visibility(should_show=True)
                    else:
                        self.update()
                    continue

                if topic == "agent.passive_listening":
                    if "enabled" in ev:
                        self._passive_listening = bool(ev.get("enabled"))
                    elif "passive_listening" in ev:
                        self._passive_listening = bool(ev.get("passive_listening"))
                    _v_now = getattr(self.runtime, "voice", None)
                    if _v_now is not None and hasattr(_v_now, "passive_listening"):
                        self._voice_passive_snapshot = bool(getattr(_v_now, "passive_listening"))
                    if (
                        self._active
                        and not self._user_dismissed
                        and self._state not in ("stopped", "paused")
                        and self.isVisible()
                    ):
                        self.update()
                    continue

                if not self._active or self._user_dismissed:
                    continue

                if topic == "agent.thinking":
                    if self._state in ("stopped", "paused"):
                        continue
                    if bool(ev.get("active")):
                        self._state = "thinking"
                        self._status = "Pensando"
                        self._thinking_since = ts
                        self.update()
                    else:
                        self._thinking_since = 0.0
                        cleared_orphan_stream = False
                        if self._streaming and not self._reply_card_open:
                            self._streaming = False
                            self._streaming_last_chunk_ts = 0.0
                            cleared_orphan_stream = True
                        if self._state == "thinking":
                            self._state = "listening"
                            self._status = "Escuchando"
                            self.update()
                        elif cleared_orphan_stream:
                            self.update()
                elif topic == "agent.cursor":
                    if self._state in ("stopped", "paused"):
                        continue
                    st_name = str(ev.get("state") or "idle").strip().lower()
                    if st_name not in ("idle", "hide"):
                        self._state = "acting"
                        c_lbl = str(ev.get("label") or "").strip()[:48]
                        if c_lbl and c_lbl.lower() not in ("move", "click", "idle"):
                            self._status = c_lbl
                        elif not str(self._status or "").strip() or str(self._status or "").strip().lower() in ("escuchando", "listo", "pensando"):
                            self._status = "Actuando"
                        self.skydive_session_state.apply_bar_state(
                            "acting",
                            reason=c_lbl or st_name,
                        )
                        self.update()
                    elif self._state == "acting":
                        self._state = "listening"
                        self._status = "Escuchando"
                        self.skydive_session_state.apply_bar_state("listening")
                        self.update()
                elif topic == "agent.redirecting":
                    if self._state == "stopped":
                        continue
                    self._state = "acting"
                    self._paused = False
                    st_redir = str(ev.get("status") or "Redirigiendo…").strip()[:48]
                    self._status = st_redir or "Redirigiendo…"
                    self.skydive_session_state.apply_bar_state("acting", reason=self._status)
                    self.update()
                elif topic == "agent.paused":
                    paused = bool(ev.get("paused", True))
                    self._paused = paused
                    had_marks = False
                    had_card = False
                    if paused:
                        self._state = "paused"
                        self._thinking_since = 0.0
                        had_card = self._hide_reply_bubble_state()
                        st_p = str(ev.get("status") or "Pausado").strip()[:48]
                        self._status = st_p or "Pausado"
                        self.skydive_session_state.apply_bar_state(
                            "paused",
                            reason=str(ev.get("source") or self._status),
                        )
                        had_marks = self._active_annotations_count > 0
                        self._active_annotations_count = 0
                        if self._task_pill_visible and self._task_pill_state == "running":
                            self._apply_task_pill_event(
                                {
                                    "phase": "done",
                                    "status": "paused",
                                    "verified": False,
                                    "ok": False,
                                    "label": "Pausado",
                                },
                                ts=ts,
                                from_primary=True,
                            )
                    else:
                        self._state = "listening"
                        st_r = str(ev.get("status") or "Escuchando").strip()[:48]
                        self._status = st_r or "Escuchando"
                        self.skydive_session_state.apply_bar_state(
                            "listening",
                            reason=str(ev.get("source") or ""),
                        )
                        if self._task_pill_visible and self._task_pill_state == "paused":
                            self.clear_task_pill()
                    if had_marks or had_card:
                        self._sync_geometry_and_visibility(should_show=True)
                    else:
                        self.update()
                elif topic == "agent.voice_state":
                    v_state = str(ev.get("state") or "").strip().lower()
                    had_marks = False
                    had_card = False
                    if v_state == "stopped":
                        self._state = "stopped"
                        self._paused = False
                        self._thinking_since = 0.0
                        had_card = self._hide_reply_bubble_state()
                        self._status = "Detenido"
                        self.skydive_session_state.apply_bar_state(
                            "stopped",
                            reason=str(ev.get("source") or "voice_state"),
                        )
                        had_marks = self._active_annotations_count > 0
                        self._active_annotations_count = 0
                        if self._task_pill_visible and self._task_pill_state == "running":
                            self._apply_task_pill_event(
                                {
                                    "phase": "done",
                                    "task_id": self._task_pill_task_id,
                                    "status": "cancelled",
                                    "verified": False,
                                    "ok": False,
                                    "label": "Detenido",
                                },
                                ts=ts,
                                from_primary=True,
                            )
                        if self._on_cloud_screen_changed is not None:
                            self._on_cloud_screen_changed()
                    elif v_state == "paused":
                        self._state = "paused"
                        self._paused = True
                        self._thinking_since = 0.0
                        had_card = self._hide_reply_bubble_state()
                        st_vs = str(ev.get("status") or "Pausado").strip()[:48]
                        self._status = st_vs or "Pausado"
                        self.skydive_session_state.apply_bar_state(
                            "paused",
                            reason=str(ev.get("source") or self._status),
                        )
                        had_marks = self._active_annotations_count > 0
                        self._active_annotations_count = 0
                        if self._task_pill_visible and self._task_pill_state == "running":
                            self._apply_task_pill_event(
                                {
                                    "phase": "done",
                                    "task_id": self._task_pill_task_id,
                                    "status": "paused",
                                    "verified": False,
                                    "ok": False,
                                    "label": "Pausado",
                                },
                                ts=ts,
                                from_primary=True,
                            )
                    elif v_state in ("listening", "resumed"):
                        self._state = "listening"
                        self._paused = False
                        self._thinking_since = 0.0
                        st_vs = str(ev.get("status") or "Escuchando").strip()[:48]
                        self._status = st_vs or "Escuchando"
                        self.skydive_session_state.apply_bar_state("listening")
                    elif v_state in ("thinking", "acting"):
                        self._state = v_state
                        self._thinking_since = ts if v_state == "thinking" else 0.0
                        st_vs = str(ev.get("status") or ("Pensando" if v_state == "thinking" else "Actuando")).strip()[:48]
                        self._status = st_vs
                        self.skydive_session_state.apply_bar_state(v_state, reason=self._status)
                    if had_marks or had_card:
                        self._sync_geometry_and_visibility(should_show=True)
                    else:
                        self.update()
                elif topic == "agent.guidance_interaction":
                    act_i = str(ev.get("action") or "").strip().lower()
                    if act_i == "completed":
                        self._state = "reply"
                        self._status = "Paso completado ✓"
                        self.skydive_session_state.evaluate_tutorial_pause(
                            user_busy_seconds=0.0,
                            step_completed=True,
                            now=ts,
                        )
                        self.update()
        except queue.Empty:
            pass
        return changed

    def expire_reply_if_needed(self, *, now: float | None = None) -> bool:
        if not self._active:
            return False
        ts = time.monotonic() if now is None else float(now)
        if (
            self._state == "thinking"
            and self._thinking_since > 0.0
            and self._task_pill_state != "running"
            and (ts - self._thinking_since) >= self.THINKING_WATCHDOG_S
        ):
            self._thinking_since = 0.0
            if self._streaming and not self._reply_card_open:
                self._streaming = False
                self._streaming_last_chunk_ts = 0.0
            self._state = "listening"
            self._status = "Escuchando"
            self.update()
            return True
        if self._streaming:
            if (
                not self._reply_card_open
                and self._streaming_last_chunk_ts > 0.0
                and self._task_pill_state != "running"
                and (ts - self._streaming_last_chunk_ts) >= self.ORPHAN_STREAM_WATCHDOG_S
            ):
                self._streaming = False
                self._streaming_last_chunk_ts = 0.0
                if self._state not in ("stopped", "paused"):
                    self._state = "listening"
                    self._status = "Escuchando"
                self.update()
                return True
            if (
                self._reply_card_open
                and self._streaming_last_chunk_ts > 0.0
                and self._task_pill_state != "running"
                and (ts - self._streaming_last_chunk_ts) >= self.STALE_STREAM_WATCHDOG_S
            ):
                self._streaming = False
                self._streaming_last_chunk_ts = 0.0
                if self._state not in ("stopped", "paused"):
                    self._state = "reply"
                    self._status = "Listo"
                ttl_s = self.STREAMING_RESPONSE_TTL_S if self._live_stream_card else self.RESPONSE_TTL_S
                self._reply_expires_at = ts + ttl_s
                self.update()
                return True
            return False
        if not self._reply_card_open or not self._reply_text or self._hovering_card:
            return False
        if self._reply_expires_at > 0.0 and ts >= self._reply_expires_at:
            self._hide_reply_bubble_state()
            self._user_text = ""
            if self._state not in ("stopped", "paused"):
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
            or (self._reply_card_open and bool(self._reply_text))
            or self.composer.isVisible()
            or self.inline_input.hasFocus()
            or bool(self.inline_input.text().strip())
            or self._pinned_open
            or self._task_pill_state == "running"
            or self._state in ("thinking", "acting", "writing")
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
    def _trigger_stop(self) -> None:
        self._trigger_stop_action()

    def _trigger_stop_action(self) -> None:
        consent = getattr(self.runtime, "screen_consent", None)
        if consent is not None:
            consent.revoke()
        cap = getattr(self.runtime, "capture", None)
        if cap is not None:
            if hasattr(cap, "set_screen_enabled"):
                try:
                    cap.set_screen_enabled(False)
                except Exception:
                    cap.screen_enabled = False
            elif hasattr(cap, "screen_enabled"):
                cap.screen_enabled = False
        perc = getattr(self.runtime, "perception", None)
        if perc is not None:
            if hasattr(perc, "emergency_stop"):
                try:
                    perc.emergency_stop()
                except Exception:
                    pass
            elif hasattr(perc, "pause"):
                try:
                    perc.pause()
                except Exception:
                    pass
        self._state = "stopped"
        self._paused = False
        self._thinking_since = 0.0
        self._hide_reply_bubble_state()
        self._status = "Detenido"
        voice = getattr(self.runtime, "voice", None)
        if getattr(self.runtime, "live_voice", None) is None and hasattr(voice, "set_voice_control_state"):
            voice.set_voice_control_state("stopped")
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
        if lv is not None:
            if hasattr(lv, "stop_session"):
                try:
                    lv.stop_session(reason="Botón STOP de Nova Agent", source="skydive_bar")
                except Exception:
                    pass
            elif hasattr(lv, "interrupt_audio"):
                try:
                    lv.interrupt_audio()
                except Exception:
                    pass
        orch = getattr(self.runtime, "orchestrator", None)
        if orch is not None and hasattr(orch, "stop_all"):
            try:
                orch.stop_all("Botón STOP de Nova Agent")
            except Exception:
                pass
        self._active_annotations_count = 0
        if self._task_pill_visible:
            self._apply_task_pill_event(
                {
                    "phase": "done",
                    "status": "cancelled",
                    "verified": False,
                    "ok": False,
                    "label": "Detenido",
                },
                ts=time.monotonic(),
                from_primary=True,
            )
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.safety_stop", {"source": "skydive_bar", "state": "stopped", "screen_revoked": True})
            bus.publish("agent.guidance", {"action": "clear", "reason": "safety_stop"})
        if self._active:
            self._sync_geometry_and_visibility(should_show=True)
        if self._on_cloud_screen_changed is not None:
            self._on_cloud_screen_changed()
        self.refresh_screen_ai_indicator()

    def _toggle_pause_task_action(self) -> bool:
        lv = getattr(self.runtime, "live_voice", None)
        lv_state = str(getattr(lv, "voice_control_state", "") or "").strip().lower() if lv is not None else ""
        target_paused = not (self._paused or self._state == "stopped" or lv_state == "stopped")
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
            turns = getattr(self.runtime, "desktop_turns", None)
            if turns:
                turns.invalidate()
            if lv is None and hasattr(voice, "set_voice_control_state"):
                voice.set_voice_control_state("paused")
            self._state = "paused"
            self._hide_reply_bubble_state()
            self._status = "Pausado"
            if lv is not None:
                if hasattr(lv, "pause_session"):
                    try:
                        lv.pause_session(source="skydive_bar")
                    except Exception:
                        pass
                if hasattr(lv, "_visual_paused"):
                    try:
                        lv._visual_paused = True
                    except Exception:
                        pass
            try:
                from jarvis.tools.visual_agent import trigger_visual_pause

                trigger_visual_pause(event_bus=None)
            except Exception:
                pass
            try:
                from jarvis.tools.windows_control import release_all_held_inputs

                release_all_held_inputs()
            except Exception:
                pass
            self._active_annotations_count = 0
            if self._task_pill_visible and self._task_pill_state == "running":
                self._apply_task_pill_event(
                    {
                        "phase": "done",
                        "status": "paused",
                        "verified": False,
                        "ok": False,
                        "label": "Pausado",
                    },
                    ts=time.monotonic(),
                    from_primary=True,
                )
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.paused", {"paused": True, "state": "paused", "status": "Pausado", "source": "skydive_bar"})
                bus.publish("agent.guidance", {"action": "clear", "reason": "paused"})
            if self._active:
                self._sync_geometry_and_visibility(should_show=True)
        else:
            # Explicit UI resume lifts pause/stop for voice, NEVER reactivating revoked Screen AI!
            self._state = "listening"
            self._status = "Escuchando"
            if lv is None and hasattr(voice, "set_voice_control_state"):
                voice.set_voice_control_state("listening")
            if lv is not None:
                if hasattr(lv, "resume_session"):
                    try:
                        lv.resume_session(reactivate_screen=False, source="skydive_bar")
                    except Exception:
                        pass
                if hasattr(lv, "_visual_paused"):
                    try:
                        lv._visual_paused = False
                    except Exception:
                        pass
            try:
                from jarvis.tools.visual_agent import clear_visual_pause

                clear_visual_pause()
            except Exception:
                pass
            if bus is not None and hasattr(bus, "publish"):
                bus.publish("agent.paused", {"paused": False, "state": "listening", "status": "Escuchando", "source": "skydive_bar"})
            if self._task_pill_visible and self._task_pill_state == "paused":
                self.clear_task_pill()
        self.refresh_screen_ai_indicator()
        return target_paused

    def _reactivate_all_after_stop(self) -> dict[str, Any]:
        """Explicit 1-click user recovery after STOP: resumes voice, perception, and
        already-authorized startup Screen AI (respecting offline/permission/policy guards)."""
        self._paused = False
        self._state = "listening"
        self._status = "Escuchando"

        voice = getattr(self.runtime, "voice", None)
        cog = getattr(voice, "cognitive_state", None) if voice is not None else None
        if cog is not None and hasattr(cog, "update"):
            try:
                cog.update(paused=False)
            except Exception:
                pass

        perms = getattr(self.runtime, "persistent_permissions", None)
        if voice is not None and hasattr(voice, "set_muted") and self._is_mic_muted():
            mic_ok = (
                bool(perms.is_resource_enabled("microphone"))
                if (perms is not None and hasattr(perms, "is_resource_enabled"))
                else True
            )
            if mic_ok:
                try:
                    voice.set_muted(False)
                except Exception:
                    pass

        # 1) Resume perception cleanly if paused by STOP
        perception_resumed = False
        perc = getattr(self.runtime, "perception", None)
        if perc is not None and hasattr(perc, "resume"):
            try:
                perc.resume()
                perception_resumed = not bool(getattr(getattr(perc, "context_store", None), "paused", False))
            except Exception:
                pass

        # 2) Clear visual safety stop & pause flags
        try:
            from jarvis.tools.visual_agent import clear_visual_pause, clear_visual_safety_stop

            clear_visual_safety_stop()
            clear_visual_pause()
        except Exception:
            pass

        # 3) Check whether startup Screen AI is already authorized & policy-allowed
        cfg = getattr(self.runtime, "config", None)
        router = getattr(self.runtime, "router", None)
        gov = getattr(self.runtime, "governor", None)
        cap = getattr(self.runtime, "capture", None)
        consent = getattr(self.runtime, "screen_consent", None)

        screen_share_pref = bool(getattr(cfg, "screen_share_on_startup", False))
        offline = (
            bool(getattr(router, "offline_only", False))
            if router is not None
            else bool(getattr(cfg, "offline_only", False))
        )
        screen_perm_ok = (
            bool(perms.is_resource_enabled("screen"))
            if (perms is not None and hasattr(perms, "is_resource_enabled"))
            else True
        )
        budget_ok = (
            not bool(gov.is_budget_exceeded())
            if (gov is not None and hasattr(gov, "is_budget_exceeded"))
            else True
        )
        want_screen = bool(screen_share_pref and not offline and screen_perm_ok and budget_ok)

        # 4) Explicitly resume LiveVoiceBridge from UI source
        lv = getattr(self.runtime, "live_voice", None)
        if lv is None and hasattr(voice, "set_voice_control_state"):
            voice.set_voice_control_state("listening")
        if lv is not None:
            if hasattr(lv, "resume_session"):
                try:
                    lv.resume_session(reactivate_screen=want_screen, source="skydive_bar")
                except Exception:
                    pass
            if hasattr(lv, "_visual_paused"):
                try:
                    lv._visual_paused = False
                except Exception:
                    pass

        # 5) Enforce Screen AI grant/policy check (works identically with real/fake/None live_voice)
        screen_reactivated = False
        if want_screen:
            prev_cap = bool(getattr(cap, "screen_enabled", False)) if cap is not None else False
            if cap is not None and hasattr(cap, "screen_enabled"):
                cap.screen_enabled = True
            if consent is not None and hasattr(consent, "grant"):
                consent.grant()
            allowed = (
                bool(router.screen_cloud_allowed())
                if (router is not None and hasattr(router, "screen_cloud_allowed"))
                else True
            )
            if allowed:
                screen_reactivated = bool(consent.is_active()) if consent is not None else True
            else:
                if consent is not None and hasattr(consent, "revoke"):
                    consent.revoke()
                if cap is not None and hasattr(cap, "screen_enabled"):
                    cap.screen_enabled = prev_cap
                screen_reactivated = False

        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish(
                "agent.paused",
                {
                    "paused": False,
                    "state": "listening",
                    "status": "Escuchando",
                    "source": "skydive_bar_reactivate_all",
                    "screen_reactivated": screen_reactivated,
                },
            )
        if self._task_pill_visible and self._task_pill_state in ("paused", "cancelled"):
            self.clear_task_pill()
        if self._on_cloud_screen_changed is not None:
            self._on_cloud_screen_changed()
        if self._active:
            self._sync_geometry_and_visibility(should_show=True)
        self.refresh_screen_ai_indicator()
        return {
            "ok": True,
            "state": self._state,
            "perception_resumed": perception_resumed,
            "screen_reactivated": screen_reactivated,
        }

    def _toggle_screen_ai_quick(self) -> bool:
        """Accessible 1-click Screen-AI disable / explicit re-enable right on the floating cloud."""
        if self._on_quick_toggle_screen_ai is not None:
            res = bool(self._on_quick_toggle_screen_ai())
            self.refresh_screen_ai_indicator()
            return res
        consent = getattr(self.runtime, "screen_consent", None)
        cap = getattr(self.runtime, "capture", None)
        router = getattr(self.runtime, "router", None)
        perms = getattr(self.runtime, "persistent_permissions", None)
        perc = getattr(self.runtime, "perception", None)
        if consent is not None and consent.is_active():
            consent.revoke()
            if cap is not None and hasattr(cap, "screen_enabled"):
                cap.screen_enabled = False
            if self._on_cloud_screen_changed is not None:
                self._on_cloud_screen_changed()
            self.refresh_screen_ai_indicator()
            return False
        if router is not None and bool(getattr(router, "offline_only", False)):
            self.refresh_screen_ai_indicator()
            return False
        if perms is not None and hasattr(perms, "is_resource_enabled") and not perms.is_resource_enabled("screen"):
            self.refresh_screen_ai_indicator()
            return False
        prev_cap = bool(getattr(cap, "screen_enabled", False)) if cap is not None else False
        if cap is not None and hasattr(cap, "screen_enabled"):
            cap.screen_enabled = True
        if perc is not None and getattr(getattr(perc, "context_store", None), "paused", False) and hasattr(perc, "resume"):
            try:
                perc.resume()
            except Exception:
                pass
        if consent is not None:
            consent.grant()
        allowed = bool(router.screen_cloud_allowed()) if (router is not None and hasattr(router, "screen_cloud_allowed")) else True
        if not allowed:
            if consent is not None:
                consent.revoke()
            if cap is not None and hasattr(cap, "screen_enabled"):
                cap.screen_enabled = prev_cap
        if self._on_cloud_screen_changed is not None:
            self._on_cloud_screen_changed()
        self.refresh_screen_ai_indicator()
        return self.screen_ai_active

    def _quick_toggle_screen_ai(self) -> bool:
        """Programmatic alias for `_toggle_screen_ai_quick()`."""
        return self._toggle_screen_ai_quick()

    def _open_mission_center_action(self) -> bool:
        if self._on_open_panel is not None:
            self._on_open_panel()
            return True
        return False

    def open_mission_center(self) -> bool:
        """Programmatic alias for opening the full Mission Center."""
        return self._open_mission_center_action()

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
            "Instrucciones de Nova Agent",
            "Indicaciones permanentes para Nova Agent (máx. 600 caracteres):",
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
        """Builds the ultra-clean Skydive menu (`⋯`) with live status and essential 1-click actions only (zero settings wall)."""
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
            "QMenu::item:disabled {"
            " color: #475569;"
            " font-weight: 600;"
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

        # Single concise read-only live status line at the top
        act_status = menu.addAction(f"Voz: {self.live_state_label} · Pantalla IA: {self.screen_ai_menu_status}")
        act_status.setEnabled(False)
        zero_ret_text = format_zero_retention_badge(
            ZeroRetentionStatus(
                screen_active=bool(self.screen_ai_active),
                mic_active=not self._is_mic_muted(),
                retained_on_disk=False,
                used_for_training=False,
                language="es",
            )
        )
        act_privacy = menu.addAction(zero_ret_text)
        act_privacy.setEnabled(False)
        act_privacy.setToolTip(zero_ret_text)

        menu.addSeparator()

        lv = getattr(self.runtime, "live_voice", None)
        lv_state = str(getattr(lv, "voice_control_state", "") or "").strip().lower() if lv is not None else ""
        is_stopped = self._state == "stopped" or lv_state == "stopped"

        # 1. Core voice / recovery controls
        if is_stopped:
            act_reactivate = menu.addAction("Reactivar todo")
            act_reactivate.setToolTip("Reactiva el micrófono y la pantalla si estaban autorizados para el inicio.")
            act_reactivate.triggered.connect(lambda _checked=False: self._reactivate_all_after_stop())

        pause_lbl = "Reanudar voz" if (self._paused or is_stopped) else "Pausar voz"
        act_pause = menu.addAction(pause_lbl)
        act_pause.triggered.connect(lambda _checked=False: self._toggle_pause_task_action())

        # 2. Crisp mic toggle
        mic_label = "Activar micrófono" if self._is_mic_muted() else "Silenciar micrófono"
        act_mic = menu.addAction(mic_label)
        act_mic.triggered.connect(lambda _checked=False: self._toggle_mic_mute())

        # 3. Skydive passive listening toggle (1-click, 0 submenus)
        passive_lbl = "Desactivar escucha pasiva" if self.passive_listening_enabled else "Activar escucha pasiva"
        act_passive = menu.addAction(passive_lbl)
        act_passive.setToolTip(
            "Escucha pasiva activa: responde solo a preguntas u órdenes."
            if self.passive_listening_enabled
            else "Activa escucha pasiva para escuchar en silencio sin responder a comentarios casuales."
        )
        act_passive.triggered.connect(lambda _checked=False: self.toggle_passive_listening())

        # 4. Privacy 1-click Screen AI toggle
        sai_menu_lbl = "Desactivar Pantalla IA" if self.screen_ai_active else "Activar Pantalla IA"
        act_sai_quick = menu.addAction(sai_menu_lbl)
        act_sai_quick.triggered.connect(lambda _checked=False: self._toggle_screen_ai_quick())

        # 4. Emergency STOP
        act_stop = menu.addAction("Detener todo (STOP)")
        act_stop.triggered.connect(lambda _checked=False: self._trigger_stop_action())

        menu.addSeparator()

        # 5. Layout, dynamic context actions, Mission Center, and hide
        if self.is_collapsed:
            act_cloud_toggle = menu.addAction("Expandir a barra")
            act_cloud_toggle.triggered.connect(lambda _checked=False: self.expand_to_bar())
        else:
            act_cloud_toggle = menu.addAction("Contraer a nubecita")
            act_cloud_toggle.triggered.connect(lambda _checked=False: self.collapse_to_cloud())

        if str(self._last_reply_text or "").strip():
            act_last_reply = menu.addAction("Ver última respuesta")
            act_last_reply.triggered.connect(lambda _checked=False: self.show_reply_card_now())

        if self._on_new_note is not None:
            new_note = menu.addAction("Nueva anotación…")
            new_note.setEnabled(not is_stopped and not self._paused)
            new_note.triggered.connect(self._on_new_note)
        if self._active_annotations_count > 0:
            act_clear_marks = menu.addAction("Quitar marcas")
            act_clear_marks.triggered.connect(lambda _checked=False: self._clear_guidance_action())

        act_mission = menu.addAction("Abrir Centro de Misión")
        if self._on_open_panel is not None:
            act_mission.triggered.connect(lambda _checked=False: self._open_mission_center_action())
        else:
            act_mission.setEnabled(False)

        act_hide = menu.addAction("Ocultar barra")
        act_hide.triggered.connect(lambda _checked=False: self.dismiss_bar(reason="menu_hide"))

        return menu

    def _clear_guidance_action(self) -> None:
        turns = getattr(self.runtime, "desktop_turns", None)
        if turns:
            turns.cancel_guide()
        self._active_annotations_count = 0
        if self._hover_btn == "clear_marks":
            self._hover_btn = None
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.guidance", {"action": "clear", "reason": "user_cloud_button"})
        if self._active:
            self._sync_geometry_and_visibility(should_show=True)
        else:
            self._layout_rects(float(self.width()), float(self.height()))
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

    def _open_discreet_menu(self, global_pos: QPoint | None = None) -> QMenu:
        """Opens the discreet Skydive context menu (non-blocking popup in offscreen mode)."""
        menu = self.build_context_menu()
        self._last_menu = menu
        self._hover_collapse_deadline = 0.0
        if global_pos is None:
            if not self._menu_btn_rect.isEmpty():
                anchor = QPoint(
                    int(round(self._menu_btn_rect.left())),
                    int(round(self._menu_btn_rect.bottom())) + 4,
                )
            else:
                anchor = QPoint(max(0, self.width() - 24), self.height() + 4)
            global_pos = self.mapToGlobal(anchor)
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            menu.popup(global_pos)
            return menu
        menu.exec(global_pos)
        return menu

    def _set_bar_theme(self, theme: str) -> None:
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_bar_theme"):
            voice.set_skydive_bar_theme(theme, event_bus=bus)
        elif voice is not None:
            voice.skydive_bar_theme = theme
        self._sync_inline_input_style()
        self.task_pill.set_theme(self._bar_theme())
        self.update()

    def _revoke_cloud_screen_consent(self) -> None:
        consent = getattr(self.runtime, "screen_consent", None)
        if consent is not None:
            consent.revoke()
        if self._on_cloud_screen_changed is not None:
            self._on_cloud_screen_changed()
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
        if not nxt:
            self._revoke_cloud_screen_consent()
        self._status = "Escuchando" if nxt else "Pantalla pausada"
        self.update()
        return nxt

    def _dismiss_reply_card(self) -> None:
        """Dismisses the on-demand floating response card while keeping the top Skydive bar active and history intact."""
        self._hide_reply_bubble_state()
        self._user_text = ""
        if (
            self._minimal_dock
            and not self._hovering_widget
            and not self._pinned_open
            and not self.composer.isVisible()
        ):
            self._expanded = False
            self._hover_collapse_deadline = 0.0
        if self._active and not self._user_dismissed:
            if self._state not in ("stopped", "paused"):
                self._state = "listening"
                self._status = "Escuchando"
            self._sync_geometry_and_visibility(should_show=True)

    def _hit_test_button(self, pos: QPointF) -> str | None:
        self._ensure_layout_rects()
        if (not self._clear_marks_btn_rect.isEmpty()) and self._clear_marks_btn_rect.contains(pos):
            return "clear_marks"
        if (not self._wave_rect.isEmpty()) and self._wave_rect.contains(pos):
            return "voice_pause"
        if (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
            return "stop"
        if (not self._menu_btn_rect.isEmpty()) and self._menu_btn_rect.contains(pos):
            return "menu"
        if (not self._close_btn_rect.isEmpty()) and self._close_btn_rect.contains(pos):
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
        if (not self._inline_input_rect.isEmpty()) and self._inline_input_rect.contains(pos):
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
        if self._state in ("paused", "stopped") and self._streaming:
            self._streaming = False
        if not self._active or self._closed:
            self._timer.stop()
            return
        self.expire_reply_if_needed()
        self.expire_task_pill_if_needed()
        self.expire_collapse_if_needed()
        if self._composing:
            self.controls.refresh()
        if self._task_pill_visible and self.task_pill.isVisible():
            self.task_pill.set_phase(self._phase)
        if self.isVisible():
            self.update()

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._hovering_widget = True
        self._hover_collapse_deadline = 0.0
        if self.is_collapsed and not self._dragging:
            self._ensure_layout_rects()
            pos = event.position() if hasattr(event, "position") else QPointF()
            if (not self._clear_marks_btn_rect.isEmpty()) and self._clear_marks_btn_rect.contains(pos):
                self._hover_btn = "clear_marks"
                self._sync_hover_tooltip("clear_marks")
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                self.update()
            elif (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
                self._hover_btn = "stop"
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                self.update()
            elif self._cloud_mode:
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
                if (not self._clear_marks_btn_rect.isEmpty()) and self._clear_marks_btn_rect.contains(pos):
                    self._clear_guidance_action()
                    event.accept()
                    return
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
            if (not self._clear_marks_btn_rect.isEmpty()) and self._clear_marks_btn_rect.contains(pos):
                self._clear_guidance_action()
                event.accept()
                return
            if (not self._wave_rect.isEmpty()) and self._wave_rect.contains(pos):
                self._toggle_pause_task_action()
                event.accept()
                return
            if (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
                self._trigger_stop_action()
                event.accept()
                return
            if (not self._menu_btn_rect.isEmpty()) and self._menu_btn_rect.contains(pos):
                self._open_discreet_menu()
                event.accept()
                return
            if (not self._close_btn_rect.isEmpty()) and self._close_btn_rect.contains(pos):
                self.dismiss_bar(reason="bar_close_button")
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
            self._sync_task_pill_position()
            event.accept()
            return

        self._hovering_widget = True
        self._hover_collapse_deadline = 0.0
        pos = event.position()
        if self.is_collapsed:
            if (not self._clear_marks_btn_rect.isEmpty()) and self._clear_marks_btn_rect.contains(pos):
                if self._hover_btn != "clear_marks":
                    self._hover_btn = "clear_marks"
                    self._sync_hover_tooltip("clear_marks")
                    self.update()
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                event.accept()
                return
            if (not self._stop_btn_rect.isEmpty()) and self._stop_btn_rect.contains(pos):
                if self._hover_btn != "stop":
                    self._hover_btn = "stop"
                    self._sync_hover_tooltip("stop")
                    self.update()
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                event.accept()
                return
            if self._cloud_mode:
                if self._hover_btn is not None:
                    self._hover_btn = None
                    self._sync_hover_tooltip(None)
                    self.update()
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                event.accept()
                return
            self.expand_bar()
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return

        prev_hover_card = self._hovering_card
        self._hovering_card = (not self._card_rect.isEmpty()) and self._card_rect.contains(pos)
        hit = self._hit_test_button(pos)
        if hit is not None:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif self._is_drag_zone(pos):
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        if hit != self._hover_btn or self._hovering_card != prev_hover_card:
            self._hover_btn = hit
            self._sync_hover_tooltip(hit)
            self.update()
        super().mouseMoveEvent(event)

    def _sync_hover_tooltip(self, hit: str | None) -> None:
        tips = {
            "voice_pause": (
                f"Reanudar voz ({self.live_state_label})"
                if (self._paused or self._state == "stopped")
                else f"Pausar voz ({self.live_state_label})"
            ),
            "clear_marks": "Quitar marcas de pantalla (Ctrl+Shift+C)",
            "stop": "STOP: detiene todo y desactiva Pantalla IA",
            "menu": "Menú de Nova Agent · Voz, pantalla, nube y Centro de Misión",
            "close": "Ocultar barra flotante",
        }
        if hit in tips:
            self.setToolTip(tips[hit])
        else:
            self._sync_accessible_identity()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            was_collapsed_click = self._pressed_on_collapsed and not self._drag_moved
            self._dragging = False
            self._pressed_on_collapsed = False
            self._drag_moved = False
            if was_collapsed_click:
                if self._cloud_mode:
                    self.expand_to_bar()
                else:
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
        was_hovering_card = self._hovering_card
        self._hovering_widget = False
        self._hovering_card = False
        if self._hover_btn is not None or was_hovering_card:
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
            self._user_dismissed = True
            if self._state == "stopped":
                self._stopped_dismissed = True
            self._closed = True
            self._active = False
            self._timer.stop()
            self.inline_input.hide()
            self.clear_task_pill()
            self.task_pill.close()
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
    def _draw_pause_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        is_resumable = self._paused or self._state == "stopped"
        bg = (
            QColor(245, 158, 11, 34 if hovered else 20)
            if is_resumable
            else (QColor(15, 23, 42, 18) if hovered else QColor(15, 23, 42, 8))
        )
        rim = (
            QColor(217, 119, 6, 110)
            if is_resumable
            else (QColor(15, 23, 42, 36) if hovered else QColor(15, 23, 42, 22))
        )
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#b45309") if is_resumable else (QColor("#0f172a") if hovered else QColor("#334155"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        if is_resumable:
            tri = QPainterPath()
            tri.moveTo(c.x() - 2.6, c.y() - 4.0)
            tri.lineTo(c.x() + 4.0, c.y())
            tri.lineTo(c.x() - 2.6, c.y() + 4.0)
            tri.closeSubpath()
            p.drawPath(tri)
        else:
            p.drawRoundedRect(QRectF(c.x() - 3.4, c.y() - 3.8, 2.2, 7.6), 0.9, 0.9)
            p.drawRoundedRect(QRectF(c.x() + 1.2, c.y() - 3.8, 2.2, 7.6), 0.9, 0.9)

    def _draw_expand_panel_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        bg = QColor(14, 165, 233, 26) if hovered else QColor(15, 23, 42, 8)
        rim = QColor(14, 165, 233, 92) if hovered else QColor(15, 23, 42, 22)
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#0284c7") if hovered else QColor("#334155")
        pen = QPen(fg, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Top-right arrow
        p.drawLine(QPointF(c.x() + 0.6, c.y() - 0.6), QPointF(c.x() + 3.8, c.y() - 3.8))
        p.drawLine(QPointF(c.x() + 1.2, c.y() - 3.8), QPointF(c.x() + 3.8, c.y() - 3.8))
        p.drawLine(QPointF(c.x() + 3.8, c.y() - 3.8), QPointF(c.x() + 3.8, c.y() - 1.2))
        # Bottom-left arrow
        p.drawLine(QPointF(c.x() - 0.6, c.y() + 0.6), QPointF(c.x() - 3.8, c.y() + 3.8))
        p.drawLine(QPointF(c.x() - 3.8, c.y() + 1.2), QPointF(c.x() - 3.8, c.y() + 3.8))
        p.drawLine(QPointF(c.x() - 3.8, c.y() + 3.8), QPointF(c.x() - 1.2, c.y() + 3.8))

    def _draw_clear_marks_chip(self, p: QPainter, rect: QRectF, *, hovered: bool, is_dark: bool) -> None:
        rad = rect.height() * 0.5
        if is_dark:
            bg = QColor(14, 116, 144, 210 if hovered else 165)
            rim = QColor(56, 189, 248, 210 if hovered else 155)
            txt_col = QColor("#f0f9ff")
        else:
            bg = QColor(224, 242, 254, 250 if hovered else 235)
            rim = QColor(2, 132, 199, 170 if hovered else 120)
            txt_col = QColor("#0369a1")
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.95))
        p.drawRoundedRect(rect, rad, rad)
        cm_font = QFont("Segoe UI")
        cm_font.setPointSizeF(7.2)
        cm_font.setWeight(QFont.Weight.DemiBold)
        p.setFont(cm_font)
        p.setPen(txt_col)
        p.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), "✕ Marcas")

    def _draw_screen_ai_chip(self, p: QPainter, rect: QRectF, *, hovered: bool, is_dark: bool) -> None:
        ai_on = self.screen_ai_active
        if is_dark:
            bg = (
                QColor(22, 101, 52, 160 if hovered else 120)
                if ai_on
                else QColor(51, 65, 85, 165 if hovered else 125)
            )
            rim = QColor(74, 222, 128, 150) if ai_on else QColor(148, 163, 184, 95)
            txt_col = QColor("#dcfce7") if ai_on else QColor("#cbd5e1")
        else:
            bg = (
                QColor(220, 252, 231, 240 if hovered else 215)
                if ai_on
                else QColor(241, 245, 249, 240 if hovered else 215)
            )
            rim = QColor(22, 163, 74, 125) if ai_on else QColor(100, 116, 139, 85)
            txt_col = QColor("#166534") if ai_on else QColor("#475569")

        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawRoundedRect(rect, rect.height() * 0.5, rect.height() * 0.5)

        dot_col = QColor("#22c55e") if ai_on else QColor("#94a3b8")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(QPointF(rect.left() + 7.5, rect.center().y()), 2.7, 2.7)

        lbl_font = QFont("Segoe UI")
        lbl_font.setPointSizeF(7.2)
        lbl_font.setWeight(QFont.Weight.DemiBold)
        p.setFont(lbl_font)
        p.setPen(txt_col)
        lbl = "IA ON" if ai_on else "IA OFF"
        p.drawText(
            QRectF(rect.left() + 12.0, rect.top(), max(16.0, rect.width() - 14.0), rect.height()),
            int(Qt.AlignmentFlag.AlignCenter),
            lbl,
        )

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

    def _draw_collapse_cloud_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        bg = QColor(239, 68, 68, 26) if hovered else QColor(15, 23, 42, 8)
        rim = QColor(239, 68, 68, 92) if hovered else QColor(15, 23, 42, 22)
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#dc2626") if hovered else QColor("#475569")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        # Mini stylized cloud silhouette (3 puffs + base)
        p.drawEllipse(QPointF(c.x() - 2.6, c.y() + 0.8), 2.5, 2.3)
        p.drawEllipse(QPointF(c.x() + 0.2, c.y() - 0.8), 2.9, 2.7)
        p.drawEllipse(QPointF(c.x() + 3.0, c.y() + 0.9), 2.3, 2.1)
        p.drawRoundedRect(QRectF(c.x() - 4.5, c.y() + 0.6, 9.0, 2.7), 1.3, 1.3)

    def _draw_menu_dots_icon(self, p: QPainter, rect: QRectF, *, hovered: bool) -> None:
        bg = QColor(15, 23, 42, 18) if hovered else QColor(15, 23, 42, 8)
        rim = QColor(15, 23, 42, 36) if hovered else QColor(15, 23, 42, 22)
        p.setBrush(bg)
        p.setPen(QPen(rim, 0.9))
        p.drawEllipse(rect)

        c = rect.center()
        fg = QColor("#0f172a") if hovered else QColor("#334155")
        if self._bar_theme() == "dark":
            fg = QColor("#ffffff" if hovered else "#dce5f1")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        for dx in (-3.6, 0.0, 3.6):
            p.drawEllipse(QPointF(c.x() + dx, c.y()), 1.25, 1.25)

    def _draw_close_icon(
        self,
        p: QPainter,
        rect: QRectF,
        *,
        hovered: bool,
        subtle: bool = False,
        is_dark: bool | None = None,
    ) -> None:
        dark_surface = (self._bar_theme() == "dark") if is_dark is None else bool(is_dark)
        if subtle:
            if dark_surface:
                bg = QColor(248, 250, 252, 28) if hovered else QColor(248, 250, 252, 0)
                rim = QColor(248, 250, 252, 48) if hovered else QColor(248, 250, 252, 0)
            else:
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
                QColor("#f8fafc" if hovered else "#cbd5e1") if dark_surface else QColor("#0f172a" if hovered else "#64748b"),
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
        if self._state == "stopped":
            return "Detenido"
        if self._state == "paused":
            return "Pausado"
        if self._state == "acting":
            raw_act = str(self._status or "").strip()
            return raw_act or "Actuando"
        if self._state == "thinking":
            return "Pensando"
        if self._state == "writing":
            return "Escribiendo"
        if self._is_mic_muted():
            return "Silenciado"
        if getattr(getattr(self.runtime, "live_voice", None), "_local_stream_open", False):
            return "Voz local"
        lv = getattr(self.runtime, "live_voice", None)
        if lv is None or getattr(lv, "_voice_unavailable", False):
            return "Solo texto"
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
        font = QFont("Segoe UI")
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        p.setPen(txt_col)
        align = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        p.drawText(QRectF(lbl_left, rect.top() + 5, lbl_w, 16), align, BRAND)
        font.setPixelSize(11)
        font.setWeight(QFont.Weight.Medium)
        p.setFont(font)
        p.setPen(QColor("#cbd5e1" if is_dark else "#4b5f79"))
        elided = QFontMetricsF(font).elidedText(self._collapsed_status_label(), Qt.TextElideMode.ElideRight, lbl_w)
        p.drawText(QRectF(lbl_left, rect.top() + 20, lbl_w, 16), align, elided)

        if not self._badge_rect.isEmpty():
            draw_red_skydive_badge(
                p,
                self._badge_rect,
                phase=cur_phase,
                # Red is the product identity. Keep mute visible in the caption,
                # and stop the breathing animation when the mic is muted.
                state="idle" if mic_muted else self._state,
                muted=False,
            )
            # Crisp Screen-AI status dot on the top-right shoulder of the floating cloud
            ai_on = self.screen_ai_active
            dot_c = QPointF(self._badge_rect.right() - 7.0, self._badge_rect.top() + 8.0)
            p.setPen(QPen(QColor("#ffffff") if not is_dark else QColor("#0f172a"), 1.4))
            p.setBrush(QColor("#22c55e") if ai_on else QColor("#94a3b8"))
            p.drawEllipse(dot_c, 4.0, 4.0)

        # 6. Unobtrusive 1-click "✕ Marcas" pill directly below status pill ONLY while marks are active
        if not self._clear_marks_btn_rect.isEmpty():
            self._draw_clear_marks_chip(
                p,
                self._clear_marks_btn_rect,
                hovered=(self._hover_btn == "clear_marks"),
                is_dark=is_dark,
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

        # Left: compact Voice / Pause control (live waveform when active; play/paused cue when paused/stopped)
        mic_muted = self._is_mic_muted()
        is_resumable = self._paused or self._state == "stopped"
        loz_rect = self._wave_rect
        loz_rad = loz_rect.height() * 0.5
        if self._state == "stopped":
            loz_bg = QColor("#7f1d1d") if self._hover_btn == "voice_pause" else QColor("#450a0a")
        elif self._paused:
            loz_bg = QColor("#78350f") if self._hover_btn == "voice_pause" else QColor("#451a03")
        elif mic_muted:
            loz_bg = QColor("#334155")
        else:
            loz_bg = QColor("#1e293b") if self._hover_btn == "voice_pause" else QColor("#111827")
        p.setBrush(loz_bg)
        p.setPen(QPen(QColor(15, 23, 42, 48), 0.8))
        p.drawRoundedRect(loz_rect, loz_rad, loz_rad)

        if is_resumable:
            # Clean play/resume glyph inside left Voice/Pause control
            c = loz_rect.center()
            fg = QColor("#fca5a5") if self._state == "stopped" else QColor("#fcd34d")
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fg)
            tri = QPainterPath()
            tri.moveTo(c.x() - 3.6, c.y() - 5.2)
            tri.lineTo(c.x() + 5.2, c.y())
            tri.lineTo(c.x() - 3.6, c.y() + 5.2)
            tri.closeSubpath()
            p.drawPath(tri)
        else:
            bar_heights = [3.2] * 7 if mic_muted else self.waveform_bar_heights(phase=cur_phase)
            wave_col = QColor("#94a3b8") if mic_muted else self._waveform_color()
            bar_w = 2.2
            bar_gap = 2.6
            total_wave_w = len(bar_heights) * bar_w + (len(bar_heights) - 1) * bar_gap
            wave_x = loz_rect.center().x() - total_wave_w * 0.5
            p.setPen(Qt.PenStyle.NoPen)
            for idx, bh in enumerate(bar_heights):
                draw_h = min(17.0, max(3.0, bh * 0.80))
                bx = wave_x + idx * (bar_w + bar_gap)
                alpha = int(170 + 75 * _WAVE_ENVELOPE[idx]) if mic_muted else int(190 + 65 * _WAVE_ENVELOPE[idx])
                col = QColor(wave_col.red(), wave_col.green(), wave_col.blue(), alpha)
                p.setBrush(col)
                p.drawRoundedRect(QRectF(bx, cy - draw_h * 0.5, bar_w, draw_h), bar_w * 0.5, bar_w * 0.5)

        # Subtle status dot in the left-of-input draggable handle reflecting voice & Screen-AI state
        dot_x = loz_rect.right() + 9.0
        # Sharing is independent of the mic. Never hide it behind the mute state.
        if self.screen_ai_active:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor("#45deb4" if is_dark else "#047857"), 1.5))
            p.drawRoundedRect(QRectF(dot_x - 5, cy - 5, 10, 7), 1.5, 1.5)
            p.drawLine(QPointF(dot_x, cy + 2), QPointF(dot_x, cy + 5))
            p.drawLine(QPointF(dot_x - 3, cy + 5), QPointF(dot_x + 3, cy + 5))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#94a3b8" if mic_muted else _STATE_DOT_COLORS.get(self._state, "#10b981")))
            p.drawEllipse(QPointF(dot_x, cy), 3.0, 3.0)

        if not self._inline_input_rect.isEmpty():
            in_r = self._inline_input_rect
            in_rad = in_r.height() * 0.5
            in_bg = QColor(30, 41, 59, 210) if is_dark else QColor(255, 255, 255, 236)
            in_rim = QColor(248, 250, 252, 36) if is_dark else QColor(15, 23, 42, 24)
            p.setBrush(in_bg)
            p.setPen(QPen(in_rim, 0.9))
            p.drawRoundedRect(in_r, in_rad, in_rad)

        # Conditional v104 "✕ Marcas" chip ONLY when whiteboard annotations are active
        if not self._clear_marks_btn_rect.isEmpty():
            self._draw_clear_marks_chip(
                p,
                self._clear_marks_btn_rect,
                hovered=(self._hover_btn == "clear_marks"),
                is_dark=is_dark,
            )

        # Right: ONLY compact STOP (■), discreet Menu (⋯), and discreet Close (×)
        if not self._stop_btn_rect.isEmpty():
            self._draw_stop_icon(p, self._stop_btn_rect, hovered=(self._hover_btn == "stop"))
        if not self._menu_btn_rect.isEmpty():
            self._draw_menu_dots_icon(p, self._menu_btn_rect, hovered=(self._hover_btn == "menu"))
        if not self._close_btn_rect.isEmpty():
            self._draw_close_icon(p, self._close_btn_rect, hovered=(self._hover_btn == "close"))

    def _render_response_card(
        self,
        p: QPainter,
        card_rect: QRectF,
        cur_phase: float,
    ) -> None:
        show_eyebrow = bool(not self._live_stream_card and not self._streaming)
        rad = 15.0 if show_eyebrow else min(18.0, card_rect.height() * 0.44)
        pulse = 0.5 + 0.5 * math.sin(cur_phase)
        is_dark = self._resolve_adaptive_card_theme(refresh=False) == "dark"

        # Soft downward-only drop shadow (preserves strictly transparent 8px gap above card)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 44 if is_dark else 24))
        p.drawRoundedRect(card_rect.adjusted(-1.0, 2.0, 1.0, 4.0), rad, rad)

        # Ultra-clean Skydive adaptive pill: solid near-black (#0A0A0C) on bright screens,
        # solid pure white (#FFFFFF) on dark screens.
        if is_dark:
            p.setBrush(QColor(10, 10, 12, 250))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(card_rect, rad, rad)
            text_col = QColor("#FFFFFF")
        else:
            p.setBrush(QColor(255, 255, 255, 252))
            p.setPen(QPen(QColor(15, 23, 42, 22), 0.85))
            p.drawRoundedRect(card_rect, rad, rad)
            text_col = QColor("#0F172A")

        inner_x = card_rect.left() + (14.0 if show_eyebrow else 16.0)
        sources_reserve = 28.0 if self._source_rects else 0.0
        r_font = QFont("Segoe UI", 10, QFont.Weight.Normal)

        if show_eyebrow:
            # Subtle top eyebrow on static on-demand / sources cards only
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
            p.setPen(QColor("#cedbea" if is_dark else "#64748b"))
            eye_w = max(40.0, self._card_dismiss_rect.left() - (inner_x + 12.0) - 6.0)
            p.drawText(
                QRectF(inner_x + 12.0, eye_cy - 8.0, eye_w, 16.0),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                BRAND,
            )

            if not self._card_dismiss_rect.isEmpty():
                self._draw_close_icon(
                    p,
                    self._card_dismiss_rect,
                    hovered=(self._hover_btn == "card_dismiss"),
                    subtle=True,
                    is_dark=is_dark,
                )

            inner_w = max(100.0, card_rect.width() - 28.0)
            body_y = card_rect.top() + 28.0
            body_h = max(18.0, card_rect.bottom() - body_y - 10.0 - sources_reserve)
            p.setFont(r_font)
            p.setPen(text_col)
            p.drawText(
                QRectF(inner_x, body_y, inner_w, body_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
                self._reply_text,
            )
        else:
            # Ultra-clean Skydive live streaming pill: zero eyebrow noise, inline solid ● cursor dot
            # while streaming=True, and discreet hover-only dismiss × button.
            if (
                not self._card_dismiss_rect.isEmpty()
                and (self._hovering_card or self._hover_btn == "card_dismiss")
            ):
                self._draw_close_icon(
                    p,
                    self._card_dismiss_rect,
                    hovered=(self._hover_btn == "card_dismiss"),
                    subtle=True,
                    is_dark=is_dark,
                )
            right_reserve = 30.0 if not self._card_dismiss_rect.isEmpty() else 16.0
            inner_w = max(100.0, card_rect.width() - 16.0 - right_reserve)
            body_y = card_rect.top() + 8.0
            body_h = max(18.0, card_rect.height() - 16.0 - sources_reserve)
            p.setFont(r_font)
            p.setPen(text_col)
            display_txt = self.live_stream_pill_text_with_cursor()
            p.drawText(
                QRectF(inner_x, body_y, inner_w, body_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
                display_txt,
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
