from __future__ import annotations

import ctypes
import io
import time
from typing import Any

from jarvis.security.sandbox import PromptInjectionGuard

try:
    import mss
except Exception:
    mss = None


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _foreground_title() -> str:
    try:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return ""
        ln = u.GetWindowTextLengthW(hwnd)
        if ln <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(ln + 1)
        u.GetWindowTextW(hwnd, buf, ln + 1)
        return buf.value.strip()
    except Exception:
        return ""


class ScreenCaptureService:
    """
    Privacy-gated DPI-aware desktop capture service:
    - Refuses capture whenever the active window title matches excluded password managers,
      UAC prompts, or user-excluded screens.
    - Camera disabled by default (`camera_enabled=False`) unless explicitly enabled.
    """

    def __init__(
        self,
        *,
        excluded_titles: list[str] | None = None,
        screen_enabled: bool = True,
        camera_enabled: bool = False,
    ) -> None:
        enable_dpi_awareness()
        self.excluded_titles = [t.lower() for t in (excluded_titles or ["KeePass", "1Password", "Bitwarden", "password", "contraseña", "Windows Security"])]
        self.screen_enabled = screen_enabled
        self.camera_enabled = camera_enabled

    def is_window_excluded(self, title: str) -> bool:
        low = (title or "").lower()
        return any(ex in low for ex in self.excluded_titles)

    def capture_screen(self, *, window_title_override: str | None = None) -> dict[str, Any]:
        if not self.screen_enabled:
            return {"ok": False, "blocked": True, "reason": "Captura de pantalla desactivada por el usuario."}

        title = window_title_override if window_title_override is not None else _foreground_title()
        if self.is_window_excluded(title):
            return {
                "ok": False,
                "blocked": True,
                "reason": f"Ventana excluida por privacidad/seguridad: '{title}'",
            }

        if mss is None:
            return {"ok": False, "blocked": False, "reason": "Backend mss no disponible."}

        try:
            from PIL import Image

            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=80)
            return {
                "ok": True,
                "blocked": False,
                "window_title": title,
                "width": raw.width,
                "height": raw.height,
                "jpeg_bytes": buf.getvalue(),
                "captured_at": time.time(),
            }
        except Exception as exc:
            return {"ok": False, "blocked": False, "reason": f"Captura no disponible en sesión actual: {type(exc).__name__}"}

    @staticmethod
    def sanitize_ocr_or_screen_text(source: str, text: str) -> dict[str, Any]:
        hits = PromptInjectionGuard.detect(text)
        return {
            "wrapped": PromptInjectionGuard.wrap_untrusted(source, text),
            "injection_detected": len(hits) > 0,
        }
