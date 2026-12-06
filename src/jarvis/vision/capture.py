from __future__ import annotations

import ctypes
import io
import time
from typing import Any

import numpy as np

from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.vision.ocr import recognize_text_windows_ocr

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


get_foreground_window_title = _foreground_title


def _open_sct():
    # Support mss.MSS (newer mss) cleanly while staying compatible with mss.mss
    factory = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
    return factory()


class ScreenCaptureService:
    """
    Privacy-gated DPI-aware multi-monitor desktop capture + frame change detection + Windows OCR.
    Never claims screen visibility if `screen_enabled=False` or capture backend fails.
    """

    def __init__(
        self,
        *,
        excluded_titles: list[str] | None = None,
        screen_enabled: bool = True,
        camera_enabled: bool = False,
    ) -> None:
        enable_dpi_awareness()
        raw_excluded = (
            ["KeePass", "1Password", "Bitwarden", "Windows Security", "CredentialUIBroker"]
            if excluded_titles is None
            else excluded_titles
        )
        self.excluded_titles = [t.lower() for t in raw_excluded]
        self.screen_enabled = screen_enabled
        self.camera_enabled = camera_enabled
        self._last_thumb: np.ndarray | None = None
        self.last_capture_ok: bool = False
        self.last_window_title: str = ""

    def list_monitors(self) -> list[dict[str, Any]]:
        if mss is None:
            return []
        try:
            with _open_sct() as sct:
                return [
                    {
                        "index": idx,
                        "left": m.get("left", 0),
                        "top": m.get("top", 0),
                        "width": m.get("width", 0),
                        "height": m.get("height", 0),
                        "is_primary": bool(m.get("is_primary", idx == 1)),
                    }
                    for idx, m in enumerate(sct.monitors)
                ]
        except Exception:
            return []

    def is_window_excluded(self, title: str) -> bool:
        low = (title or "").lower()
        return any(ex in low for ex in self.excluded_titles)

    def _compute_change_ratio(self, img: Any) -> tuple[bool, float]:
        gray = img.convert("L").resize((32, 18))
        arr = np.asarray(gray, dtype=np.float32)
        if self._last_thumb is None or self._last_thumb.shape != arr.shape:
            self._last_thumb = arr
            return True, 1.0
        diff = float(np.mean(np.abs(arr - self._last_thumb)) / 255.0)
        self._last_thumb = arr
        return diff > 0.015, round(diff, 4)

    def capture_screen(
        self,
        *,
        monitor_index: int = 1,
        window_title_override: str | None = None,
        with_local_ocr: bool = False,
    ) -> dict[str, Any]:
        if not self.screen_enabled:
            self.last_capture_ok = False
            return {"ok": False, "blocked": True, "reason": "Captura de pantalla desactivada por el usuario."}

        title = window_title_override if window_title_override is not None else _foreground_title()
        if self.is_window_excluded(title):
            self.last_capture_ok = False
            return {
                "ok": False,
                "blocked": True,
                "reason": f"Ventana excluida por seguridad crítica: '{title}'",
            }

        if mss is None:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": "Backend mss no disponible."}

        try:
            from PIL import Image

            with _open_sct() as sct:
                idx = monitor_index if 0 <= monitor_index < len(sct.monitors) else (1 if len(sct.monitors) > 1 else 0)
                mon = sct.monitors[idx]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

            changed, diff_ratio = self._compute_change_ratio(img)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=80)
            jpeg_bytes = buf.getvalue()
            self.last_capture_ok = True
            self.last_window_title = title

            ocr_txt = ""
            if with_local_ocr:
                ocr_res = recognize_text_windows_ocr(jpeg_bytes)
                ocr_txt = str(ocr_res.get("text") or "")

            return {
                "ok": True,
                "blocked": False,
                "monitor_index": idx,
                "monitors_count": max(1, len(self.list_monitors()) - 1),
                "window_title": title,
                "width": raw.width,
                "height": raw.height,
                "screen_changed": changed,
                "change_ratio": diff_ratio,
                "ocr_text": ocr_txt,
                "jpeg_bytes": jpeg_bytes,
                "captured_at": time.time(),
            }
        except Exception as exc:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": f"Captura no disponible en sesión actual: {type(exc).__name__}"}

    def capture_stream_jpeg(
        self,
        max_w: int = 1280,
        max_h: int = 720,
        quality: int = 75,
        *,
        monitor_index: int = 1,
        window_title_override: str | None = None,
    ) -> dict[str, Any]:
        """Fast downscaled JPEG capture in RAM for low-latency live WebSocket video streaming."""
        if not self.screen_enabled:
            self.last_capture_ok = False
            return {"ok": False, "blocked": True, "reason": "Captura de pantalla desactivada por el usuario."}

        title = window_title_override if window_title_override is not None else _foreground_title()
        if self.is_window_excluded(title):
            self.last_capture_ok = False
            return {"ok": False, "blocked": True, "reason": f"Ventana excluida por seguridad: '{title}'"}

        if mss is None:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": "Backend mss no disponible."}

        try:
            from PIL import Image

            with _open_sct() as sct:
                idx = monitor_index if 0 <= monitor_index < len(sct.monitors) else (1 if len(sct.monitors) > 1 else 0)
                mon = sct.monitors[idx]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

            changed, diff_ratio = self._compute_change_ratio(img)
            img.thumbnail((max_w, max_h), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            self.last_capture_ok = True
            self.last_window_title = title
            return {
                "ok": True,
                "blocked": False,
                "monitor_index": idx,
                "window_title": title,
                "width": img.width,
                "height": img.height,
                "screen_changed": changed,
                "change_ratio": diff_ratio,
                "jpeg_bytes": buf.getvalue(),
                "captured_at": time.time(),
            }
        except Exception as exc:
            self.last_capture_ok = False
            return {"ok": False, "blocked": False, "reason": f"Captura no disponible: {type(exc).__name__}"}

    @staticmethod
    def sanitize_ocr_or_screen_text(source: str, text: str) -> dict[str, Any]:
        hits = PromptInjectionGuard.detect(text)
        return {
            "wrapped": PromptInjectionGuard.wrap_untrusted(source, text),
            "injection_detected": len(hits) > 0,
        }
