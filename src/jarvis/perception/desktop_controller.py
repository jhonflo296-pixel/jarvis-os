from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Any

from jarvis.observability.logging import redact_secrets

if os.name == "nt":
    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def human_idle_ms() -> float:
    """Returns milliseconds since the last real human keyboard/mouse input via Win32 GetLastInputInfo."""
    if os.name != "nt":
        return 10000.0
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            tick = int(ctypes.windll.kernel32.GetTickCount64() & 0xFFFFFFFF)
            diff = (tick - int(lii.dwTime)) & 0xFFFFFFFF
            return float(diff)
    except Exception:
        pass
    return 10000.0


def should_yield_to_human(threshold_ms: float = 350.0) -> bool:
    return human_idle_ms() < threshold_ms


def manage_clipboard(*, action: str = "read", text: str = "") -> dict[str, Any]:
    """Structured Windows clipboard read/write using win32clipboard cleanly with secret redaction on logs."""
    act = (action or "read").strip().lower()
    if os.name != "nt":
        return {"ok": False, "error": "Portapapeles nativo solo disponible en Windows."}
    try:
        import win32clipboard
        import win32con
    except Exception as exc:
        return {"ok": False, "error": f"win32clipboard no disponible: {exc}"}

    if act == "read":
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    data = str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT) or "")
                else:
                    data = ""
            finally:
                win32clipboard.CloseClipboard()
            return {
                "ok": True,
                "action": "read",
                "length": len(data),
                "text": data[:8000],
                "redacted_preview": redact_secrets(data[:200]),
            }
        except Exception as exc:
            return {"ok": False, "action": "read", "error": f"{type(exc).__name__}: {exc}"}

    if act == "write":
        if not isinstance(text, str):
            return {"ok": False, "action": "write", "error": "Se requiere cadena de texto."}
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            finally:
                win32clipboard.CloseClipboard()
            return {
                "ok": True,
                "action": "write",
                "length": len(text),
                "redacted_preview": redact_secrets(text[:120]),
            }
        except Exception as exc:
            return {"ok": False, "action": "write", "error": f"{type(exc).__name__}: {exc}"}

    return {"ok": False, "error": f"Acción de portapapeles no soportada: {act}"}
