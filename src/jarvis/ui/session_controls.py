"""Keyboard-accessible session controls, shown only while composing."""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QPushButton, QVBoxLayout, QWidget

BRAND = "Nova Agent"


class ComposeFocus:
    """Keep only an HWND and its process ID for the duration of an explicit edit."""

    def __init__(self) -> None:
        self.target: tuple[int, int] | None = None

    @staticmethod
    def _pid(hwnd: int) -> int:
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        return int(pid.value)

    def remember(self, bar: QWidget) -> None:
        if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
        if hwnd and hwnd != int(bar.winId()):
            pid = self._pid(hwnd)
            self.target = (hwnd, pid) if pid and pid != os.getpid() else None

    def release(self, bar: QWidget) -> bool:
        if self.target is None:
            return True
        hwnd, pid = self.target
        api = ctypes.windll.user32
        foreground = int(api.GetForegroundWindow() or 0)
        if foreground == hwnd and self._pid(hwnd) == pid:
            self.target = None
            return True
        if (foreground != int(bar.winId()) or self._pid(hwnd) != pid or
                not api.IsWindowVisible(hwnd) or api.IsIconic(hwnd)):
            return False
        api.SetForegroundWindow(hwnd)
        if api.GetForegroundWindow() != hwnd:
            return False
        self.target = None
        return True


class SessionControls(QWidget):
    """Inline settings with explicit sharing, independent mic mute and a read-only mode."""

    HEIGHT = 73

    def __init__(self, bar) -> None:
        super().__init__(bar)
        self.bar = bar
        self._theme = ""
        self._notice = ""
        self._until = 0.0
        self._sharing_until = 0.0
        self._share_action = ""
        self._line = ""
        box = QVBoxLayout(self)
        box.setContentsMargins(10, 31, 10, 10)
        row = QHBoxLayout()
        row.setSpacing(5)
        box.addLayout(row)

        def button(tip, fn, weight):
            btn = QPushButton(self)
            btn.setAccessibleName(tip)
            btn.setToolTip(tip)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setMinimumWidth(0)
            btn.setFixedHeight(29)
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            btn.clicked.connect(fn)
            row.addWidget(btn, weight)
            return btn

        self.mode = button("Cambiar entre Guía y Actuar · Ctrl+G", self.switch, 23)
        self.mic = button("Silenciar o activar el micrófono · Ctrl+D", self.toggle_mic, 26)
        self.screen = button("Activar vista local o controlar el envío de imágenes a la IA", self.toggle_screen, 39)
        self.dock = button("Contraer a la nube flotante de Nova Agent", bar.collapse_to_cloud, 12)
        self.dock.setText("−")
        self.hide()

    def cancel_confirmation(self) -> None:
        if self._share_action:
            self._share_action = ""
            self._sharing_until = self._until = 0.0

    def notice(self, text: str, seconds: float = 3.5, *, confirm: str = "") -> None:
        self.cancel_confirmation()
        if confirm:
            self._share_action = confirm
            self._sharing_until = time.monotonic() + seconds
        self._notice = text
        self._until = time.monotonic() + seconds
        self.refresh()

    def switch(self) -> None:
        mode = self.bar._toggle_action_mode()
        self.notice("Solo señala. No hará clic ni escribirá." if mode == "guide"
                    else "Actuará con las autorizaciones vigentes.")

    def toggle_mic(self) -> None:
        permissions = getattr(self.bar.runtime, "persistent_permissions", None)
        if permissions and not permissions.is_resource_enabled("microphone"):
            self.notice("Sin permiso de voz. Puedes escribir.")
            return
        muted = self.bar._toggle_mic_mute()
        self.notice("Micrófono silenciado" if muted else self.bar.connection_label())

    def toggle_screen(self) -> None:
        bar = self.bar
        share = getattr(bar.runtime, "screen_consent", None)
        if share and share.is_active():
            bar._toggle_screen_ai_quick()
            self._sharing_until = 0.0
            self.notice("Pantalla desconectada")
        elif bar.is_paused or bar.live_state == "stopped":
            self.notice("Reanuda antes de compartir.")
        else:
            cap = getattr(bar.runtime, "capture", None)
            store = getattr(getattr(bar.runtime, "perception", None), "context_store", None)
            local = bool(cap and cap.screen_enabled and not getattr(store, "paused", False))
            action = "share" if local else "local"
            if time.monotonic() >= self._sharing_until or self._share_action != action:
                self.notice("¿Compartir pantalla con IA esta sesión?" if local else "¿Activar solo la vista local?",
                            6, confirm=action)
                return
            self._sharing_until = 0.0
            if local:
                ok = bar._toggle_screen_ai_quick()
                self.notice("Compartiendo pantalla con IA" if ok else "Revisa la conexión y los permisos.")
                return
            permissions = getattr(bar.runtime, "persistent_permissions", None)
            if cap is None or permissions is None or not permissions.is_resource_enabled("screen"):
                self.notice("No hay permiso de pantalla.")
                return
            cap.screen_enabled = True
            if store is not None:
                store.set_paused(False)
            if bar._on_cloud_screen_changed is not None:
                bar._on_cloud_screen_changed()
            self.notice("Vista local activa. Sin envío de imágenes.")

    def hideEvent(self, event) -> None:  # noqa: N802
        self.cancel_confirmation()
        self._until = 0.0
        super().hideEvent(event)

    def refresh(self) -> None:
        b = self.bar
        now = time.monotonic()
        dark = b._bar_theme() == "dark"
        theme = "dark" if dark else "light"
        if self._theme != theme:
            self._theme = theme
            bg, text, hover = ("#303b50", "#f5f8ff", "#414f69") if dark else ("#edf1f6", "#182436", "#e0e7f0")
            self.setStyleSheet(
                f"QPushButton {{background:{bg}; color:{text}; border:1px solid transparent;"
                "border-radius:10px; font:600 12px 'Segoe UI'; padding:0; }"
                f"QPushButton:hover {{background:{hover};}}"
                "QPushButton:focus {border:1px solid #669af6;}"
                "QPushButton[accent=true] {color:white; background:#1d5d57;}"
                "QPushButton[accent=true]:hover {background:#167769;}"
                "QPushButton[confirm=true] {color:white; background:#245fb9;}"
            )
        sharing = b.screen_ai_active
        mic = not b._is_mic_muted()
        guide = b.action_mode == "guide"
        cap = getattr(b.runtime, "capture", None)
        store = getattr(getattr(b.runtime, "perception", None), "context_store", None)
        local = bool(cap and cap.screen_enabled and not getattr(store, "paused", False))
        if (b.is_paused or b.live_state == "stopped" or sharing or now >= self._sharing_until
                or self._share_action != ("share" if local else "local")):
            self.cancel_confirmation()
        confirm = bool(self._share_action)
        line = self._notice if now < self._until else b.connection_label()
        if confirm:
            screen_text = "Compartir" if self._share_action == "share" else "Activar local"
        elif b.is_paused:
            screen_text = "En pausa"
        else:
            screen_text = "Pantalla IA" if sharing else ("Solo local" if local else "Sin pantalla")
        for button, text, active in (
            (self.mode, "Guía" if guide else "Actuar", guide),
            (self.mic, ("Mic. activo" if b.microphone_available() else "Sin voz") if mic else "Sin mic.", mic and b.microphone_available()),
            (self.screen, screen_text, sharing),
        ):
            if button.text() != text:
                button.setText(text)
            pending = bool(button is self.screen and confirm)
            if button.property("accent") != active or button.property("confirm") != pending:
                button.setProperty("accent", active)
                button.setProperty("confirm", pending)
                button.style().unpolish(button)
                button.style().polish(button)
        if line != self._line:
            self._line = line
            self.setAccessibleName(BRAND + " · " + line)
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        dark = self._theme == "dark"
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#394357" if dark else "#d4dbe4"), 1))
        p.setBrush(QColor("#172135" if dark else "#ffffff"))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 17, 17)
        f = QFont("Segoe UI")
        f.setPixelSize(12)
        f.setWeight(QFont.Weight.Bold)
        p.setFont(f)
        p.setPen(QColor("#ff999e" if dark else "#bc3843"))
        p.drawText(14, 20, BRAND)
        start = 14 + QFontMetrics(f).horizontalAdvance(BRAND) + 14
        f.setWeight(QFont.Weight.Medium)
        f.setPixelSize(12)
        p.setFont(f)
        p.setPen(QColor("#dde5f0" if dark else "#35445a"))
        available = self.width() - start - 12
        if QFontMetrics(f).horizontalAdvance(self._line) > available:
            f.setPixelSize(11)
            p.setFont(f)
        p.drawText(start, 20, QFontMetrics(f).elidedText(self._line, Qt.TextElideMode.ElideRight, available))
        p.end()
