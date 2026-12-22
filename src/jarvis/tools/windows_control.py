from __future__ import annotations

import contextlib
import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from ctypes import wintypes
from pathlib import Path
from typing import Any

import psutil

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9
WM_CLOSE = 0x0010
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
VK_MENU = 0x12
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 0x00000001
VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
VK_MBUTTON = 0x04
_MODIFIER_RELEASE_VKS: tuple[int, ...] = (
    0x10,
    0x11,
    0x12,
    0xA0,
    0xA1,
    0xA2,
    0xA3,
    0xA4,
    0xA5,
    0x5B,
    0x5C,
)

_DEFAULT_CTYPES_WINDLL = getattr(ctypes, "windll", None)
_DPI_AWARENESS_APPLIED = False


def _ensure_dpi_awareness() -> bool:
    """Idempotently enables Per-Monitor DPI awareness when running on real Win32 ctypes.windll."""
    global _DPI_AWARENESS_APPLIED
    if os.name != "nt":
        return False
    cur_windll = getattr(ctypes, "windll", None)
    if cur_windll is None or cur_windll is not _DEFAULT_CTYPES_WINDLL:
        return False
    if _DPI_AWARENESS_APPLIED:
        return True
    applied = False
    try:
        set_ctx = getattr(cur_windll.user32, "SetProcessDpiAwarenessContext", None)
        if callable(set_ctx):
            applied = bool(set_ctx(ctypes.c_void_p(-4)))
    except Exception:
        applied = False
    if not applied:
        try:
            cur_windll.shcore.SetProcessDpiAwareness(2)
            applied = True
        except Exception:
            try:
                cur_windll.user32.SetProcessDPIAware()
                applied = True
            except Exception:
                pass
    _DPI_AWARENESS_APPLIED = True
    return applied


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def release_all_held_inputs() -> dict[str, Any]:
    """
    Safely sends KEYUP for held modifier keys (Shift/Ctrl/Alt/Win) and MOUSEEVENTF_*UP for held
    mouse buttons ONLY when `GetAsyncKeyState` reports them currently pressed.
    """
    if os.name != "nt":
        return {"ok": True, "released_keys": [], "released_buttons": [], "sent_events": 0}
    try:
        windll = getattr(ctypes, "windll", None)
        user32 = getattr(windll, "user32", None) if windll is not None else None
        get_state = getattr(user32, "GetAsyncKeyState", None) if user32 is not None else None
        if not callable(get_state):
            return {"ok": True, "released_keys": [], "released_buttons": [], "sent_events": 0}

        inputs: list[_INPUT] = []
        released_keys: list[int] = []
        released_buttons: list[str] = []

        for vk in _MODIFIER_RELEASE_VKS:
            if int(get_state(vk) or 0) & 0x8000:
                inputs.append(
                    _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0)))
                )
                released_keys.append(vk)

        for vk, up_flag, label in (
            (VK_LBUTTON, MOUSEEVENTF_LEFTUP, "left"),
            (VK_RBUTTON, MOUSEEVENTF_RIGHTUP, "right"),
            (VK_MBUTTON, MOUSEEVENTF_MIDDLEUP, "middle"),
        ):
            if int(get_state(vk) or 0) & 0x8000:
                inputs.append(
                    _INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, up_flag, 0, 0)))
                )
                released_buttons.append(label)

        if not inputs:
            return {"ok": True, "released_keys": [], "released_buttons": [], "sent_events": 0}

        arr = (_INPUT * len(inputs))(*inputs)
        sent = int(user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)) or 0)
        return {
            "ok": sent > 0,
            "released_keys": released_keys,
            "released_buttons": released_buttons,
            "sent_events": sent,
        }
    except Exception as exc:
        return {
            "ok": False,
            "released_keys": [],
            "released_buttons": [],
            "sent_events": 0,
            "error": type(exc).__name__,
        }


def get_virtual_screen_bounds() -> dict[str, int]:
    """Returns multi-monitor virtual desktop bounds `{left, top, width, height}` with 1920x1080 fallback."""
    fallback = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    if os.name != "nt":
        return fallback
    try:
        _ensure_dpi_awareness()
        user32 = ctypes.windll.user32
        left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if width <= 0 or height <= 0:
            return fallback
        return {"left": left, "top": top, "width": width, "height": height}
    except Exception:
        return fallback


def get_foreground_hwnd() -> int:
    """Returns the current foreground Win32 HWND (or 0 if unavailable)."""
    if os.name != "nt":
        return 0
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def verify_foreground_hwnd(expected_hwnd: int) -> bool:
    """Returns True iff the active foreground window HWND matches `expected_hwnd` (> 0)."""
    try:
        target = int(expected_hwnd)
    except (TypeError, ValueError):
        return False
    if target <= 0:
        return False
    return get_foreground_hwnd() == target


def get_monitor_rect_for_hwnd(hwnd: int) -> dict[str, int] | None:
    """Returns `{left, top, width, height, is_primary}` for the monitor containing `hwnd`."""
    if os.name != "nt":
        return None
    try:
        target = int(hwnd)
    except (TypeError, ValueError):
        return None
    if target <= 0:
        return None
    try:
        _ensure_dpi_awareness()
        cur_windll = getattr(ctypes, "windll", None)
        user32 = getattr(cur_windll, "user32", None) if cur_windll is not None else None
        if user32 is None:
            return None
        mon_from_win = user32.MonitorFromWindow
        get_mon_info = user32.GetMonitorInfoW
        if cur_windll is _DEFAULT_CTYPES_WINDLL:
            mon_from_win.argtypes = [wintypes.HWND, wintypes.DWORD]
            mon_from_win.restype = wintypes.HMONITOR
            get_mon_info.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
            get_mon_info.restype = wintypes.BOOL
        hmon = mon_from_win(target, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not get_mon_info(hmon, ctypes.byref(info)):
            return None
        left = int(info.rcMonitor.left)
        top = int(info.rcMonitor.top)
        width = int(info.rcMonitor.right) - left
        height = int(info.rcMonitor.bottom) - top
        if width <= 0 or height <= 0:
            return None
        return {
            "left": left,
            "top": top,
            "width": width,
            "height": height,
            "is_primary": bool(int(info.dwFlags) & MONITORINFOF_PRIMARY),
        }
    except Exception:
        return None


def _send_unicode_text(text: str) -> int:
    if os.name != "nt" or not text:
        return 0
    user32 = ctypes.windll.user32
    inputs: list[_INPUT] = []
    for ch in text:
        if ch == "\n":
            vk = 0x0D
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0, 0, 0))))
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))))
        else:
            raw_u16 = ch.encode("utf-16-le")
            for idx in range(0, len(raw_u16), 2):
                code_unit = int.from_bytes(raw_u16[idx : idx + 2], "little")
                inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE, 0, 0))))
                inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code_unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0))))
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)))


send_unicode_text = _send_unicode_text

VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "escape": 0x1B,
    "esc": 0x1B,
    "backspace": 0x08,
    "tab": 0x09,
    "space": 0x20,
    "f5": 0x74,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "pagedown": 0x22,
    "pageup": 0x21,
    "pgdn": 0x22,
    "pgup": 0x21,
    "home": 0x24,
    "end": 0x23,
    "delete": 0x2E,
    "del": 0x2E,
    "slash": 0xBF,
    "/": 0xBF,
    **{str(i): 0x30 + i for i in range(10)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
}


def send_vk_combo(combo: str) -> bool:
    """Dispatches instant Win32 keystrokes via SendInput (zero PowerShell overhead)."""
    if os.name != "nt":
        return False
    parts = [p.strip().lower() for p in (combo or "").split("+") if p.strip()]
    if not parts or any(p not in VK_MAP for p in parts):
        return False
    vks = [VK_MAP[p] for p in parts]
    inputs: list[_INPUT] = []
    for vk in vks:
        inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0, 0, 0))))
    for vk in reversed(vks):
        inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))))
    arr = (_INPUT * len(inputs))(*inputs)
    sent = int(ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)))
    return sent == len(inputs)


_CLIPBOARD_PASTE_LOCK = threading.Lock()
_DROPDOWN_ARROW_RE = re.compile(r"^(down|up|abajo|arriba)(?:\s*[:x*]\s*(\d+))?$", flags=re.IGNORECASE)


def _open_win32_clipboard_retry(win32clipboard: Any, attempts: int = 3, delay_s: float = 0.015) -> None:
    last_exc: Exception | None = None
    for idx in range(max(1, attempts)):
        try:
            win32clipboard.OpenClipboard()
            return
        except Exception as exc:
            last_exc = exc
            if idx + 1 < attempts:
                time.sleep(delay_s)
    if last_exc is not None:
        raise last_exc


def _clipboard_read_text() -> tuple[bool, str | None]:
    """Reads CF_UNICODETEXT from the Windows clipboard without altering its contents."""
    if os.name != "nt":
        return False, None
    try:
        import win32clipboard
        import win32con
    except Exception:
        return False, None
    try:
        _open_win32_clipboard_retry(win32clipboard)
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                data = str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT) or "")
                return True, data
            return True, None
        finally:
            with contextlib.suppress(Exception):
                win32clipboard.CloseClipboard()
    except Exception:
        return False, None


def _clipboard_write_text(text: str | None) -> bool:
    """Writes CF_UNICODETEXT to the Windows clipboard (or clears it when text is None)."""
    if os.name != "nt":
        return False
    try:
        import win32clipboard
        import win32con
    except Exception:
        return False
    try:
        _open_win32_clipboard_retry(win32clipboard)
        try:
            win32clipboard.EmptyClipboard()
            if text is not None:
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            return True
        finally:
            with contextlib.suppress(Exception):
                win32clipboard.CloseClipboard()
    except Exception:
        return False


def send_clear_and_type(text: str, *, clear_first: bool = True) -> dict[str, Any]:
    """
    Reliably clears the active field (Ctrl+A -> Backspace) when `clear_first=True` and enters full
    Unicode text (accents, ñ, emojis, multiline descriptions, emails, URLs). Uses atomic clipboard
    backup/restore + Ctrl+V for long/multiline/emoji strings and `_send_unicode_text` for short text.
    """
    payload = "" if text is None else str(text)
    if os.name != "nt":
        return {
            "ok": False,
            "cleared": False,
            "typed": False,
            "method": "unsupported",
            "chars": len(payload),
            "clipboard_restored": False,
            "error": "Entrada Win32 solo disponible en Windows.",
        }

    cleared = False
    if clear_first:
        sel_ok = bool(send_vk_combo("ctrl+a"))
        time.sleep(0.02)
        bs_ok = bool(send_vk_combo("backspace"))
        time.sleep(0.02)
        cleared = sel_ok and bs_ok

    if not payload:
        return {
            "ok": cleared if clear_first else True,
            "cleared": cleared,
            "typed": False,
            "method": "clear_only" if clear_first else "noop",
            "chars": 0,
            "clipboard_restored": False,
        }

    use_clipboard = (
        len(payload) >= 32
        or "\n" in payload
        or "\r" in payload
        or any(ord(ch) > 0xFFFF for ch in payload)
    )
    if use_clipboard:
        with _CLIPBOARD_PASTE_LOCK:
            backup_ok, prev_clip = _clipboard_read_text()
            if backup_ok and _clipboard_write_text(payload):
                pasted = False
                clipboard_restored = False
                try:
                    time.sleep(0.02)
                    pasted = bool(send_vk_combo("ctrl+v"))
                    if pasted:
                        time.sleep(0.04)
                finally:
                    clipboard_restored = bool(_clipboard_write_text(prev_clip))
                if pasted:
                    return {
                        "ok": True,
                        "cleared": cleared,
                        "typed": True,
                        "method": "clipboard_paste",
                        "chars": len(payload),
                        "clipboard_restored": clipboard_restored,
                    }

    sent = int(_send_unicode_text(payload) or 0)
    return {
        "ok": sent > 0,
        "cleared": cleared,
        "typed": sent > 0,
        "method": "unicode_sendinput",
        "chars": len(payload),
        "sent_events": sent,
        "clipboard_restored": False,
    }


def select_dropdown_option(
    option_text: str,
    *,
    press_enter: bool = True,
    step_delay_s: float = 0.08,
) -> dict[str, Any]:
    """
    Selects an option from an open native or web dropdown either by arrow-key steps (e.g. `down:3`,
    `up:2`, `abajo:2`) or by typing Unicode option text, then optionally confirming with `Enter`.
    """
    raw = str(option_text or "").strip()
    if os.name != "nt":
        return {"ok": False, "option": raw, "confirmed": False, "error": "Control Win32 solo disponible en Windows."}
    if not raw:
        return {"ok": False, "option": "", "confirmed": False, "error": "Opción de lista desplegable vacía."}

    delay = max(0.0, min(0.5, float(step_delay_s)))
    arrow_match = _DROPDOWN_ARROW_RE.match(raw)
    if arrow_match:
        direction = "down" if arrow_match.group(1).lower() in ("down", "abajo") else "up"
        count = max(1, min(50, int(arrow_match.group(2)))) if arrow_match.group(2) else 1
        steps_ok = True
        for idx in range(count):
            if not send_vk_combo(direction):
                steps_ok = False
                break
            if delay > 0.0 and idx + 1 < count:
                time.sleep(delay)
        enter_ok = False
        if press_enter and steps_ok:
            if delay > 0.0:
                time.sleep(delay)
            enter_ok = bool(send_vk_combo("enter"))
        return {
            "ok": steps_ok and (enter_ok if press_enter else True),
            "mode": "arrow_steps",
            "direction": direction,
            "steps": count,
            "confirmed": bool(press_enter and enter_ok),
            "option": raw,
        }

    sent = int(_send_unicode_text(raw) or 0)
    enter_ok = False
    if press_enter and sent > 0:
        if delay > 0.0:
            time.sleep(delay)
        enter_ok = bool(send_vk_combo("enter"))
    return {
        "ok": sent > 0 and (enter_ok if press_enter else True),
        "mode": "type_select",
        "option": raw,
        "confirmed": bool(press_enter and enter_ok),
        "sent_events": sent,
    }


def smooth_move_cursor(
    tx: int,
    ty: int,
    *,
    event_bus: Any = None,
    label: str = "",
    steps: int = 8,
    duration_s: float = 0.085,
) -> tuple[int, int]:
    """Moves cursor with an ease-out cubic trajectory while broadcasting JARVIS visual pointer."""
    tx_i, ty_i = int(tx), int(ty)
    if os.name != "nt":
        return tx_i, ty_i
    _ensure_dpi_awareness()
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    sx, sy = int(pt.x), int(pt.y)
    steps_n = max(1, int(steps))
    delay = max(0.004, float(duration_s) / steps_n)
    for i in range(1, steps_n + 1):
        if i == steps_n:
            cx, cy = tx_i, ty_i
        else:
            t = i / steps_n
            ease = 1.0 - ((1.0 - t) ** 3)
            cx = int(round(sx + (tx_i - sx) * ease))
            cy = int(round(sy + (ty_i - sy) * ease))
        user32.SetCursorPos(cx, cy)
        if event_bus is not None and (i == 1 or i % 2 == 0 or i == steps_n):
            event_bus.publish("agent.cursor", {"state": "move", "x": cx, "y": cy, "label": label})
        time.sleep(delay)
    after_pt = wintypes.POINT()
    ok_after = user32.GetCursorPos(ctypes.byref(after_pt))
    if ok_after == 0 and ok_after is not None:
        return tx_i, ty_i
    return int(after_pt.x), int(after_pt.y)


def _send_mouse_click_pulse(
    user32: Any,
    down_flag: int,
    up_flag: int,
    *,
    hold_s: float = 0.018,
) -> bool:
    """Dispatches a single mouse click pulse via Win32 SendInput with crisp hold, falling back to mouse_event."""
    send_input_fn = getattr(user32, "SendInput", None)
    if callable(send_input_fn):
        down_inp = _INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, down_flag, 0, 0)),
        )
        up_inp = _INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, up_flag, 0, 0)),
        )
        sent_down = int(send_input_fn(1, ctypes.byref(down_inp), ctypes.sizeof(_INPUT)) or 0)
        try:
            if hold_s > 0.0:
                time.sleep(hold_s)
        finally:
            sent_up = int(send_input_fn(1, ctypes.byref(up_inp), ctypes.sizeof(_INPUT)) or 0)
        return sent_down > 0 and sent_up > 0

    mouse_event_fn = getattr(user32, "mouse_event", None)
    if callable(mouse_event_fn):
        mouse_event_fn(down_flag, 0, 0, 0, 0)
        try:
            if hold_s > 0.0:
                time.sleep(hold_s)
        finally:
            mouse_event_fn(up_flag, 0, 0, 0, 0)
        return True
    return False


def perform_click_at(
    tx: int,
    ty: int,
    *,
    action: str = "click",
    event_bus: Any = None,
    label: str = "",
) -> tuple[int, int]:
    """Smoothly moves JARVIS cursor + OS pointer and executes a verified Win32 SendInput mouse action."""
    _ensure_dpi_awareness()
    ax, ay = smooth_move_cursor(tx, ty, event_bus=event_bus, label=label)
    if os.name != "nt":
        return ax, ay
    user32 = ctypes.windll.user32
    if event_bus is not None:
        event_bus.publish("agent.cursor", {"state": action, "x": ax, "y": ay, "label": label})
    if action == "click":
        _send_mouse_click_pulse(user32, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, hold_s=0.018)
    elif action == "double_click":
        for idx in range(2):
            _send_mouse_click_pulse(user32, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, hold_s=0.018)
            if idx == 0:
                time.sleep(0.035)
    elif action == "right_click":
        _send_mouse_click_pulse(user32, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, hold_s=0.018)
    return ax, ay


def _get_foreground_window_center() -> tuple[int, int] | None:
    """Returns the screen center (cx, cy) of the active foreground window on Windows."""
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow())
        if hwnd <= 0:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        w = int(rect.right) - int(rect.left)
        h = int(rect.bottom) - int(rect.top)
        if w < 20 or h < 20:
            return None
        return int(rect.left + w // 2), int(rect.top + h // 2)
    except Exception:
        return None


def send_mouse_wheel(
    delta: int,
    *,
    x: int | None = None,
    y: int | None = None,
    horizontal: bool = False,
    steps: int = 4,
    step_delay_s: float = 0.018,
    event_bus: Any = None,
    label: str = "",
) -> dict[str, Any]:
    """Dispatches smooth multi-notch Win32 SendInput wheel bursts with unsigned DWORD delta."""
    total_delta = int(delta)
    if total_delta == 0 or os.name != "nt":
        return {
            "ok": False,
            "sent": 0,
            "steps": 0,
            "delta": total_delta,
            "x": int(x) if x is not None else None,
            "y": int(y) if y is not None else None,
            "horizontal": bool(horizontal),
        }

    user32 = ctypes.windll.user32
    tx: int | None = int(x) if x is not None else None
    ty: int | None = int(y) if y is not None else None
    if tx is None or ty is None:
        center = _get_foreground_window_center()
        if center is not None:
            tx = center[0] if tx is None else tx
            ty = center[1] if ty is None else ty
        else:
            pt = wintypes.POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                tx = int(pt.x) if tx is None else tx
                ty = int(pt.y) if ty is None else ty

    ax, ay = tx, ty
    if tx is not None and ty is not None:
        ax, ay = smooth_move_cursor(
            tx,
            ty,
            event_bus=event_bus,
            label=label or "Desplazando",
            steps=4,
            duration_s=0.032,
        )
        if event_bus is not None:
            event_bus.publish("agent.cursor", {"state": "move", "x": ax, "y": ay, "label": label or "Desplazando"})

    sign = 1 if total_delta > 0 else -1
    abs_delta = abs(total_delta)
    steps_n = max(1, int(steps))
    if abs_delta >= 120:
        notches = max(1, abs_delta // 120)
        rem = abs_delta - (notches * 120)
        bursts = min(steps_n, notches)
        per_burst, extra = divmod(notches, bursts)
        chunks = [sign * ((per_burst + (1 if i < extra else 0)) * 120) for i in range(bursts)]
        if rem:
            chunks[-1] += sign * rem
    else:
        chunks = [total_delta]

    flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    delay_s = max(0.0, float(step_delay_s))
    sent_total = 0
    for idx, notch_delta in enumerate(chunks):
        mouse_data = int(notch_delta) & 0xFFFFFFFF
        inp = _INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, mouse_data, flag, 0, 0)),
        )
        sent_total += int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))
        if delay_s > 0.0 and idx < len(chunks) - 1:
            time.sleep(delay_s)

    return {
        "ok": sent_total > 0,
        "sent": sent_total,
        "steps": len(chunks),
        "delta": total_delta,
        "x": ax,
        "y": ay,
        "horizontal": bool(horizontal),
    }


def perform_drag_drop(
    sx: int,
    sy: int,
    ex: int,
    ey: int,
    *,
    event_bus: Any = None,
    label: str = "",
    steps: int = 16,
    duration_s: float = 0.24,
) -> tuple[int, int]:
    """Performs a reliable Win32 SendInput left-button drag-and-drop with settle delays and guaranteed release."""
    sx_i, sy_i, ex_i, ey_i = int(sx), int(sy), int(ex), int(ey)
    if os.name != "nt":
        return ex_i, ey_i
    user32 = ctypes.windll.user32
    smooth_move_cursor(
        sx_i,
        sy_i,
        event_bus=event_bus,
        label=label or "Arrastrar",
        steps=8,
        duration_s=0.075,
    )
    if event_bus is not None:
        event_bus.publish("agent.cursor", {"state": "click", "x": sx_i, "y": sy_i, "label": label or "Arrastrar"})

    down_inp = _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, 0)),
    )
    up_inp = _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, 0)),
    )
    user32.SendInput(1, ctypes.byref(down_inp), ctypes.sizeof(_INPUT))
    time.sleep(0.06)
    try:
        steps_n = max(2, int(steps))
        delay = max(0.004, float(duration_s) / steps_n)
        for i in range(1, steps_n + 1):
            t = i / steps_n
            ease = 3.0 * (t**2) - 2.0 * (t**3)
            cx = int(round(sx_i + (ex_i - sx_i) * ease))
            cy = int(round(sy_i + (ey_i - sy_i) * ease))
            user32.SetCursorPos(cx, cy)
            if event_bus is not None and (i == 1 or i % 2 == 0 or i == steps_n):
                event_bus.publish("agent.cursor", {"state": "move", "x": cx, "y": cy, "label": label or "Arrastrando"})
            time.sleep(delay)
        time.sleep(0.05)
    finally:
        user32.SendInput(1, ctypes.byref(up_inp), ctypes.sizeof(_INPUT))

    after_pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(after_pt)):
        return int(after_pt.x), int(after_pt.y)
    return ex_i, ey_i


def _enum_visible_windows() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    user32 = ctypes.windll.user32
    wins: list[dict[str, Any]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd: int, _lp: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            ln = user32.GetWindowTextLengthW(hwnd)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                title = buf.value.strip()
                if title and title not in ("Program Manager",):
                    wins.append({"hwnd": int(hwnd), "title": title})
        return True

    user32.EnumWindows(_cb, 0)
    return wins


enum_visible_windows = _enum_visible_windows
_DEFAULT_ENUM_VISIBLE_WINDOWS = _enum_visible_windows

_IGNORED_INTERACTIVE_WINDOW_MARKERS: tuple[str, ...] = (
    "nova v",
    "nova — orbe",
    "nova — indicador",
    "nova — cursor",
    "jarvis v",
    "jarvis — orbe",
    "jarvis — indicador",
    "jarvis — cursor",
    "program manager",
    "windows input experience",
    "microsoft text input application",
)

_WINDOW_PROCESS_HINTS: dict[str, tuple[str, ...]] = {
    "chrome": ("google chrome", "chrome"),
    "msedge": ("microsoft edge", "edge", "msedge"),
    "firefox": ("mozilla firefox", "firefox"),
    "brave": ("brave",),
    "excel": ("microsoft excel", "excel"),
    "winword": ("microsoft word", "word", "winword"),
    "powerpnt": ("microsoft powerpoint", "powerpoint", "powerpnt"),
    "notepad": ("bloc de notas", "notepad"),
    "explorer": ("explorador", "file explorer", "explorer"),
    "systemsettings": ("configuracion", "settings", "ajustes"),
    "code": ("visual studio code", "vs code", "vscode", "code"),
    "whatsapp": ("whatsapp",),
    "discord": ("discord",),
    "spotify": ("spotify",),
    "calculatorapp": ("calculadora", "calculator", "calc"),
    "calc": ("calculadora", "calculator", "calc"),
    "taskmgr": ("administrador de tareas", "task manager", "taskmgr"),
    "windowsterminal": ("windows terminal", "terminal"),
    "powershell": ("powershell", "windows powershell"),
    "cmd": ("cmd", "command prompt", "simbolo del sistema"),
    "outlook": ("outlook",),
    "ms-teams": ("microsoft teams", "teams"),
    "msteams": ("microsoft teams", "teams"),
    "mspaint": ("paint", "mspaint"),
}

_APP_WINDOW_ALIASES: dict[str, tuple[str, ...]] = {
    "antigravity": ("antigravity",),
    "chatgpt": ("chatgpt", "openai.codex"),
    "codex": ("codex", "chatgpt", "openai.codex"),
    "openai codex": ("codex", "chatgpt", "openai.codex"),
    "opencode": ("opencode", "ai.opencode.desktop"),
    "open code": ("opencode", "ai.opencode.desktop"),
    "tiktok live studio": ("tiktok live studio", "com.tiktok.livestudio.desktop"),
    "tiktok studio": ("tiktok live studio", "com.tiktok.livestudio.desktop"),
    "vscode": ("visual studio code", "code"),
    "vs code": ("visual studio code", "code"),
    "visual studio code": ("visual studio code", "code"),
    "code": ("visual studio code", "code"),
    "chrome": ("google chrome", "chrome"),
    "google chrome": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "msedge"),
    "microsoft edge": ("microsoft edge", "msedge"),
    "msedge": ("microsoft edge", "msedge"),
    "brave": ("brave",),
    "brave browser": ("brave",),
    "firefox": ("firefox", "mozilla firefox"),
    "mozilla firefox": ("firefox", "mozilla firefox"),
    "steam": ("steam",),
    "vlc": ("vlc media player", "vlc"),
    "vlc media player": ("vlc media player", "vlc"),
    "bloc de notas": ("bloc de notas", "notepad"),
    "notepad": ("notepad", "bloc de notas"),
    "calculadora": ("calculadora", "calculator", "calc"),
    "calculator": ("calculator", "calculadora", "calc"),
    "calc": ("calculadora", "calculator", "calc"),
    "spotify": ("spotify",),
    "discord": ("discord",),
    "whatsapp": ("whatsapp",),
    "telegram": ("telegram",),
    "word": ("word", "winword"),
    "excel": ("excel",),
    "powerpoint": ("powerpoint", "powerpnt"),
    "power point": ("powerpoint", "powerpnt"),
    "outlook": ("outlook",),
    "access": ("access", "msaccess"),
    "visio": ("visio",),
    "publisher": ("publisher", "mspub"),
    "project": ("project", "winproj"),
    "onenote": ("onenote",),
    "mumuplayer": ("mumuplayer", "mumu"),
    "mumu": ("mumuplayer", "mumu"),
    "winrar": ("winrar",),
    "aimp": ("aimp",),
    "cursor": ("cursor", "anysphere.cursor"),
    "hermes": ("hermes", "com.nousresearch.hermes"),
    "microsoft teams": ("microsoft teams", "msteams"),
    "teams": ("microsoft teams", "msteams"),
    "clipchamp": ("microsoft clipchamp", "clipchamp"),
    "microsoft clipchamp": ("microsoft clipchamp", "clipchamp"),
    "microsoft store": ("microsoft store", "windowsstore"),
    "google earth": ("google earth pro", "google earth"),
    "google earth pro": ("google earth pro", "google earth"),
    "android studio": ("android studio", "studio64"),
    "nitro pro": ("nitro pro", "nitropdf"),
    "nitro": ("nitro pro", "nitropdf"),
    "flexipdf": ("flexipdf",),
    "swifdoo pdf": ("swifdoo pdf", "swifdoo"),
    "swifdoo": ("swifdoo pdf", "swifdoo"),
    "geekerhd": ("geekerhd",),
    "obsidian": ("obsidian",),
    "notion": ("notion",),
    "blender": ("blender",),
    "canva": ("canva",),
    "camara": ("cámara", "camera"),
    "cámara": ("cámara", "camera"),
    "fotos": ("fotos", "photos"),
    "reloj": ("reloj", "alarms"),
    "tiempo": ("el tiempo", "weather"),
    "el tiempo": ("el tiempo", "weather"),
    "explorador": ("explorador", "file explorer", "explorer"),
    "file explorer": ("file explorer", "explorador", "explorer"),
    "explorer": ("explorador", "file explorer", "explorer"),
    "administrador de tareas": ("administrador de tareas", "task manager", "taskmgr"),
    "task manager": ("task manager", "administrador de tareas", "taskmgr"),
    "taskmgr": ("administrador de tareas", "task manager", "taskmgr"),
    "barra de tareas": ("barra de tareas", "taskbar", "configuración"),
    "taskbar": ("taskbar", "barra de tareas", "configuración"),
    "configuracion": ("configuración", "settings"),
    "configuración": ("configuración", "settings"),
    "settings": ("settings", "configuración"),
    "ajustes": ("configuración", "settings"),
    "panel de control": ("panel de control", "control panel"),
    "control panel": ("control panel", "panel de control"),
    "monitor de recursos": ("monitor de recursos", "resource monitor"),
    "aplicaciones de inicio": ("aplicaciones de inicio", "configuración"),
    "servicios": ("servicios", "services"),
    "administrador de dispositivos": ("administrador de dispositivos", "device manager"),
    "visor de eventos": ("visor de eventos", "event viewer"),
    "informacion del sistema": ("información del sistema", "system information"),
    "información del sistema": ("información del sistema", "system information"),
    "recortes": ("recortes", "snipping tool"),
    "terminal": ("windows terminal", "terminal", "powershell"),
    "powershell": ("powershell", "windows powershell"),
    "cmd": ("símbolo del sistema", "command prompt", "cmd.exe"),
    "paint": ("paint", "mspaint"),
    "mspaint": ("paint", "mspaint"),
}

_BROWSER_OR_CHAT_TOKENS = (
    "chrome",
    "edge",
    "firefox",
    "brave",
    "whatsapp",
    "youtube",
    "messenger",
    "instagram",
    "facebook",
    "telegram",
    "twitter",
    "discord",
)

_BROWSER_TITLE_SUFFIXES = (
    " - google chrome",
    " — google chrome",
    " - microsoft edge",
    " — microsoft edge",
    " - mozilla firefox",
    " — mozilla firefox",
    " - brave",
    " — brave",
)

_DESKTOP_QUERY_LEAD_VERB_RE = re.compile(
    r"^(?:por\s+favor\s+)?(?:abre|[aá]breme|abrir|enfoca|enfocar|inicia|iniciar|ejecuta|ejecutar|lanza|lanzar|mu[eé]strame|pasa\s+a)\s+",
    flags=re.IGNORECASE,
)

_DESKTOP_QUERY_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:la\s+|una\s+|mi\s+|tu\s+)?carpeta\s+(?:d(?:el|e)\s+)?|"
    r"(?:el\s+|un\s+|mi\s+)?directorio\s+(?:d(?:el|e)\s+)?|"
    r"(?:el|la|los|las|un|una|mi|mis|tu)\s+"
    r"(?:"
    r"(?:app|aplicaci[oó]n|aplicativo|programa|software|herramienta|ventana|acceso\s+directo)\s+"
    r"(?:(?:de\s+escritorio|de\s+windows|nativ[oa]|independiente|oficial|local)\s+)*"
    r"(?:d(?:el|e)|a|llamad[oa])?\s*"
    r"|"
    r"panel\s+(?!de\s+control\b)(?:d(?:el|e)\s+)?"
    r"|"
    r"navegador\s+"
    r")?|"
    r"(?:app|aplicaci[oó]n|aplicativo|programa|software|herramienta|ventana|acceso\s+directo)\s+"
    r"(?:(?:de\s+escritorio|de\s+windows|nativ[oa]|independiente|oficial|local)\s+)*"
    r"(?:d(?:el|e)|a|llamad[oa])?\s*"
    r")",
    flags=re.IGNORECASE,
)

_DESKTOP_QUERY_SUFFIX_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:[,;:\s]+(?:por\s+favor|por\s+fa|gracias|ahora\s+mismo|de\s+inmediato|al\s+instante|r[aá]pido|ya))\s*$",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\s*\((?:ventana\s+independiente|app\s+de\s+escritorio|aplicaci[oó]n\s+de\s+escritorio|escritorio|windows|sin\s+(?:abrir\s+)?(?:google\s+)?(?:chrome|navegador)|no\s+(?:google\s+)?chrome)\)\s*$",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:[,;:\s]+(?:(?:pero|y)\s+)?(?:"
        r"sin\s+(?:abrir|usar|entrar\s+(?:a|en)|pasar\s+por|iniciar|lanzar|utilizar)\b.*|"
        r"sin\s+(?:el\s+)?(?:google\s+chrome|chrome|edge|microsoft\s+edge|firefox|brave|navegador)\b.*|"
        r"(?:y|pero)\s+no\s+(?:en\s+|dentro\s+d(?:el|e)\s+|como\s+|el\s+)?(?:navegador|google\s+chrome|chrome|edge|microsoft\s+edge|firefox|brave|web)\b.*|"
        r"no\s+(?:en|dentro\s+d(?:el|e)|mediante|por|v[ií]a)\s+(?:el\s+)?(?:navegador|google\s+chrome|chrome|edge|microsoft\s+edge|firefox|brave|web)\b.*|"
        r",\s*no\s+(?:google\s+chrome|chrome|edge|firefox|navegador)\b.*"
        r"))\s*$",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:[,;:\s]+(?:"
        r"de\s+(?:manera|forma|modo)\s+que\s+.*|"
        r"para\s+que\s+se\s+(?:ejecute|abra)\b.*|"
        r"(?:como|en)\s+(?:una\s+)?ventana\s+(?:independiente|propia|nativa|aparte|separada)(?:\s+(?:de\s+windows|nativa))?|"
        r"(?:como|en)\s+(?:una\s+)?(?:app|aplicaci[oó]n)\s+(?:de\s+escritorio|nativa|independiente)"
        r")|[\s\-—]+(?:como\s+)?(?:una\s+)?ventana\s+(?:independiente|propia|nativa))\s*$",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:[,;:\s]+(?:"
        r"(?:que\s+(?:aparece|est[aá]|se\s+encuentra|tengo|ves)\s+)?(?:en|desde|d(?:el|e))\s+(?:el\s+)?escritorio(?:\s+de\s+windows(?:\s+1[01])?)?|"
        r"(?:que\s+(?:aparece|est[aá]|se\s+encuentra|tengo|ves)\s+)?(?:desde|en|d(?:el|e))\s+(?:el\s+)?men[uú]\s+(?:de\s+)?inicio(?:\s+de\s+windows(?:\s+1[01])?)?|"
        r"(?:que\s+(?:aparece|est[aá]|se\s+encuentra|tengo|ves)\s+)?(?:(?:fijad[oa]|anclad[oa]|puest[oa]|ubicad[oa])\s+)?(?:en|de)\s+(?:la\s+)?barra\s+de\s+tareas(?:\s+de\s+windows(?:\s+1[01])?)?|"
        r"(?:que\s+(?:aparece|est[aá]|se\s+encuentra|tengo)\s+)?(?:instalad[oa]\s+)?(?:en|para)\s+windows(?:\s+1[01])?|"
        r"(?:fijad[oa]|anclad[oa]|instalad[oa])(?:\s+en\s+windows)?"
        r"))\s*$",
        flags=re.IGNORECASE,
    ),
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NON_APP_START_EXTS = (".chm", ".txt", ".url", ".rtf", ".html", ".htm")
_JUNK_APP_TOKENS = (
    "uninstall",
    "desinstalar",
    "ayuda",
    "help",
    "manual",
    "readme",
    "read me",
    "license",
    "documentation",
    "release notes",
    "website",
    "support center",
    "reset preferences",
)

_START_APPS_CACHE_TTL_S = 60.0
_START_APPS_LOCK = threading.Lock()
_START_APPS_CACHE: list[dict[str, str]] = []
_START_APPS_CACHE_TS: float = 0.0
_START_APPS_CACHE_VALID: bool = False
_WINREG_APPS_CACHE: list[dict[str, str]] = []
_WINREG_APPS_CACHE_TS: float = 0.0
_WINREG_APPS_CACHE_VALID: bool = False


def _fold_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").strip().lower())
    no_acc = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_acc).strip()


def normalize_desktop_app_query(raw: str) -> str:
    """Normalizes natural-language Spanish/English desktop app requests into a clean target name."""
    text = re.sub(r"\s+", " ", (raw or "").strip()).strip(" \t\r\n.,:;!?")
    if not text:
        return ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "«", "»"):
        text = text[1:-1].strip()

    lead_stripped = _DESKTOP_QUERY_LEAD_VERB_RE.sub("", text, count=1).strip()
    if lead_stripped:
        text = lead_stripped

    for _ in range(2):
        pref_stripped = _DESKTOP_QUERY_PREFIX_RE.sub("", text, count=1).strip(" \t\r\n.,:;!?")
        if pref_stripped and pref_stripped != text:
            text = pref_stripped
            if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "«", "»"):
                text = text[1:-1].strip()
        else:
            break

    if _fold_text(text) == "escritorio de windows":
        return "escritorio"

    for _ in range(8):
        changed = False
        for pat in _DESKTOP_QUERY_SUFFIX_PATTERNS:
            cand = pat.sub("", text).strip(" \t\r\n.,:;!?-")
            if cand and cand != text:
                text = cand
                changed = True
                break
        if not changed:
            break

    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "«", "»"):
        text = text[1:-1].strip()
    return text


def _build_app_hints(norm: str) -> list[str]:
    clean = re.sub(r"\s+", " ", (norm or "").strip().lower())
    if not clean:
        return []
    folded = _fold_text(clean)
    aliases = _APP_WINDOW_ALIASES.get(clean) or _APP_WINDOW_ALIASES.get(folded) or ()
    hints: list[str] = []
    for cand in (clean, folded, *aliases):
        c = re.sub(r"\s+", " ", (cand or "").strip().lower())
        if c and c not in hints:
            hints.append(c)
    return hints


def clear_start_apps_cache() -> None:
    """Clears the cached StartApps discovery list (primarily for deterministic tests)."""
    global _START_APPS_CACHE, _START_APPS_CACHE_TS, _START_APPS_CACHE_VALID
    global _WINREG_APPS_CACHE, _WINREG_APPS_CACHE_TS, _WINREG_APPS_CACHE_VALID
    with _START_APPS_LOCK:
        _START_APPS_CACHE = []
        _START_APPS_CACHE_TS = 0.0
        _START_APPS_CACHE_VALID = False
        _WINREG_APPS_CACHE = []
        _WINREG_APPS_CACHE_TS = 0.0
        _WINREG_APPS_CACHE_VALID = False


def _discover_uwp_apps_from_winreg() -> list[dict[str, str]]:
    """Fast (<35ms) Windows registry scan of MSIX/UWP apps with human-readable DisplayNames."""
    global _WINREG_APPS_CACHE, _WINREG_APPS_CACHE_TS, _WINREG_APPS_CACHE_VALID
    if os.name != "nt":
        return []
    now = time.monotonic()
    with _START_APPS_LOCK:
        if _WINREG_APPS_CACHE_VALID and (now - _WINREG_APPS_CACHE_TS) < _START_APPS_CACHE_TTL_S:
            return [dict(item) for item in _WINREG_APPS_CACHE]
    try:
        import winreg
    except ImportError:
        return []

    base = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    discovered: list[dict[str, str]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base) as rk:
            pkg_count = winreg.QueryInfoKey(rk)[0]
            for i in range(pkg_count):
                pkg = winreg.EnumKey(rk, i)
                parts = pkg.split("_")
                if len(parts) < 5:
                    continue
                fam = f"{parts[0]}_{parts[-1]}"
                try:
                    with winreg.OpenKey(rk, pkg) as pk:
                        disp = ""
                        try:
                            disp = str(winreg.QueryValueEx(pk, "DisplayName")[0]).strip()
                        except OSError:
                            pass
                        if not disp or disp.startswith(("ms-resource:", "@{")):
                            continue
                        sub_count = winreg.QueryInfoKey(pk)[0]
                        for j in range(sub_count):
                            sub = winreg.EnumKey(pk, j)
                            if sub in ("Applications", "SystemMetadata"):
                                continue
                            try:
                                with winreg.OpenKey(pk, sub) as sk:
                                    sdisp = disp
                                    try:
                                        sdisp = str(winreg.QueryValueEx(sk, "DisplayName")[0]).strip() or disp
                                    except OSError:
                                        pass
                                    if sdisp and not sdisp.startswith(("ms-resource:", "@{")):
                                        discovered.append({"Name": sdisp, "AppID": f"{fam}!{sub}"})
                            except OSError:
                                pass
                except OSError:
                    pass
    except OSError:
        return []

    with _START_APPS_LOCK:
        _WINREG_APPS_CACHE = [dict(item) for item in discovered]
        _WINREG_APPS_CACHE_TS = time.monotonic()
        _WINREG_APPS_CACHE_VALID = True
    return discovered


def _list_windows_start_apps(*, refresh: bool = False) -> list[dict[str, str]]:
    """Lists installed Windows Start Menu / UWP / MSIX apps via Get-StartApps with a 60s TTL cache."""
    global _START_APPS_CACHE, _START_APPS_CACHE_TS, _START_APPS_CACHE_VALID
    if os.name != "nt":
        return []
    now = time.monotonic()
    with _START_APPS_LOCK:
        if (
            not refresh
            and _START_APPS_CACHE_VALID
            and (now - _START_APPS_CACHE_TS) < _START_APPS_CACHE_TTL_S
        ):
            return [dict(item) for item in _START_APPS_CACHE]

    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []

    raw_out = (proc.stdout or "").strip().lstrip("\ufeff")
    if proc.returncode != 0 and not raw_out:
        return []
    try:
        parsed = json.loads(raw_out) if raw_out else []
    except (json.JSONDecodeError, ValueError):
        return []

    raw_items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    cleaned_items: list[dict[str, str]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        app_id = str(item.get("AppID") or item.get("app_id") or item.get("appid") or "").strip()
        if name or app_id:
            cleaned_items.append({"Name": name, "AppID": app_id})

    with _START_APPS_LOCK:
        _START_APPS_CACHE = [dict(item) for item in cleaned_items]
        _START_APPS_CACHE_TS = time.monotonic()
        _START_APPS_CACHE_VALID = True
    return cleaned_items


def _is_junk_candidate(stem_folded: str, norm_folded: str) -> bool:
    if ("jarvis" in stem_folded and "jarvis" not in norm_folded) or (
        (stem_folded == "nova" or stem_folded.startswith("nova ")) and "nova" not in norm_folded
    ):
        return True
    return any(tok in stem_folded and tok not in norm_folded for tok in _JUNK_APP_TOKENS)


def _score_candidate_text(cand_text: str, hints: list[str]) -> int:
    cand_f = _fold_text(cand_text)
    if not cand_f:
        return 0
    cand_tokens = _TOKEN_RE.findall(cand_f)
    best = 0
    for idx, hint in enumerate(hints):
        hint_f = _fold_text(hint)
        if not hint_f:
            continue
        hint_tokens = _TOKEN_RE.findall(hint_f)
        penalty = min(200, idx * 25)
        score = 0
        if cand_f == hint_f:
            score = 1000
        elif cand_f.startswith(hint_f + " ") or cand_f.startswith(hint_f + ".") or cand_f.startswith(hint_f + "-"):
            score = 850
        elif f" {hint_f} " in f" {cand_f} ":
            score = 800
        elif hint_tokens and all(tok in cand_tokens for tok in hint_tokens):
            score = 650 + len(hint_tokens) * 30 - min(100, len(cand_tokens) * 5)
        elif len(hint_f) >= 4 and cand_f.startswith(hint_f):
            score = 500
        elif len(hint_f) >= 5 and hint_f in cand_f:
            score = 350
        if score > 0:
            best = max(best, max(1, score - penalty))
    return best


def _hint_matches_title(hint: str, title_lower: str) -> int:
    """Scores how strongly a hint matches a visible desktop window title (0 = no match)."""
    h_f = _fold_text(hint)
    t_f = _fold_text(title_lower)
    if not h_f or not t_f:
        return 0
    if t_f == h_f:
        return 1000
    if len(h_f) <= 4:
        if re.search(rf"(?<![a-z0-9]){re.escape(h_f)}(?![a-z0-9])", t_f):
            return 700
        return 0
    if t_f.startswith(h_f + " ") or t_f.startswith(h_f + " -") or t_f.startswith(h_f + " —"):
        return 850
    if h_f in t_f:
        return 600
    return 0


def _find_matching_desktop_window(app_name: str, windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Finds an existing desktop window matching app_name while strictly avoiding browser/WhatsApp hijacks."""
    cleaned = normalize_desktop_app_query(app_name)
    norm = re.sub(r"\s+", " ", (cleaned or app_name or "").strip().lower())
    if not norm:
        return None
    hints = _build_app_hints(norm)
    wants_browser_or_chat = any(tok in _fold_text(norm) for tok in _BROWSER_OR_CHAT_TOKENS)

    native_matches: list[tuple[int, dict[str, Any]]] = []
    browser_matches: list[tuple[int, dict[str, Any]]] = []
    for win in windows:
        title = str(win.get("title") or "").strip()
        tl = title.lower()
        if not tl:
            continue
        if any(
            jm in tl
            for jm in (
                "nova v",
                "nova — orbe",
                "nova — indicador",
                "nova — cursor",
                "jarvis v",
                "jarvis — orbe",
                "jarvis — indicador",
                "jarvis — cursor",
            )
        ):
            continue
        best_h_score = 0
        for idx, h in enumerate(hints):
            sc = _hint_matches_title(h, tl)
            if sc > 0:
                best_h_score = max(best_h_score, max(1, sc - idx * 20))
        if best_h_score <= 0:
            continue
        is_browser_tab = ("whatsapp" in tl) or any(tl.endswith(sfx) for sfx in _BROWSER_TITLE_SUFFIXES)
        if not wants_browser_or_chat:
            if is_browser_tab:
                continue
            native_matches.append((best_h_score, win))
        else:
            if is_browser_tab:
                browser_matches.append((best_h_score, win))
            else:
                native_matches.append((best_h_score, win))

    if native_matches:
        native_matches.sort(key=lambda item: item[0], reverse=True)
        return native_matches[0][1]
    if wants_browser_or_chat and browser_matches:
        browser_matches.sort(key=lambda item: item[0], reverse=True)
        return browser_matches[0][1]
    return None


def _select_best_start_app(
    start_apps: list[dict[str, str]],
    hints: list[str],
    norm_f: str,
) -> tuple[int, str] | None:
    """Scores StartApps/UWP entries by Name and AppID and returns (score, app_id) for the best match."""
    best: tuple[int, int, str] | None = None
    for item in start_apps:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        app_id = str(item.get("AppID") or item.get("app_id") or item.get("appid") or "").strip()
        if not app_id:
            continue
        app_id_low = app_id.lower()
        if app_id_low.startswith(("http://", "https://")) or app_id_low.endswith(_NON_APP_START_EXTS):
            continue
        name_f = _fold_text(name)
        if name_f and _is_junk_candidate(name_f, norm_f):
            continue
        if "_crx_" in app_id_low and "chrome" not in norm_f:
            continue
        s_name = _score_candidate_text(name, hints)
        s_appid = _score_candidate_text(app_id, hints)
        if s_name <= 0 and s_appid <= 0:
            continue
        total = max(s_name, s_appid) + (min(s_name, s_appid) // 4)
        if s_name > 0:
            total += 25
        if "!" in app_id:
            total += 20
        if app_id_low.endswith("!app"):
            total += 5
        cand = (total, -len(app_id), app_id)
        if best is None or cand[:2] > best[:2]:
            best = cand
    if best is None:
        return None
    return (best[0], best[2])


def _resolve_installed_app_launch_target(
    app_name: str,
    *,
    start_apps_override: list[dict[str, str]] | None = None,
) -> tuple[str, str] | None:
    """Resolves a local executable, Desktop/Start Menu shortcut, or Windows StartApp (UWP/MSIX) target."""
    cleaned = normalize_desktop_app_query(app_name)
    norm = re.sub(r"\s+", " ", (cleaned or "").strip().lower())
    if not norm:
        return None
    norm_f = _fold_text(norm)
    hints = _build_app_hints(norm)

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    prog_files = os.environ.get("PROGRAMFILES", "").strip()
    prog_files_x86 = os.environ.get("PROGRAMFILES(X86)", "").strip()
    sys_root = os.environ.get("SYSTEMROOT", "").strip() or "C:\\Windows"

    def _p(base: str, *parts: str) -> str:
        return str(Path(base).joinpath(*parts)) if base else ""

    # 1) Direct known executables (<0.5 ms)
    known_exes: dict[str, tuple[str, ...]] = {
        "antigravity": (
            _p(local_app, "Programs", "Antigravity", "Antigravity.exe"),
            _p(prog_files, "Antigravity", "Antigravity.exe"),
        ),
        "chrome": (
            _p(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
            _p(prog_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
        ),
        "google chrome": (
            _p(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
            _p(prog_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
        ),
        "vscode": (
            _p(local_app, "Programs", "Microsoft VS Code", "Code.exe"),
            _p(prog_files, "Microsoft VS Code", "Code.exe"),
        ),
        "vs code": (
            _p(local_app, "Programs", "Microsoft VS Code", "Code.exe"),
            _p(prog_files, "Microsoft VS Code", "Code.exe"),
        ),
        "code": (
            _p(local_app, "Programs", "Microsoft VS Code", "Code.exe"),
            _p(prog_files, "Microsoft VS Code", "Code.exe"),
        ),
        "notepad": (_p(sys_root, "System32", "notepad.exe"),),
        "bloc de notas": (_p(sys_root, "System32", "notepad.exe"),),
        "calculadora": (_p(sys_root, "System32", "calc.exe"),),
        "calc": (_p(sys_root, "System32", "calc.exe"),),
        "edge": (
            _p(prog_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            _p(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        ),
        "microsoft edge": (
            _p(prog_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            _p(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        ),
        "msedge": (
            _p(prog_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            _p(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        ),
        "taskmgr": (_p(sys_root, "System32", "Taskmgr.exe"),),
        "administrador de tareas": (_p(sys_root, "System32", "Taskmgr.exe"),),
        "panel de control": (_p(sys_root, "System32", "control.exe"),),
        "cmd": (_p(sys_root, "System32", "cmd.exe"),),
        "powershell": (_p(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),),
        "paint": (_p(sys_root, "System32", "mspaint.exe"),),
        "mspaint": (_p(sys_root, "System32", "mspaint.exe"),),
    }
    for cand in known_exes.get(norm) or known_exes.get(norm_f) or ():
        if cand and Path(cand).is_file():
            return ("exe", cand)

    # 2) Direct non-recursive Desktop scan (USERPROFILE\Desktop and PUBLIC\Desktop) for .lnk and .exe
    best_desktop: tuple[int, int, str, str] | None = None
    for env_key in ("USERPROFILE", "PUBLIC"):
        env_val = os.environ.get(env_key, "").strip()
        if not env_val:
            continue
        desk_dir = Path(env_val) / "Desktop"
        if not desk_dir.is_dir():
            continue
        try:
            for entry in desk_dir.iterdir():
                if not entry.is_file():
                    continue
                ext = entry.suffix.lower()
                if ext not in (".lnk", ".exe"):
                    continue
                stem_f = _fold_text(entry.stem)
                if _is_junk_candidate(stem_f, norm_f):
                    continue
                sc = _score_candidate_text(entry.stem, hints)
                if sc <= 0:
                    continue
                kind = "exe" if ext == ".exe" else "lnk"
                tie = 1 if ext == ".exe" else 0
                cand_tuple = (sc, tie, kind, str(entry))
                if best_desktop is None or cand_tuple[:2] > best_desktop[:2]:
                    best_desktop = cand_tuple
        except OSError:
            continue
    if best_desktop is not None:
        return (best_desktop[2], best_desktop[3])

    # 3) Start Menu Programs scan (.lnk)
    best_start_menu: tuple[int, str] | None = None
    for env_key in ("APPDATA", "PROGRAMDATA"):
        env_val = os.environ.get(env_key, "").strip()
        if not env_val:
            continue
        sm_root = Path(env_val) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not sm_root.is_dir():
            continue
        try:
            for dirpath, _dirnames, filenames in os.walk(sm_root):
                for fname in filenames:
                    if not fname.lower().endswith(".lnk"):
                        continue
                    stem = Path(fname).stem
                    stem_f = _fold_text(stem)
                    if _is_junk_candidate(stem_f, norm_f):
                        continue
                    sc = _score_candidate_text(stem, hints)
                    if sc <= 0:
                        continue
                    full_path = str(Path(dirpath) / fname)
                    if best_start_menu is None or sc > best_start_menu[0]:
                        best_start_menu = (sc, full_path)
        except OSError:
            continue
    if best_start_menu is not None:
        return ("lnk", best_start_menu[1])

    # 4) PATH executables (.exe) & LocalAppData\Programs
    for h in hints:
        if len(h) < 3 or ("." in h and not h.endswith(".exe")):
            continue
        exe_cand = shutil.which(h)
        if exe_cand:
            exe_path = Path(exe_cand)
            if exe_path.is_file() and exe_path.suffix.lower() == ".exe":
                return ("exe", exe_cand)

    if local_app:
        titled = norm.replace(" ", "")
        for folder in (norm.title(), titled, norm):
            p = Path(local_app) / "Programs" / folder / f"{folder}.exe"
            if p.is_file():
                return ("exe", str(p))

    # 5) Windows StartApps / UWP / MSIX discovery (override -> cached StartApps -> fast winreg -> Get-StartApps)
    if start_apps_override is not None:
        best_override = _select_best_start_app(list(start_apps_override), hints, norm_f)
        return ("appx", best_override[1]) if best_override is not None else None

    if _START_APPS_CACHE_VALID:
        best_cached = _select_best_start_app(_list_windows_start_apps(), hints, norm_f)
        if best_cached is not None:
            return ("appx", best_cached[1])

    winreg_apps = _discover_uwp_apps_from_winreg()
    if winreg_apps:
        best_reg = _select_best_start_app(winreg_apps, hints, norm_f)
        if best_reg is not None and best_reg[0] >= 650:
            return ("appx", best_reg[1])

    start_apps = _list_windows_start_apps()
    best_ps = _select_best_start_app(start_apps, hints, norm_f)
    if best_ps is not None:
        return ("appx", best_ps[1])
    return None


def is_installed_desktop_app(
    app_name: str,
    *,
    start_apps_override: list[dict[str, str]] | None = None,
) -> bool:
    """Returns True if app_name resolves to an installed local executable, shortcut, or StartApps UWP/MSIX app."""
    cleaned = normalize_desktop_app_query(app_name)
    if not cleaned:
        return False
    return _resolve_installed_app_launch_target(cleaned, start_apps_override=start_apps_override) is not None


def _focus_hwnd_win32(hwnd: int) -> bool:
    """
    Focuses a Win32 HWND cleanly without triggering the Alt-menu trap (`VK_MENU`):
    1) Restore if minimized (`SW_RESTORE`).
    2) Direct `SetForegroundWindow(hwnd)` (+ `BringWindowToTop` if available), checking `GetForegroundWindow()`.
    3) If still not foreground, briefly `AttachThreadInput` around `SetForegroundWindow` (always detaching in `finally`).
    4) ONLY if focus STILL failed, fall back to a brief `VK_MENU` unlock pulse around `SetForegroundWindow`.
    """
    target_hwnd = int(hwnd)
    if os.name != "nt" or target_hwnd <= 0:
        return False
    try:
        user32 = ctypes.windll.user32
        is_iconic_fn = getattr(user32, "IsIconic", None)
        show_win_fn = getattr(user32, "ShowWindow", None)
        if callable(is_iconic_fn) and callable(show_win_fn):
            try:
                if is_iconic_fn(target_hwnd):
                    show_win_fn(target_hwnd, SW_RESTORE)
            except Exception:
                pass

        bring_top_fn = getattr(user32, "BringWindowToTop", None)
        get_fg_fn = getattr(user32, "GetForegroundWindow", None)

        def _try_direct_focus() -> bool:
            ok_set = bool(user32.SetForegroundWindow(target_hwnd))
            if callable(bring_top_fn):
                try:
                    bring_top_fn(target_hwnd)
                except Exception:
                    pass
            if callable(get_fg_fn):
                try:
                    return int(get_fg_fn() or 0) == target_hwnd
                except Exception:
                    return ok_set
            return ok_set

        if _try_direct_focus():
            return True

        attach_fn = getattr(user32, "AttachThreadInput", None)
        get_tid_fn = getattr(user32, "GetWindowThreadProcessId", None)
        if callable(attach_fn) and callable(get_tid_fn):
            cur_tid = 0
            try:
                k32 = getattr(ctypes.windll, "kernel32", None)
                get_cur_tid = getattr(k32, "GetCurrentThreadId", None) if k32 is not None else None
                if callable(get_cur_tid):
                    cur_tid = int(get_cur_tid() or 0)
            except Exception:
                cur_tid = 0
            if cur_tid <= 0:
                try:
                    cur_tid = int(threading.get_native_id())
                except Exception:
                    cur_tid = 1

            fg_hwnd = 0
            if callable(get_fg_fn):
                try:
                    fg_hwnd = int(get_fg_fn() or 0)
                except Exception:
                    fg_hwnd = 0

            fg_tid = 0
            target_tid = 0
            try:
                if fg_hwnd > 0:
                    fg_pid = ctypes.c_ulong(0)
                    fg_tid = int(get_tid_fn(fg_hwnd, ctypes.byref(fg_pid)) or 0)
            except Exception:
                fg_tid = 0
            try:
                tgt_pid = ctypes.c_ulong(0)
                target_tid = int(get_tid_fn(target_hwnd, ctypes.byref(tgt_pid)) or 0)
            except Exception:
                target_tid = 0

            attached_fg = False
            attached_target = False
            try:
                if fg_tid > 0 and fg_tid != cur_tid:
                    try:
                        attached_fg = bool(attach_fn(cur_tid, fg_tid, True))
                    except Exception:
                        attached_fg = False
                if target_tid > 0 and target_tid != cur_tid and target_tid != fg_tid:
                    try:
                        attached_target = bool(attach_fn(cur_tid, target_tid, True))
                    except Exception:
                        attached_target = False

                if (attached_fg or attached_target) and _try_direct_focus():
                    return True
            finally:
                if attached_target:
                    try:
                        attach_fn(cur_tid, target_tid, False)
                    except Exception:
                        pass
                if attached_fg:
                    try:
                        attach_fn(cur_tid, fg_tid, False)
                    except Exception:
                        pass

        keybd_fn = getattr(user32, "keybd_event", None)
        if callable(keybd_fn):
            keybd_fn(VK_MENU, 0, 0, 0)
            try:
                if _try_direct_focus():
                    return True
            finally:
                keybd_fn(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            if callable(get_fg_fn):
                try:
                    if int(get_fg_fn() or 0) == target_hwnd:
                        return True
                except Exception:
                    pass
        return False
    except Exception:
        return False


_DEFAULT_FOCUS_HWND_WIN32 = _focus_hwnd_win32


def _inspect_hwnd_metadata(hwnd: int) -> tuple[int, str, bool]:
    """Safely reads (pid, process_name, minimized) for a real Win32 HWND."""
    if os.name != "nt" or hwnd <= 0:
        return 0, "", False
    pid = 0
    proc_name = ""
    minimized = False
    try:
        user32 = ctypes.windll.user32
        is_iconic = getattr(user32, "IsIconic", None)
        if callable(is_iconic):
            minimized = bool(is_iconic(hwnd))
        get_tid = getattr(user32, "GetWindowThreadProcessId", None)
        if callable(get_tid):
            p_dw = wintypes.DWORD(0)
            get_tid(hwnd, ctypes.byref(p_dw))
            pid = int(p_dw.value or 0)
            if pid > 4:
                with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
                    proc_name = str(psutil.Process(pid).name() or "")
    except Exception:
        pass
    return pid, proc_name, minimized


def list_interactive_windows(limit: int = 25) -> list[dict[str, Any]]:
    """
    Lists visible interactive desktop windows (excluding internal NOVA/JARVIS overlays and OS shells),
    enriched with `hwnd`, `title`, `pid`, `process_name`, and `minimized` state.
    """
    cap = max(1, min(100, int(limit or 25)))
    raw_wins = _enum_visible_windows()
    allow_live_win32 = _enum_visible_windows is _DEFAULT_ENUM_VISIBLE_WINDOWS
    out: list[dict[str, Any]] = []
    for win in raw_wins:
        if not isinstance(win, dict):
            continue
        title = str(win.get("title") or "").strip()
        if not title:
            continue
        tl = title.lower()
        if any(marker in tl for marker in _IGNORED_INTERACTIVE_WINDOW_MARKERS):
            continue
        hwnd = int(win.get("hwnd") or 0)
        if hwnd <= 0:
            continue

        pid = int(win.get("pid") or 0)
        proc_name = str(win.get("process_name") or "").strip()
        has_min = "minimized" in win
        minimized = bool(win.get("minimized", False))

        if allow_live_win32 and (not proc_name or pid <= 0 or not has_min):
            live_pid, live_proc, live_min = _inspect_hwnd_metadata(hwnd)
            if pid <= 0:
                pid = live_pid
            if not proc_name:
                proc_name = live_proc
            if not has_min:
                minimized = live_min

        out.append(
            {
                "hwnd": hwnd,
                "title": title,
                "pid": pid,
                "process_name": proc_name,
                "minimized": minimized,
            }
        )
        if len(out) >= cap:
            break
    return out


def _score_interactive_window(
    win: dict[str, Any],
    hints: list[str],
    query_tokens: list[str],
    *,
    wants_browser_or_chat: bool,
) -> int:
    title = str(win.get("title") or "").strip()
    tl = title.lower()
    title_f = _fold_text(title)
    if not title_f:
        return 0

    proc_name = str(win.get("process_name") or "").strip().lower()
    proc_stem = proc_name[:-4] if proc_name.endswith(".exe") else proc_name
    proc_hints = _WINDOW_PROCESS_HINTS.get(proc_stem, (proc_stem,)) if proc_stem else ()

    best_title_score = 0
    for idx, h in enumerate(hints):
        penalty = min(160, idx * 20)
        s1 = _hint_matches_title(h, tl)
        s2 = _score_candidate_text(title, [h])
        sc = max(s1, s2)
        if sc > 0:
            best_title_score = max(best_title_score, max(1, sc - penalty))

    if query_tokens:
        title_toks = set(_TOKEN_RE.findall(title_f))
        overlap = sum(1 for t in query_tokens if t in title_toks)
        if overlap == len(query_tokens):
            best_title_score = max(best_title_score, 720 + overlap * 25)
        elif overlap > 0 and len(query_tokens) > 1:
            ratio_score = int(420 * (overlap / len(query_tokens)))
            if ratio_score >= 200:
                best_title_score = max(best_title_score, ratio_score)

    best_proc_score = 0
    if proc_stem and proc_stem != "applicationframehost":
        for ph in proc_hints:
            sc_p = _score_candidate_text(ph, hints)
            if sc_p > 0:
                best_proc_score = max(best_proc_score, sc_p)

    if best_title_score <= 0 and best_proc_score <= 0:
        return 0

    total = max(best_title_score, int(best_proc_score * 0.92))
    if best_title_score > 0 and best_proc_score > 0:
        total += 160

    is_browser_tab = any(tl.endswith(sfx) for sfx in _BROWSER_TITLE_SUFFIXES)
    if is_browser_tab and not wants_browser_or_chat:
        total = max(1, total - 220)
    elif not is_browser_tab and not wants_browser_or_chat:
        total += 40
    return total


def focus_window_by_query(query: str) -> dict[str, Any]:
    """
    Fuzzy-matches ANY visible desktop application window using folded tokens + process-name hints,
    restores minimized windows (`SW_RESTORE`), and brings the best window cleanly to the foreground.
    """
    raw_q = re.sub(r"\s+", " ", (query or "").strip())
    if not raw_q:
        return {"ok": False, "found": False, "query": "", "error": "Consulta de ventana vacía."}

    cleaned = normalize_desktop_app_query(raw_q) or raw_q
    norm = re.sub(r"\s+", " ", cleaned.strip().lower())
    folded_q = _fold_text(norm)
    hints = _build_app_hints(norm)
    if _fold_text(raw_q) and _fold_text(raw_q) not in {_fold_text(h) for h in hints}:
        hints.append(_fold_text(raw_q))
    query_tokens = [tok for tok in _TOKEN_RE.findall(folded_q) if len(tok) >= 2]
    wants_browser_or_chat = any(tok in folded_q for tok in _BROWSER_OR_CHAT_TOKENS)

    windows = list_interactive_windows(limit=60)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, win in enumerate(windows):
        score = _score_interactive_window(
            win,
            hints,
            query_tokens,
            wants_browser_or_chat=wants_browser_or_chat,
        )
        if score > 0:
            scored.append((score, -idx, win))

    if not scored:
        return {
            "ok": False,
            "found": False,
            "query": raw_q,
            "error": f"No se encontró ninguna ventana interactiva que coincida con '{raw_q}'.",
            "available_count": len(windows),
        }

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    best_score, _neg_idx, best = scored[0]
    hwnd = int(best["hwnd"])
    was_minimized = bool(best.get("minimized", False))

    if was_minimized and os.name == "nt" and _focus_hwnd_win32 is _DEFAULT_FOCUS_HWND_WIN32:
        try:
            user32 = ctypes.windll.user32
            show_win = getattr(user32, "ShowWindow", None)
            if callable(show_win):
                show_win(hwnd, SW_RESTORE)
        except Exception:
            pass

    focused = bool(_focus_hwnd_win32(hwnd))
    return {
        "ok": focused,
        "found": True,
        "query": raw_q,
        "window": str(best.get("title") or ""),
        "hwnd": hwnd,
        "pid": int(best.get("pid") or 0),
        "process_name": str(best.get("process_name") or ""),
        "was_minimized": was_minimized,
        "restored": bool(was_minimized and focused),
        "score": best_score,
    }


def _hwnd_belongs_to_protected_process(hwnd: int) -> str | None:
    if os.name != "nt" or hwnd <= 0:
        return None
    try:
        from jarvis.tools.system_control import CORE_PROTECTED_PROCESSES

        user32 = ctypes.windll.user32
        p_dw = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p_dw))
        pid = int(p_dw.value)
        if pid <= 4 or pid in (os.getpid(), os.getppid()):
            return f"pid:{pid}"
        pname = psutil.Process(pid).name().lower()
        if pname in CORE_PROTECTED_PROCESSES:
            return pname
    except Exception:
        pass
    return None


_KNOWN_USER_FOLDERS: dict[str, tuple[str, str]] = {
    "descargas": ("Descargas", "Downloads"),
    "descarga": ("Descargas", "Downloads"),
    "downloads": ("Descargas", "Downloads"),
    "documentos": ("Documentos", "Documents"),
    "documento": ("Documentos", "Documents"),
    "documents": ("Documentos", "Documents"),
    "escritorio": ("Escritorio", "Desktop"),
    "desktop": ("Escritorio", "Desktop"),
    "imagenes": ("Imágenes", "Pictures"),
    "imágenes": ("Imágenes", "Pictures"),
    "pictures": ("Imágenes", "Pictures"),
    "musica": ("Música", "Music"),
    "música": ("Música", "Music"),
    "music": ("Música", "Music"),
    "videos": ("Videos", "Videos"),
    "vídeos": ("Videos", "Videos"),
}


def _open_or_focus_known_folder(
    norm_key: str,
    wins: list[dict[str, Any]],
    *,
    dry_run: bool,
    has_override: bool,
) -> dict[str, Any] | None:
    if norm_key not in _KNOWN_USER_FOLDERS:
        return None
    label_es, sub_en = _KNOWN_USER_FOLDERS[norm_key]
    home = Path.home()
    folder_path = (home / sub_en) if (home / sub_en).exists() else ((home / label_es) if (home / label_es).exists() else (home / sub_en))
    match_folder = _find_matching_desktop_window(label_es, wins) or _find_matching_desktop_window(sub_en, wins)
    if match_folder is not None:
        hwnd = int(match_folder.get("hwnd") or 0)
        if not dry_run and hwnd:
            _focus_hwnd_win32(hwnd)
        return {
            "ok": True,
            "mode": "focused_existing_folder",
            "app": label_es,
            "folder_path": str(folder_path),
            "window": str(match_folder.get("title") or label_es),
            "hwnd": hwnd,
            "dry_run": dry_run,
        }
    if not dry_run and os.name == "nt" and not has_override:
        subprocess.Popen(["explorer.exe", str(folder_path)], shell=False)
    return {
        "ok": True,
        "mode": "opened_folder",
        "app": label_es,
        "folder_path": str(folder_path),
        "window": label_es,
        "dry_run": dry_run,
    }


def register_advanced_windows_tools(
    registry: InMemoryToolRegistry,
    *,
    workspace_root: Any,
    event_bus: Any = None,
) -> None:
    def keyboard_mouse_action(args: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            raise RuntimeError("Control Win32 de teclado y ratón solo disponible en Windows.")
        action = str(args.get("action") or "move").strip().lower()
        x = args.get("x")
        y = args.get("y")
        text = str(args.get("text") or "")
        scroll_delta = int(args.get("scroll_delta") or -360)
        label = str(args.get("label") or action)

        user32 = ctypes.windll.user32
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        tx = int(x) if x is not None else pt.x
        ty = int(y) if y is not None else pt.y
        extra_result: dict[str, Any] | None = None

        try:
            if action == "move":
                smooth_move_cursor(tx, ty, event_bus=event_bus, label=label)
            elif action in ("click", "double_click", "right_click"):
                perform_click_at(tx, ty, action=action, event_bus=event_bus, label=label)
            elif action == "scroll":
                send_mouse_wheel(
                    scroll_delta,
                    x=tx if x is not None else None,
                    y=ty if y is not None else None,
                    event_bus=event_bus,
                    label=label or "Desplazando",
                )
            elif action == "type_text":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.05)
                if text:
                    _send_unicode_text(text)
            elif action == "clear_and_type":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.05)
                clear_first = True if args.get("clear_first") is None else bool(args.get("clear_first"))
                extra_result = send_clear_and_type(text, clear_first=clear_first)
            elif action == "select_dropdown":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.06)
                press_enter = True if args.get("press_enter") is None else bool(args.get("press_enter"))
                extra_result = select_dropdown_option(text, press_enter=press_enter)
            elif action == "hotkey":
                if text and not send_vk_combo(text):
                    safe = text.replace("'", "''")
                    try:
                        subprocess.run(
                            [
                                "powershell",
                                "-NoProfile",
                                "-Command",
                                f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $w=New-Object -ComObject WScript.Shell; $w.SendKeys('{safe}')",
                            ],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=5,
                            creationflags=CREATE_NO_WINDOW,
                        )
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            else:
                raise ValueError(f"Acción de teclado/ratón no válida: {action}")
        finally:
            if event_bus is not None:
                event_bus.publish("agent.cursor", {"state": "idle", "x": tx, "y": ty, "label": ""})

        after_pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(after_pt))
        res_out: dict[str, Any] = {
            "action": action,
            "target_xy": [tx, ty],
            "actual_xy": [after_pt.x, after_pt.y],
            "text_len": len(text),
        }
        if extra_result is not None:
            res_out["details"] = extra_result
            res_out["ok"] = bool(extra_result.get("ok", True))
        return res_out

    def verify_km(args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "actual_xy" in out
        return VerificationResult(
            verified=ok,
            strategy="win32_cursor_readback",
            evidence={"action": (out or {}).get("action"), "actual_xy": (out or {}).get("actual_xy")},
        )

    def manage_window(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list").strip().lower()
        hint = str(args.get("window_hint") or "").strip().lower()
        wins = _enum_visible_windows()
        if action == "list":
            return {"count": len(wins), "windows": wins[:30]}
        if action == "list_interactive":
            lim = max(1, min(100, int(args.get("limit") or 25)))
            iwins = list_interactive_windows(limit=lim)
            return {"ok": True, "count": len(iwins), "windows": iwins}
        if action == "focus_fuzzy":
            return focus_window_by_query(str(args.get("window_hint") or args.get("query") or "").strip())

        if os.name != "nt":
            return {"ok": False, "found": False, "error": "Gestión Win32 de ventanas solo disponible en Windows."}

        match = next((w for w in wins if hint and hint in w["title"].lower()), None)
        if not match and action == "focus" and hint:
            return focus_window_by_query(str(args.get("window_hint") or "").strip())
        if not match:
            return {"ok": False, "found": False, "error": f"No se encontró ventana que coincida con '{hint}'."}

        hwnd = int(match["hwnd"])
        user32 = ctypes.windll.user32
        before_rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(before_rect))
        before_state = {
            "minimized": bool(user32.IsIconic(hwnd)),
            "maximized": bool(user32.IsZoomed(hwnd)),
            "rect": [before_rect.left, before_rect.top, before_rect.right - before_rect.left, before_rect.bottom - before_rect.top],
        }

        if action == "focus":
            _focus_hwnd_win32(hwnd)
        elif action == "minimize":
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        elif action == "maximize":
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
        elif action == "restore":
            user32.ShowWindow(hwnd, SW_RESTORE)
        elif action == "move":
            x = before_rect.left if args.get("x") is None else int(args["x"])
            y = before_rect.top if args.get("y") is None else int(args["y"])
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetWindowPos(hwnd, 0, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER)
        elif action == "resize":
            w = max(200, (before_rect.right - before_rect.left) if args.get("width") is None else int(args["width"]))
            h = max(150, (before_rect.bottom - before_rect.top) if args.get("height") is None else int(args["height"]))
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.SetWindowPos(hwnd, 0, 0, 0, w, h, SWP_NOMOVE | SWP_NOZORDER)
        elif action == "close":
            tl = match["title"].lower()
            prot_proc = _hwnd_belongs_to_protected_process(hwnd)
            if any(p in tl for p in ("program manager", "windows input experience")) or prot_proc is not None:
                return {
                    "ok": False,
                    "blocked": True,
                    "error": f"Ventana crítica del sistema protegida contra cierre: '{match['title']}'.",
                }
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        else:
            raise ValueError(f"Acción de ventana desconocida: {action}")

        after_rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(after_rect))
        after_state = {
            "minimized": bool(user32.IsIconic(hwnd)),
            "maximized": bool(user32.IsZoomed(hwnd)),
            "rect": [after_rect.left, after_rect.top, after_rect.right - after_rect.left, after_rect.bottom - after_rect.top],
        }
        return {
            "ok": True,
            "found": True,
            "action": action,
            "window": match["title"],
            "hwnd": hwnd,
            "before_state": before_state,
            "after_state": after_state,
        }

    def verify_window(_args: dict[str, Any], out: Any) -> VerificationResult:
        if isinstance(out, dict) and "windows" in out:
            return VerificationResult(verified=True, strategy="win32_enum_windows", evidence={"count": out["count"]})
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="win32_hwnd_action", evidence={"window": (out or {}).get("window")})

    def open_or_focus_app(args: dict[str, Any]) -> dict[str, Any]:
        raw_req = str(
            args.get("app_name") or args.get("app") or args.get("query") or args.get("name") or ""
        ).strip()
        if not raw_req:
            raise ValueError("Debes indicar el nombre de la aplicación o carpeta a abrir o enfocar.")
        app_name = normalize_desktop_app_query(raw_req) or raw_req
        dry_run = bool(args.get("dry_run", False))
        win_override = args.get("windows_override")
        wins = list(win_override) if isinstance(win_override, list) else _enum_visible_windows()
        raw_start_apps = args.get("start_apps_override")
        start_apps_override = list(raw_start_apps) if isinstance(raw_start_apps, list) else None

        folder_res = _open_or_focus_known_folder(
            app_name.lower(),
            wins,
            dry_run=dry_run,
            has_override=win_override is not None,
        )
        if folder_res is not None:
            return folder_res

        match = _find_matching_desktop_window(app_name, wins)
        if match is not None:
            hwnd = int(match.get("hwnd") or 0)
            if not dry_run and hwnd:
                _focus_hwnd_win32(hwnd)
            return {
                "ok": True,
                "mode": "focused_existing_window",
                "app": app_name,
                "window": str(match.get("title") or app_name),
                "hwnd": hwnd,
                "dry_run": dry_run,
            }

        from jarvis.tools.system_control import launch_system_panel, resolve_system_panel

        if resolve_system_panel(app_name) is not None:
            panel_res = launch_system_panel(app_name, dry_run=dry_run)
            if panel_res.get("ok"):
                return {
                    "ok": True,
                    "mode": "launched_system_panel",
                    "app": str(panel_res.get("label") or app_name),
                    "panel": panel_res.get("panel"),
                    "target": panel_res.get("target"),
                    "dry_run": dry_run,
                }

        if win_override is None or start_apps_override is not None:
            target = _resolve_installed_app_launch_target(
                app_name,
                start_apps_override=start_apps_override,
            )
        else:
            target = None
        if target is not None:
            kind, path = target
            if kind == "appx":
                if not dry_run and os.name == "nt":
                    try:
                        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{path}"], shell=False)
                    except OSError as exc:
                        return {
                            "ok": False,
                            "found": True,
                            "app": app_name,
                            "error": f"No se pudo iniciar '{app_name}': {type(exc).__name__}",
                        }
                return {
                    "ok": True,
                    "mode": "launched_uwp_app",
                    "app": app_name,
                    "target_kind": "appx",
                    "app_id": path,
                    "executable": f"shell:AppsFolder\\{path}",
                    "dry_run": dry_run,
                }
            is_chrome_target = (
                (kind == "exe" and Path(path).name.lower() == "chrome.exe")
                or (kind == "lnk" and "google chrome" in Path(path).stem.lower())
            )
            if is_chrome_target:
                from jarvis.tools.browser import CHROME_EXE, get_last_used_chrome_profile

                chrome_exec = path if kind == "exe" else (str(CHROME_EXE) if CHROME_EXE.exists() else "")
                try:
                    prof = get_last_used_chrome_profile()
                except Exception:
                    prof = None
                if chrome_exec and prof and prof[0]:
                    prof_dir, prof_label = prof
                    if not dry_run and os.name == "nt":
                        try:
                            subprocess.Popen([chrome_exec, f"--profile-directory={prof_dir}"], shell=False)
                        except OSError as exc:
                            return {
                                "ok": False,
                                "found": True,
                                "app": app_name,
                                "error": f"No se pudo iniciar '{app_name}': {type(exc).__name__}",
                            }
                    return {
                        "ok": True,
                        "mode": "launched_application",
                        "app": app_name,
                        "target_kind": kind,
                        "executable": chrome_exec,
                        "profile_directory": prof_dir,
                        "profile_label": prof_label,
                        "dry_run": dry_run,
                    }
            if not dry_run and os.name == "nt":
                try:
                    if kind == "lnk":
                        os.startfile(path)
                    else:
                        subprocess.Popen([path], shell=False)
                except OSError as exc:
                    return {
                        "ok": False,
                        "found": True,
                        "app": app_name,
                        "error": f"No se pudo iniciar '{app_name}': {type(exc).__name__}",
                    }
            return {
                "ok": True,
                "mode": "launched_application",
                "app": app_name,
                "target_kind": kind,
                "executable": path,
                "dry_run": dry_run,
            }
        return {
            "ok": False,
            "found": False,
            "app": app_name,
            "error": f"No se encontró ventana abierta ni aplicación instalada para '{app_name}'.",
        }

    def verify_open_or_focus_app(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="app_focused_or_launched",
            evidence={"mode": (out or {}).get("mode"), "app": (out or {}).get("app"), "window": (out or {}).get("window")},
        )

    def run_approved_shell(args: dict[str, Any]) -> dict[str, Any]:
        cmd_text = str(args.get("command") or "").strip()
        interp = str(args.get("interpreter") or "powershell").strip().lower()
        if interp not in ("powershell", "cmd"):
            interp = "powershell"
        try:
            raw_t = float(args.get("timeout_s") or 12.0)
            timeout_s = min(30.0, max(2.0, raw_t)) if math.isfinite(raw_t) else 12.0
        except (TypeError, ValueError):
            timeout_s = 12.0
        if not cmd_text:
            raise ValueError("El comando no puede estar vacío.")

        if interp == "cmd":
            exe_args = ["cmd", "/c", cmd_text]
        else:
            ps_cmd = f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {cmd_text}"
            exe_args = ["powershell", "-NoProfile", "-Command", ps_cmd]
        try:
            p = subprocess.run(
                exe_args,
                cwd=str(workspace_root),
                shell=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            return {
                "interpreter": interp,
                "exit_code": p.returncode,
                "stdout": (p.stdout or "")[-4000:],
                "stderr": (p.stderr or "")[-2000:],
            }
        except subprocess.TimeoutExpired as exc:
            out_s = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else "")
            err_s = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else "")
            return {
                "ok": False,
                "timeout": True,
                "interpreter": interp,
                "exit_code": -1,
                "stdout": out_s[-4000:],
                "stderr": (err_s or f"Tiempo de espera agotado ({timeout_s:.1f}s).")[-2000:],
            }
        except OSError as exc:
            return {
                "ok": False,
                "interpreter": interp,
                "exit_code": -1,
                "stdout": "",
                "stderr": f"Error lanzando intérprete '{interp}': {type(exc).__name__}",
            }

    def verify_shell(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "exit_code" in out and not bool(out.get("timeout"))
        return VerificationResult(
            verified=ok,
            strategy="subprocess_exit_code",
            evidence={"exit_code": (out or {}).get("exit_code"), "timeout": (out or {}).get("timeout", False)},
        )

    def diagnose_system_errors(_args: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "errors": [], "recommendations": []}
        ps = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$errs = Get-WinEvent -FilterHashtable @{LogName='System','Application'; Level=2} "
            "-MaxEvents 6 -ErrorAction SilentlyContinue | "
            "Select-Object TimeCreated, ProviderName, Id, Message; "
            "$errs | ConvertTo-Json -Depth 3"
        )
        try:
            p = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "timeout": True,
                "recent_errors_count": 0,
                "events": [],
                "recommendations": ["El Visor de Eventos de Windows excedió el tiempo límite; reintenta cuando baje la carga de disco."],
                "error": "Timeout consultando Get-WinEvent.",
            }
        except OSError as exc:
            return {
                "ok": False,
                "recent_errors_count": 0,
                "events": [],
                "recommendations": [],
                "error": f"No se pudo consultar el Visor de Eventos: {type(exc).__name__}",
            }

        raw_events: list[Any] = []
        try:
            parsed = json.loads(p.stdout or "[]")
            raw_events = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
        except Exception:
            pass

        events = [
            {
                "provider": str(e.get("ProviderName") or ""),
                "id": e.get("Id"),
                "summary": str(e.get("Message") or "")[:220],
            }
            for e in raw_events
            if isinstance(e, dict)
        ]
        recs = []
        if events:
            recs.append("Revisar los controladores o servicios de los proveedores con eventos recientes Nivel 2.")
        else:
            recs.append("No se detectaron errores críticos recientes en el Visor de Eventos.")
        return {"ok": True, "recent_errors_count": len(events), "events": events, "recommendations": recs}

    def verify_diag(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="windows_event_log", evidence={"errors": (out or {}).get("recent_errors_count", 0)})

    def list_interactive_windows_handler(args: dict[str, Any]) -> dict[str, Any]:
        lim = max(1, min(100, int(args.get("limit") or 25)))
        wins = list_interactive_windows(limit=lim)
        return {"ok": True, "count": len(wins), "windows": wins}

    def focus_window_query_handler(args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or args.get("window_hint") or args.get("app_name") or "").strip()
        return focus_window_by_query(q)

    def verify_focus_window_query(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="win32_hwnd_action",
            evidence={"window": (out or {}).get("window"), "hwnd": (out or {}).get("hwnd")},
        )

    registry.register(
        ToolSpec(
            name="keyboard_mouse_action",
            description="Control real de teclado y ratón (move, click, double_click, right_click, scroll, type_text, clear_and_type, select_dropdown, hotkey) con escala DPI.",
            risk_level=RiskLevel.R1,
            side_effects=["gui_input"],
            verification_strategy="win32_cursor_readback",
            parameters_schema={"action": "string", "x": "integer", "y": "integer", "text": "string"},
        ),
        keyboard_mouse_action,
        verify_km,
    )
    registry.register(
        ToolSpec(
            name="manage_window",
            description="Lista, enfoca, minimiza, maximiza, restaura, mueve, redimensiona o cierra ventanas de Windows por título verificando estado previo y posterior.",
            risk_level=RiskLevel.R1,
            side_effects=["window_focus"],
            reversible=True,
            verification_strategy="win32_hwnd_action",
            parameters_schema={"action": "string", "window_hint": "string", "x": "integer", "y": "integer", "width": "integer", "height": "integer"},
        ),
        manage_window,
        verify_window,
    )
    registry.register(
        ToolSpec(
            name="list_interactive_windows",
            description="Lista las ventanas interactivas visibles del escritorio de Windows con proceso y estado minimizado.",
            risk_level=RiskLevel.R0,
            verification_strategy="win32_enum_windows",
            parameters_schema={"limit": "integer"},
        ),
        list_interactive_windows_handler,
        verify_window,
    )
    registry.register(
        ToolSpec(
            name="focus_window_by_query",
            description="Enfoca y restaura cualquier ventana de escritorio de Windows mediante búsqueda difusa por título o proceso.",
            risk_level=RiskLevel.R1,
            side_effects=["window_focus"],
            reversible=True,
            verification_strategy="win32_hwnd_action",
            parameters_schema={"query": "string"},
        ),
        focus_window_query_handler,
        verify_focus_window_query,
    )
    registry.register(
        ToolSpec(
            name="run_approved_shell",
            description="Ejecuta comandos autorizados de PowerShell o CMD dentro del espacio permitido devolviendo código de salida real.",
            risk_level=RiskLevel.R2,
            side_effects=["shell_execution"],
            verification_strategy="subprocess_exit_code",
            parameters_schema={"command": "string", "interpreter": "string"},
        ),
        run_approved_shell,
        verify_shell,
    )
    registry.register(
        ToolSpec(
            name="open_or_focus_app",
            description="Abre o enfoca cualquier aplicación o ventana local de Windows (ej. 'Antigravity', 'ChatGPT', 'Codex', 'Chrome', 'VS Code', 'Spotify', 'Calculadora') sin confundirla con pestañas del navegador ni chats.",
            risk_level=RiskLevel.R1,
            side_effects=["window_focus_or_app_launch"],
            reversible=True,
            verification_strategy="app_focused_or_launched",
            parameters_schema={"app_name": "string", "query": "string", "dry_run": "boolean"},
        ),
        open_or_focus_app,
        verify_open_or_focus_app,
    )
    registry.register(
        ToolSpec(
            name="diagnose_system_errors",
            description="Inspecciona errores críticos recientes del Visor de Eventos de Windows y propone soluciones.",
            risk_level=RiskLevel.R0,
            verification_strategy="windows_event_log",
        ),
        diagnose_system_errors,
        verify_diag,
    )
