from __future__ import annotations

import ast
import contextlib
import contextvars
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
from collections.abc import Callable
from ctypes import wintypes
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import psutil

from jarvis.core.action_latency import mark_action
from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.human_takeover import visual_interrupts
from jarvis.tools.registry import InMemoryToolRegistry

_INPUT_GUARDS = contextvars.ContextVar("nova_input_guards", default=())


@contextlib.contextmanager
def input_guard(check):
    token = _INPUT_GUARDS.set((*_INPUT_GUARDS.get(), check))
    try:
        yield
    finally:
        _INPUT_GUARDS.reset(token)


def _check_dispatch(kind, detail):
    for guard in _INPUT_GUARDS.get():
        guard(kind, detail)


_VISUAL_INPUT_CANCEL = contextvars.ContextVar("nova_visual_input_cancel", default=())
_POINTER_WATCH = contextvars.ContextVar("nova_pointer_watch", default=None)

_MOUSE_SPEED_PRESET = "fast"
_MOUSE_STEP_DELAYS: dict[str, float] = {
    "deliberate": 0.018,
    "balanced": 0.008,
    "fast": 0.002,
}


def set_mouse_speed_preset(preset: str) -> str:
    """Set the global mouse movement speed preset ('deliberate', 'balanced', 'fast')."""
    global _MOUSE_SPEED_PRESET
    norm = str(preset or "").strip().lower()
    if norm not in _MOUSE_STEP_DELAYS:
        norm = "fast"
    _MOUSE_SPEED_PRESET = norm
    return _MOUSE_SPEED_PRESET


def get_mouse_speed_preset() -> str:
    """Return the active mouse movement speed preset."""
    return _MOUSE_SPEED_PRESET


def mouse_step_delay_seconds(preset: str | None = None) -> float:
    """Return the per-step mouse delay in seconds for the given or active preset."""
    key = (
        str(preset).strip().lower()
        if preset is not None
        else _MOUSE_SPEED_PRESET
    )
    return _MOUSE_STEP_DELAYS.get(key, _MOUSE_STEP_DELAYS["fast"])


def should_prefer_keyboard_shortcut(goal: str) -> str | None:
    """Return a preferred keyboard shortcut for common browser/UI goals, else None."""
    text = str(goal or "").strip().lower()
    if not text:
        return None
    if any(
        phrase in text
        for phrase in ("busca en la página", "encuentra en el texto", "find on page", "ctrl+f")
    ):
        return "ctrl+f"
    if any(
        phrase in text
        for phrase in ("cierra pestaña", "cierra la pestaña", "close tab")
    ):
        return "ctrl+w"
    if any(
        phrase in text
        for phrase in ("barra de direcciones", "address bar")
    ):
        return "ctrl+l"
    return None


def _read_pointer_position() -> tuple[int, int] | None:
    pt = wintypes.POINT()
    read = getattr(ctypes.windll.user32, "GetCursorPos", None)
    return (int(pt.x), int(pt.y)) if read and read(ctypes.byref(pt)) else None


class PointerWatch:
    """Track only the last position owned by this operation. Never rebase on user movement."""

    def __init__(self, position: Callable[[], tuple[int, int] | None]) -> None:
        self.speech_epoch = visual_interrupts.speech_epoch
        self.position = position
        self.expected = position()
        self.taken = False

    @property
    def speech_takeover(self) -> bool:
        return self.speech_epoch is not visual_interrupts.speech_epoch

    def check_buttons(self, state: Callable[[int], int] | None) -> bool:
        # Only sample buttons outside our own held gesture (drag, stroke, or click).
        if state and any(int(state(vk)) & 0x8000 for vk in (VK_LBUTTON, VK_RBUTTON, VK_MBUTTON)):
            self.taken = True
        return self.taken

    def check(self) -> bool:
        if self.speech_takeover:
            self.taken = True
        if self.taken:
            return True
        current = self.position()
        if self.expected is None:
            self.expected = current
        else:
            # Allow small rounding errors on mixed-DPI monitors.
            self.taken = current is None or math.dist(current, self.expected) > 8
        return self.taken


@contextlib.contextmanager
def visual_input_cancel_scope(check, *, pointer: PointerWatch | None = None):
    """Nested input primitives must preserve the calling operation's cancellation."""
    epoch = visual_interrupts.epoch
    checks = _VISUAL_INPUT_CANCEL.get()
    token = _VISUAL_INPUT_CANCEL.set((*checks, lambda: epoch is not visual_interrupts.epoch or check()))
    pointer_token = _POINTER_WATCH.set(pointer) if pointer is not None else None
    try:
        yield
    finally:
        if pointer_token is not None:
            _POINTER_WATCH.reset(pointer_token)
        _VISUAL_INPUT_CANCEL.reset(token)


def visual_input_cancelled(*, button_state: Callable[[int], int] | None = None) -> bool:
    from jarvis.core.desktop_turn import stale_turn

    if stale_turn() or visual_interrupts.stop.is_set() or visual_interrupts.pause.is_set():
        return True
    try:
        pointer = _POINTER_WATCH.get()
        if any(check() for check in _VISUAL_INPUT_CANCEL.get()):
            return True
        return bool(pointer and (pointer.check_buttons(button_state) or pointer.check()))
    except Exception:
        return True


def _record_pointer_move(x: int, y: int) -> None:
    watch = _POINTER_WATCH.get()
    if watch is not None:
        watch.expected = (x, y)


def _retire_pointer() -> None:
    watch = _POINTER_WATCH.get()
    if watch is not None:
        watch.taken = True


def _move_owned_pointer(user32: Any, x: int, y: int) -> None:
    if user32.SetCursorPos(x, y) == 0:
        _retire_pointer()
    else:
        _record_pointer_move(x, y)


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
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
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
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_SHIFT = 0x10
VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_OEM_COMMA = 0xBC
VK_OEM_PERIOD = 0xBE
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

        # A click/drag releases its own DOWN in finally. After yielding the
        # remaining physical press belongs to the user. Do not complete it for them.
        watch = _POINTER_WATCH.get()
        yielded = watch and watch.taken and not (visual_interrupts.stop.is_set() or visual_interrupts.pause.is_set())
        for vk, up_flag, label in (
            (VK_LBUTTON, MOUSEEVENTF_LEFTUP, "left"),
            (VK_RBUTTON, MOUSEEVENTF_RIGHTUP, "right"),
            (VK_MBUTTON, MOUSEEVENTF_MIDDLEUP, "middle"),
        ):
            if not yielded and int(get_state(vk) or 0) & 0x8000:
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


def _get_hwnd_pid(hwnd: int) -> int:
    if os.name != "nt" or hwnd <= 0:
        return 0
    try:
        user32 = getattr(ctypes, "windll", None)
        user32 = getattr(user32, "user32", None) if user32 is not None else None
        if user32 is None:
            return 0
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        return int(pid.value or 0)
    except Exception:
        return 0


def _get_hwnd_root(hwnd: int, flags: int) -> int:
    if os.name != "nt" or hwnd <= 0:
        return 0
    try:
        user32 = getattr(ctypes, "windll", None)
        user32 = getattr(user32, "user32", None) if user32 is not None else None
        get_anc = getattr(user32, "GetAncestor", None) if user32 is not None else None
        if not callable(get_anc):
            return 0
        return int(get_anc(int(hwnd), int(flags)) or 0)
    except Exception:
        return 0


def _hwnd_is_alive(hwnd: int) -> bool:
    if os.name != "nt" or hwnd <= 0:
        return False
    try:
        user32 = getattr(ctypes, "windll", None)
        user32 = getattr(user32, "user32", None) if user32 is not None else None
        is_win = getattr(user32, "IsWindow", None) if user32 is not None else None
        if not callable(is_win):
            return False
        return bool(is_win(int(hwnd)))
    except Exception:
        return False


def _hwnd_belongs_to_same_window_or_app(current_hwnd: int, expected_hwnd: int) -> bool:
    """Returns True when `current_hwnd` is the target window, an owned child/popup, or same-PID window."""
    if current_hwnd <= 0 or expected_hwnd <= 0:
        return False
    if current_hwnd == expected_hwnd:
        return True
    # Owned popup/toolbar/dialog/WinUI3 child window whose root owner is expected_hwnd
    for flag in (2, 3):  # GA_ROOT = 2, GA_ROOTOWNER = 3
        root = _get_hwnd_root(current_hwnd, flag)
        if root > 0 and root == expected_hwnd:
            return True
    # Same OS process (e.g., Win11 Paint brush flyout, Chrome tab/menu popup, Office floating bar)
    exp_pid = _get_hwnd_pid(expected_hwnd)
    if exp_pid > 0:
        cur_pid = _get_hwnd_pid(current_hwnd)
        if cur_pid > 0 and cur_pid == exp_pid:
            return True
    return False


def verify_foreground_hwnd(expected_hwnd: int) -> bool:
    """Universal Win32 foreground verifier across all apps.

    Accepts exact HWND match, owned child/popup windows (`GA_ROOT`/`GA_ROOTOWNER`),
    same-process auxiliary windows (WinUI3/Paint/Chrome/Office/Electron), and recovers
    from a single transient `GetForegroundWindow() == 0` redraw blip when the target
    window is still alive. Strictly rejects switches to any different-PID application.
    """
    try:
        target = int(expected_hwnd)
    except (TypeError, ValueError):
        return False
    if target <= 0:
        return False
    cur = get_foreground_hwnd()
    if cur == target:
        return True
    if cur == 0:
        if _hwnd_is_alive(target):
            retry_cur = get_foreground_hwnd()
            if retry_cur == 0:
                return True
            return _hwnd_belongs_to_same_window_or_app(retry_cur, target)
        return False
    return _hwnd_belongs_to_same_window_or_app(cur, target)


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
    if os.name != "nt" or not text or visual_input_cancelled():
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
    if not inputs or visual_input_cancelled():
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    _check_dispatch("text", "")
    if visual_input_cancelled():
        return 0
    sent = int(user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)))
    if sent == len(inputs):
        mark_action()
    return sent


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
    "f4": 0x73,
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
    "comma": VK_OEM_COMMA,
    ",": VK_OEM_COMMA,
    "period": VK_OEM_PERIOD,
    ".": VK_OEM_PERIOD,
    "media_next": VK_MEDIA_NEXT_TRACK,
    "media_prev": VK_MEDIA_PREV_TRACK,
    "media_stop": VK_MEDIA_STOP,
    "media_play_pause": VK_MEDIA_PLAY_PAUSE,
    "volume_mute": VK_VOLUME_MUTE,
    "volume_down": VK_VOLUME_DOWN,
    "volume_up": VK_VOLUME_UP,
    **{str(i): 0x30 + i for i in range(10)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
}


_MEDIA_KEY_ACTIONS: dict[str, tuple[int, str]] = {
    "play_pause": (VK_MEDIA_PLAY_PAUSE, "play_pause"),
    "toggle": (VK_MEDIA_PLAY_PAUSE, "play_pause"),
    "pause": (VK_MEDIA_PLAY_PAUSE, "play_pause"),
    "play": (VK_MEDIA_PLAY_PAUSE, "play_pause"),
    "resume": (VK_MEDIA_PLAY_PAUSE, "play_pause"),
    "media_play_pause": (VK_MEDIA_PLAY_PAUSE, "play_pause"),
    "stop": (VK_MEDIA_STOP, "stop"),
    "media_stop": (VK_MEDIA_STOP, "stop"),
    "next": (VK_MEDIA_NEXT_TRACK, "next"),
    "next_track": (VK_MEDIA_NEXT_TRACK, "next"),
    "media_next": (VK_MEDIA_NEXT_TRACK, "next"),
    "prev": (VK_MEDIA_PREV_TRACK, "prev"),
    "previous": (VK_MEDIA_PREV_TRACK, "prev"),
    "prev_track": (VK_MEDIA_PREV_TRACK, "prev"),
    "media_prev": (VK_MEDIA_PREV_TRACK, "prev"),
    "volume_up": (VK_VOLUME_UP, "volume_up"),
    "vol_up": (VK_VOLUME_UP, "volume_up"),
    "media_volume_up": (VK_VOLUME_UP, "volume_up"),
    "volume_down": (VK_VOLUME_DOWN, "volume_down"),
    "vol_down": (VK_VOLUME_DOWN, "volume_down"),
    "media_volume_down": (VK_VOLUME_DOWN, "volume_down"),
    "volume_mute": (VK_VOLUME_MUTE, "volume_mute"),
    "vol_mute": (VK_VOLUME_MUTE, "volume_mute"),
    "mute": (VK_VOLUME_MUTE, "volume_mute"),
    "media_volume_mute": (VK_VOLUME_MUTE, "volume_mute"),
}

_TUTORIAL_PLAYBACK_ACTIONS: dict[str, tuple[int, bool, str]] = {
    "toggle_video_pause": (0x4B, False, "toggle_video_pause"),
    "video_pause": (0x4B, False, "toggle_video_pause"),
    "pause_video": (0x4B, False, "toggle_video_pause"),
    "resume_video": (0x4B, False, "toggle_video_pause"),
    "seek_back_5s": (VK_LEFT, False, "seek_back_5s"),
    "seek_forward_5s": (VK_RIGHT, False, "seek_forward_5s"),
    "seek_back_10s": (0x4A, False, "seek_back_10s"),
    "seek_forward_10s": (0x4C, False, "seek_forward_10s"),
    "speed_up": (VK_OEM_PERIOD, True, "speed_up"),
    "faster": (VK_OEM_PERIOD, True, "speed_up"),
    "playback_speed_up": (VK_OEM_PERIOD, True, "speed_up"),
    "speed_down": (VK_OEM_COMMA, True, "speed_down"),
    "slower": (VK_OEM_COMMA, True, "speed_down"),
    "playback_speed_down": (VK_OEM_COMMA, True, "speed_down"),
    "fullscreen": (0x46, False, "fullscreen"),
    "toggle_fullscreen": (0x46, False, "fullscreen"),
    "captions": (0x43, False, "captions"),
    "subtitles": (0x43, False, "captions"),
    "toggle_captions": (0x43, False, "captions"),
}
_TUTORIAL_REPEATABLE_ACTIONS: frozenset[str] = frozenset(
    {
        "seek_back_5s",
        "seek_forward_5s",
        "seek_back_10s",
        "seek_forward_10s",
        "speed_up",
        "speed_down",
    }
)


def _dispatch_media_vk(vk: int) -> bool:
    """Dispatches a single Win32 hardware media virtual-key tap via SendInput (patchable seam for unit tests)."""
    if os.name != "nt":
        return False
    if visual_input_cancelled():
        return False
    if (
        os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        and getattr(ctypes, "windll", None) is _DEFAULT_CTYPES_WINDLL
    ):
        return False
    vk_int = int(vk)
    inputs = [
        _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk_int, 0, 0, 0, 0))),
        _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk_int, 0, KEYEVENTF_KEYUP, 0, 0))),
    ]
    arr = (_INPUT * len(inputs))(*inputs)
    sent = int(ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)) or 0)
    return sent == len(inputs)


def send_media_key(
    action: str,
    *,
    dry_run: bool = False,
    steps: int | None = None,
) -> dict[str, Any]:
    """Dispatches instant (<5 ms) hardware media/volume transport keys without tripping NOVA session state."""
    norm_raw = re.sub(r"[\s\-]+", "_", str(action or "play_pause").strip().lower())
    spec = _MEDIA_KEY_ACTIONS.get(norm_raw)
    if spec is None:
        return {
            "ok": False,
            "verified": False,
            "action": norm_raw,
            "error": f"Acción multimedia no soportada: '{action}'.",
        }
    vk, canonical = spec
    if canonical in ("volume_up", "volume_down"):
        try:
            req_steps = 2 if steps is None else int(steps)
        except (TypeError, ValueError):
            req_steps = 2
        repeat = max(1, min(10, req_steps))
    else:
        repeat = 1

    if dry_run:
        dispatched = True
        dispatched_count = repeat
    else:
        dispatched_count = 0
        for _ in range(repeat):
            if _dispatch_media_vk(vk):
                dispatched_count += 1
            else:
                break
        dispatched = dispatched_count == repeat

    labels_es = {
        "play_pause": "Reproducción multimedia pausada o reanudada.",
        "stop": "Reproducción multimedia detenida.",
        "next": "Siguiente canción.",
        "prev": "Canción anterior.",
        "volume_up": "Subí el volumen del sistema.",
        "volume_down": "Bajé el volumen del sistema.",
        "volume_mute": "Silencio del volumen alternado.",
    }
    return {
        "ok": dispatched,
        "verified": dispatched,
        "action": canonical,
        "vk": vk,
        "vk_hex": f"0x{vk:02X}",
        "steps": repeat,
        "dispatched_count": dispatched_count,
        "dry_run": bool(dry_run),
        "summary_es": labels_es[canonical] if dispatched else "No se pudo enviar la tecla multimedia.",
    }


def _dispatch_playback_keys(keys: list[tuple[int, bool]]) -> bool:
    """Dispatches tutorial/video playback virtual-key taps via Win32 SendInput (patchable seam for unit tests)."""
    if os.name != "nt" or not keys or visual_input_cancelled():
        return False
    if (
        os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        and getattr(ctypes, "windll", None) is _DEFAULT_CTYPES_WINDLL
    ):
        return False
    inputs: list[_INPUT] = []
    for vk, with_shift in keys:
        vk_int = int(vk)
        if with_shift:
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(VK_SHIFT, 0, 0, 0, 0))))
        inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk_int, 0, 0, 0, 0))))
        inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk_int, 0, KEYEVENTF_KEYUP, 0, 0))))
        if with_shift:
            inputs.append(
                _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(VK_SHIFT, 0, KEYEVENTF_KEYUP, 0, 0)))
            )
    if not inputs or visual_input_cancelled():
        return False
    arr = (_INPUT * len(inputs))(*inputs)
    sent = int(ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)) or 0)
    return sent == len(inputs)


def send_tutorial_playback_control(
    action: str,
    *,
    steps: int = 1,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Dispatches hands-free tutorial/video playback pace, seek, fullscreen & captions keys safely."""
    norm_raw = re.sub(r"[\s\-]+", "_", str(action or "").strip().lower())
    spec = _TUTORIAL_PLAYBACK_ACTIONS.get(norm_raw)
    if spec is None:
        return {
            "ok": False,
            "verified": False,
            "action": norm_raw,
            "error": f"Control de reproducción no soportado: '{action}'.",
        }
    vk, with_shift, canonical = spec
    if canonical in _TUTORIAL_REPEATABLE_ACTIONS:
        try:
            repeat = max(1, min(10, int(steps)))
        except (TypeError, ValueError):
            repeat = 1
    else:
        repeat = 1
    key_seq: list[tuple[int, bool]] = [(vk, with_shift)] * repeat
    dispatched = True if dry_run else bool(_dispatch_playback_keys(key_seq))
    labels_es = {
        "toggle_video_pause": "Video pausado o reanudado.",
        "seek_back_5s": "Video retrocedido 5 segundos.",
        "seek_forward_5s": "Video adelantado 5 segundos.",
        "seek_back_10s": "Video retrocedido 10 segundos.",
        "seek_forward_10s": "Video adelantado 10 segundos.",
        "speed_up": "Velocidad del video aumentada.",
        "speed_down": "Velocidad del video reducida.",
        "fullscreen": "Pantalla completa alternada.",
        "captions": "Subtítulos alternados.",
    }
    return {
        "ok": dispatched,
        "verified": dispatched,
        "action": canonical,
        "vk": vk,
        "vk_hex": f"0x{vk:02X}",
        "shift": with_shift,
        "steps": repeat,
        "keys": list(key_seq),
        "dry_run": bool(dry_run),
        "summary_es": labels_es[canonical] if dispatched else "No se pudo controlar la reproducción del video.",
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
    if visual_input_cancelled():
        return False
    _check_dispatch("key", combo)
    if visual_input_cancelled():
        return False
    sent = int(ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)))
    if sent == len(inputs):
        mark_action()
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
    press_enter: bool = False,
    step_delay_s: float = 0.08,
) -> dict[str, Any]:
    """
    Selects an option from an open native or web dropdown either by arrow-key steps (e.g. `down:3`,
    `up:2`, `abajo:2`) or by typing Unicode option text, then optionally confirming with `Enter`
    (disabled by default to prevent accidental auto-send/submit).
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


def clamp_to_virtual_screen(x: int, y: int) -> tuple[int, int]:
    """Clamps physical screen coordinates inside the active multi-monitor virtual desktop."""
    bounds = get_virtual_screen_bounds()
    left = int(bounds.get("left", 0))
    top = int(bounds.get("top", 0))
    width = max(1, int(bounds.get("width", 1920)))
    height = max(1, int(bounds.get("height", 1080)))
    cx = max(left, min(left + width - 1, int(x)))
    cy = max(top, min(top + height - 1, int(y)))
    return cx, cy


def smooth_move_cursor(
    tx: int,
    ty: int,
    *,
    event_bus: Any = None,
    label: str = "",
    steps: int | None = None,
    duration_s: float | None = None,
) -> tuple[int, int]:
    """Moves cursor with an ease-out cubic trajectory (respecting speed preset & multi-monitor bounds)."""
    tx_i, ty_i = int(tx), int(ty)
    if os.name != "nt":
        return tx_i, ty_i
    _ensure_dpi_awareness()
    tx_i, ty_i = clamp_to_virtual_screen(tx_i, ty_i)
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)) == 0:
        _retire_pointer()
        return tx_i, ty_i
    sx, sy = int(pt.x), int(pt.y)
    preset = get_mouse_speed_preset()
    default_steps = 4 if preset == "fast" else (10 if preset == "slow" else 8)
    steps_n = max(1, int(default_steps if steps is None else steps))
    if duration_s is None:
        delay = max(0.002, mouse_step_delay_seconds(preset))
    else:
        delay = max(0.002, float(duration_s) / steps_n)
    for i in range(1, steps_n + 1):
        if visual_input_cancelled():
            break
        if i == steps_n:
            cx, cy = tx_i, ty_i
        else:
            t = i / steps_n
            ease = 1.0 - ((1.0 - t) ** 3)
            cx = int(round(sx + (tx_i - sx) * ease))
            cy = int(round(sy + (ty_i - sy) * ease))
        _move_owned_pointer(user32, cx, cy)
        if event_bus is not None and (i == 1 or i % 2 == 0 or i == steps_n):
            event_bus.publish("agent.cursor", {"state": "move", "x": cx, "y": cy, "label": label})
        time.sleep(delay)
    after_pt = wintypes.POINT()
    ok_after = user32.GetCursorPos(ctypes.byref(after_pt))
    if ok_after == 0:
        _retire_pointer()
        return tx_i, ty_i
    ax, ay = int(after_pt.x), int(after_pt.y)
    # 1-step precision re-snap across mixed-DPI monitors when pointer settled > 2px off target.
    if not visual_input_cancelled() and (abs(ax - tx_i) > 2 or abs(ay - ty_i) > 2):
        _move_owned_pointer(user32, tx_i, ty_i)
        resnap_pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(resnap_pt)):
            ax, ay = int(resnap_pt.x), int(resnap_pt.y)
    return ax, ay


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
        if visual_input_cancelled():
            return False
        sent_down = int(send_input_fn(1, ctypes.byref(down_inp), ctypes.sizeof(_INPUT)) or 0)
        try:
            if hold_s > 0.0:
                time.sleep(hold_s)
        finally:
            sent_up = int(send_input_fn(1, ctypes.byref(up_inp), ctypes.sizeof(_INPUT)) or 0)
        if sent_down > 0 and sent_up > 0:
            mark_action()
            return True
        return False

    mouse_event_fn = getattr(user32, "mouse_event", None)
    if callable(mouse_event_fn):
        if visual_input_cancelled():
            return False
        mouse_event_fn(down_flag, 0, 0, 0, 0)
        try:
            if hold_s > 0.0:
                time.sleep(hold_s)
        finally:
            mouse_event_fn(up_flag, 0, 0, 0, 0)
        mark_action()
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
    """Yield during approach and between pulses, always releasing an already pressed button."""
    if os.name != "nt" or visual_input_cancelled():
        return tx, ty
    _ensure_dpi_awareness()
    user32 = ctypes.windll.user32

    watch = _POINTER_WATCH.get() or PointerWatch(_read_pointer_position)

    state = getattr(user32, "GetAsyncKeyState", None)
    with visual_input_cancel_scope(lambda: watch.check_buttons(state), pointer=watch):
        ax, ay = smooth_move_cursor(tx, ty, event_bus=event_bus, label=label)
        if visual_input_cancelled():
            return ax, ay
        if event_bus is not None:
            event_bus.publish("agent.cursor", {"state": action, "x": ax, "y": ay, "label": label})
        if not visual_input_cancelled():
            _dispatch_click(user32, action, (ax, ay))
        return ax, ay


def _dispatch_click(user32: Any, action: str, xy=None) -> None:
    if xy is not None:
        _check_dispatch("click", xy)
    if action == "click":
        _send_mouse_click_pulse(user32, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, hold_s=0.018)
    elif action == "double_click":
        for idx in range(2):
            if visual_input_cancelled():
                break
            if idx and xy is not None:
                _check_dispatch("click", xy)
            _send_mouse_click_pulse(user32, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, hold_s=0.018)
            if idx == 0:
                time.sleep(0.035)
    elif action == "right_click":
        _send_mouse_click_pulse(user32, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, hold_s=0.018)
    elif action == "middle_click":
        _send_mouse_click_pulse(user32, MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, hold_s=0.018)


def perform_precision_drag(
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    *,
    steps: int = 12,
    duration_s: float = 0.14,
    expected_hwnd: int = 0,
    event_bus: Any = None,
    label: str = "Arrastrando",
) -> dict[str, Any]:
    """Executes a precision bounded Win32 SendInput drag across any OS window with guaranteed release."""
    sx, sy = clamp_to_virtual_screen(int(start_x), int(start_y))
    ex, ey = clamp_to_virtual_screen(int(end_x), int(end_y))
    if os.name != "nt":
        return {"ok": False, "error": "win32_unavailable", "start_xy": [sx, sy], "end_xy": [sx, sy], "released": True}
    _ensure_dpi_awareness()
    if expected_hwnd > 0 and not verify_foreground_hwnd(expected_hwnd):
        return {"ok": False, "error": "focus_lost", "start_xy": [sx, sy], "end_xy": [sx, sy], "released": True}

    ax, ay = smooth_move_cursor(sx, sy, event_bus=event_bus, label=label)
    if visual_input_cancelled():
        return {"ok": False, "error": "cancelled", "start_xy": [ax, ay], "end_xy": [ax, ay], "released": True}

    user32 = ctypes.windll.user32
    send_input_fn = getattr(user32, "SendInput", None)
    bounds = get_virtual_screen_bounds()
    vx = int(bounds.get("left", 0))
    vy = int(bounds.get("top", 0))
    vw = max(2, int(bounds.get("width", 1920)))
    vh = max(2, int(bounds.get("height", 1080)))

    def _mouse_input(dx: int, dy: int, flags: int) -> bool:
        if callable(send_input_fn):
            inp = _INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dx, dy, 0, flags, 0, 0)))
            return int(send_input_fn(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) or 0) > 0
        return False

    if not _mouse_input(0, 0, MOUSEEVENTF_LEFTDOWN):
        mouse_event_fn = getattr(user32, "mouse_event", None)
        if callable(mouse_event_fn):
            mouse_event_fn(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        else:
            return {"ok": False, "error": "mouse_down_failed", "start_xy": [ax, ay], "end_xy": [ax, ay], "released": True}

    aborted = ""
    last_x, last_y = sx, sy
    n_steps = max(2, int(steps))
    step_delay = max(0.002, float(duration_s) / n_steps)
    try:
        for idx in range(1, n_steps + 1):
            if visual_input_cancelled():
                aborted = "cancelled"
                break
            if expected_hwnd > 0 and not verify_foreground_hwnd(expected_hwnd):
                aborted = "focus_lost"
                break
            t = idx / n_steps
            ease = 1.0 - ((1.0 - t) ** 3)
            ix = ex if idx == n_steps else int(round(sx + (ex - sx) * ease))
            iy = ey if idx == n_steps else int(round(sy + (ey - sy) * ease))
            xnorm = max(0, min(65535, int(round((ix - vx) * 65535 / (vw - 1)))))
            ynorm = max(0, min(65535, int(round((iy - vy) * 65535 / (vh - 1)))))
            moved = _mouse_input(xnorm, ynorm, MOUSEEVENTF_MOVE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE)
            if moved:
                _record_pointer_move(ix, iy)
            else:
                _move_owned_pointer(user32, ix, iy)
            last_x, last_y = ix, iy
            if event_bus is not None and (idx == 1 or idx % 3 == 0 or idx == n_steps):
                event_bus.publish("agent.cursor", {"state": "move", "x": ix, "y": iy, "label": label})
            time.sleep(step_delay)
    finally:
        released = _mouse_input(0, 0, MOUSEEVENTF_LEFTUP)
        if not released:
            mouse_event_fn = getattr(user32, "mouse_event", None)
            if callable(mouse_event_fn):
                mouse_event_fn(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                released = True

    return {
        "ok": not aborted,
        "error": aborted,
        "start_xy": [sx, sy],
        "end_xy": [last_x, last_y],
        "released": released,
    }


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
        if visual_input_cancelled():
            break
        mouse_data = int(notch_delta) & 0xFFFFFFFF
        inp = _INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, mouse_data, flag, 0, 0)),
        )
        sent_total += int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)))
        if sent_total:
            mark_action()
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


def _perform_strict_drag(sx, sy, ex, ey, *, expected_start, point_guard, event_bus=None, label="",
                         steps=24, duration_s=0.42, trace=None) -> tuple[int, int]:
    """Bounded cursor trajectory; no potentially blocking hit-test while button is down."""
    def debug(stage, **fields):
        if trace is not None:
            trace.update(stage=stage, **fields)

    debug("initial", down_sent=False, moves=0, watchdog=False)
    if os.name != "nt" or expected_start is None or point_guard is None:
        return -1, -1
    _ensure_dpi_awareness()
    user32 = ctypes.windll.user32

    def position():
        pt = wintypes.POINT()
        return (int(pt.x), int(pt.y)) if user32.GetCursorPos(ctypes.byref(pt)) else None

    def unchanged(expected):
        actual = position()
        return actual is not None and max(abs(actual[0]-expected[0]), abs(actual[1]-expected[1])) <= 3

    def other_buttons():
        return any(int(user32.GetAsyncKeyState(vk)) & 0x8000 for vk in (2, 4))

    def left_held():
        return bool(int(user32.GetAsyncKeyState(1)) & 0x8000)

    aborted = threading.Event()
    released = threading.Event()
    release_lock = threading.Lock()
    release_ok = False
    def ready(expected, before_down=False):
        return (not aborted.is_set() and not visual_input_cancelled() and unchanged(expected) and not other_buttons()
                and ((not left_held()) if before_down else left_held()))

    expected = tuple(map(int, expected_start))
    if not ready(expected, True):
        debug("initial_guard")
        return -1, -1
    # Validate a dense line, but dispatch a short series of native packets.
    # Tiny eased movements can spend most of the safety deadline below the
    # OS drag threshold. Sparse linear moves enter the drag gesture promptly.
    dense_count = max(12, min(32, int(steps)))
    dense_path = [(round(sx+(ex-sx)*i/dense_count),round(sy+(ey-sy)*i/dense_count))
                  for i in range(1,dense_count+1)]
    count = max(3, min(5, (dense_count+7)//8))
    path = [(round(sx+(ex-sx)*i/count),round(sy+(ey-sy)*i/count))
            for i in range(1,count+1)]
    # WindowFromPoint can synchronously wait on a native Win32 modal drag loop.
    # Complete all native hit-tests before any button-down, then only verify
    # foreground, cursor and cancellation in the pressed interval.
    debug("path_preflight")
    if not point_guard(sx,sy) or any(not point_guard(*point) for point in (*dense_path,*path)):
        debug("path_rejected")
        return -1,-1
    if not ready(expected,True):
        debug("post_preflight_guard")
        return -1,-1
    start=position()
    if start is None:
        return -1,-1
    debug("approach")
    for i in range(1,9):
        if not ready(expected,True):
            debug("approach_guard")
            return -1,-1
        ease=1.0-(1.0-i/8.0)**3
        expected=(round(start[0]+(sx-start[0])*ease),round(start[1]+(sy-start[1])*ease))
        if not user32.SetCursorPos(*expected):
            debug("approach_move_failed")
            return -1,-1
        _record_pointer_move(*expected)
        time.sleep(0.012)
    if not ready((sx,sy),True) or not point_guard(sx,sy) or not ready((sx,sy),True):
        debug("source_guard")
        return -1,-1
    vx,vy,vw,vh=(int(user32.GetSystemMetrics(n)) for n in (76,77,78,79))
    if vw<2 or vh<2:
        debug("display_geometry")
        return -1,-1
    down=_INPUT(type=INPUT_MOUSE,union=_INPUT_UNION(mi=_MOUSEINPUT(0,0,0,MOUSEEVENTF_LEFTDOWN,0,0)))
    up=_INPUT(type=INPUT_MOUSE,union=_INPUT_UNION(mi=_MOUSEINPUT(0,0,0,MOUSEEVENTF_LEFTUP,0,0)))
    # Separate watchdog releases the agent's own button-down even if the
    # interaction thread blocks in a native operation. Never starts another drag.
    def release():
        nonlocal release_ok
        with release_lock:
            if released.is_set():
                return
            try:
                release_ok=int(user32.SendInput(1,ctypes.byref(up),ctypes.sizeof(_INPUT)))==1
                if not release_ok and left_held():
                    release_ok=int(user32.SendInput(1,ctypes.byref(up),ctypes.sizeof(_INPUT)))==1
            finally:
                released.set()
    def watchdog():
        if not released.wait(1.65):
            if trace is not None:
                trace["watchdog"] = True
            aborted.set()
            release()
    debug("down")
    if int(user32.SendInput(1,ctypes.byref(down),ctypes.sizeof(_INPUT)))!=1:
        debug("down_failed")
        return -1,-1
    debug("pressed", down_sent=True)
    watcher=threading.Thread(target=watchdog,name="nova-drag-release-watchdog",daemon=True)
    watcher.start()
    expected=(sx,sy)
    finished=False
    # Send native mouse MOVE packets rather than only SetCursorPos while held;
    # a Windows drag destination should receive the normal drag gesture.
    try:
        # Subscribers may be synchronous (including GUI bridges). Do not
        # publish callbacks until the agent's own mouse button is released.
        time.sleep(0.06)
        for i,point in enumerate(path,1):
            guard_start = time.perf_counter()
            allowed = ready(expected)
            if trace is not None:
                trace["max_guard_ms"] = max(trace.get("max_guard_ms",0),round((time.perf_counter()-guard_start)*1000,1))
            if not allowed:
                debug("held_guard", left_held=left_held(), cursor_consistent=unchanged(expected),
                      other_buttons=other_buttons(), cancelled=visual_input_cancelled())
                break
            xnorm=round((point[0]-vx)*65535/(vw-1))
            ynorm=round((point[1]-vy)*65535/(vh-1))
            if not 0<=xnorm<=65535 or not 0<=ynorm<=65535:
                debug("normalized_outside_display")
                break
            move=_INPUT(type=INPUT_MOUSE,union=_INPUT_UNION(mi=_MOUSEINPUT(xnorm,ynorm,0,0x0001|0x4000|0x8000,0,0)))
            debug("move_packet", move_attempt=i)
            packet_start = time.perf_counter()
            sent = int(user32.SendInput(1,ctypes.byref(move),ctypes.sizeof(_INPUT)))
            if trace is not None:
                trace["max_send_ms"] = max(trace.get("max_send_ms",0),round((time.perf_counter()-packet_start)*1000,1))
            if sent!=1:
                debug("move_failed")
                break
            _record_pointer_move(*point)
            debug("move_sent", moves=i)
            expected=point
            time.sleep(max(0.008,min(0.6,duration_s)/count))
        else:
            time.sleep(0.08)
            finished=ready(expected) and expected==(ex,ey)
            debug("path_complete" if finished else "destination_guard")
    finally:
        release()
        watcher.join(timeout=0.15)
    success = finished and release_ok and not aborted.is_set()
    if trace is not None:
        trace.update(release_ok=release_ok, success=success)
    if success and event_bus is not None:
        event_bus.publish("agent.cursor",{"state":"move","x":ex,"y":ey,"label":label or "Arrastre"})
    return (ex,ey) if success else (-1,-1)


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
    strict_pointer: bool = False,
    expected_start: tuple[int,int] | None = None,
    point_guard: Any = None,
    trace: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Performs a Win32 drag; strict mode validates pointer and path at every step."""
    sx_i, sy_i, ex_i, ey_i = int(sx), int(sy), int(ex), int(ey)
    if strict_pointer:
        return _perform_strict_drag(sx_i,sy_i,ex_i,ey_i,expected_start=expected_start,point_guard=point_guard,
                                    event_bus=event_bus,label=label,steps=steps,duration_s=duration_s,trace=trace)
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
    if visual_input_cancelled():
        return sx_i, sy_i
    user32.SendInput(1, ctypes.byref(down_inp), ctypes.sizeof(_INPUT))
    time.sleep(0.06)
    try:
        steps_n = max(2, int(steps))
        delay = max(0.004, float(duration_s) / steps_n)
        for i in range(1, steps_n + 1):
            if visual_input_cancelled():
                break
            t = i / steps_n
            ease = 3.0 * (t**2) - 2.0 * (t**3)
            cx = int(round(sx_i + (ex_i - sx_i) * ease))
            cy = int(round(sy_i + (ey_i - sy_i) * ease))
            _move_owned_pointer(user32, cx, cy)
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


def _canvas_stroke_cancelled(cancel_check: Callable[[], bool] | None) -> bool:
    if visual_input_cancelled():
        return True
    if cancel_check is not None:
        try:
            return bool(cancel_check())
        except Exception:
            return True
    return False


def _canvas_focus_ok(expected_hwnd: int) -> bool:
    if expected_hwnd <= 0:
        return True
    return verify_foreground_hwnd(expected_hwnd)


def _canvas_point_guard_ok(
    point_guard: Callable[[int, int], bool] | None,
    x: int,
    y: int,
) -> bool:
    if point_guard is None:
        return True
    try:
        return bool(point_guard(int(x), int(y)))
    except Exception:
        return False


def _coerce_finite_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return int(round(num))


def _coerce_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _dispatch_canvas_stroke_points(
    points_px: list[tuple[int, int]],
    *,
    step_delay_s: float = 0.004,
    cancel_check: Callable[[], bool] | None = None,
    expected_hwnd: int = 0,
    point_guard: Callable[[int, int], bool] | None = None,
    event_bus: Any = None,
    label: str = "Dibujando",
) -> dict[str, Any]:
    """Dispatches a single continuous bounded Win32 mouse stroke (patchable seam for unit tests)."""
    total = len(points_px)
    if total == 0:
        return {
            "ok": False,
            "error": "invalid_stroke_points",
            "points_drawn": 0,
            "total_points": 0,
            "cancelled": False,
            "released": True,
            "start_xy": None,
            "end_xy": None,
        }

    x0, y0 = int(points_px[0][0]), int(points_px[0][1])
    start_xy = [x0, y0]
    label_str = str(label or "Dibujando")

    if os.name != "nt":
        return {
            "ok": False,
            "error": "win32_unavailable",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }
    if (
        os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        and getattr(ctypes, "windll", None) is _DEFAULT_CTYPES_WINDLL
    ):
        return {
            "ok": False,
            "error": "offscreen_real_win32_blocked",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }

    def _emit_cursor(state: str, px: int, py: int) -> None:
        if event_bus is None:
            return
        with contextlib.suppress(Exception):
            event_bus.publish(
                "agent.cursor",
                {"state": state, "x": int(px), "y": int(py), "label": label_str},
            )

    if _canvas_stroke_cancelled(cancel_check):
        return {
            "ok": False,
            "error": "cancelled",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": True,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }
    if not _canvas_focus_ok(expected_hwnd):
        return {
            "ok": False,
            "error": "focus_lost",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }
    if not _canvas_point_guard_ok(point_guard, x0, y0):
        return {
            "ok": False,
            "error": "point_guard_rejected",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }

    _ensure_dpi_awareness()
    user32 = ctypes.windll.user32
    send_input_fn = getattr(user32, "SendInput", None)
    mouse_event_fn = getattr(user32, "mouse_event", None)
    set_cursor_fn = getattr(user32, "SetCursorPos", None)
    get_cursor_fn = getattr(user32, "GetCursorPos", None)
    get_metrics_fn = getattr(user32, "GetSystemMetrics", None)

    vx, vy, vw, vh = 0, 0, 0, 0
    if callable(get_metrics_fn):
        with contextlib.suppress(Exception):
            vx = int(get_metrics_fn(SM_XVIRTUALSCREEN))
            vy = int(get_metrics_fn(SM_YVIRTUALSCREEN))
            vw = int(get_metrics_fn(SM_CXVIRTUALSCREEN))
            vh = int(get_metrics_fn(SM_CYVIRTUALSCREEN))

    def _send_button(flag: int) -> bool:
        if callable(send_input_fn):
            inp = _INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, flag, 0, 0)),
            )
            return int(send_input_fn(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) or 0) > 0
        if callable(mouse_event_fn):
            mouse_event_fn(flag, 0, 0, 0, 0)
            return True
        return False

    def _move_pointer(px: int, py: int, *, pressed: bool) -> None:
        if pressed and callable(send_input_fn) and vw >= 2 and vh >= 2:
            xnorm = max(0, min(65535, int(round((px - vx) * 65535 / (vw - 1)))))
            ynorm = max(0, min(65535, int(round((py - vy) * 65535 / (vh - 1)))))
            move_inp = _INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(
                    mi=_MOUSEINPUT(
                        xnorm,
                        ynorm,
                        0,
                        MOUSEEVENTF_MOVE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE,
                        0,
                        0,
                    )
                ),
            )
            if int(send_input_fn(1, ctypes.byref(move_inp), ctypes.sizeof(_INPUT)) or 0) > 0:
                _record_pointer_move(px, py)
                return
        if callable(set_cursor_fn):
            _move_owned_pointer(user32, int(px), int(py))

    raw_delay = _coerce_finite_float(step_delay_s)
    delay_s = max(0.0, min(0.25, 0.004 if raw_delay is None else raw_delay))

    # Smoothly approach start point before pressing left mouse button.
    cur_x, cur_y = x0, y0
    if callable(get_cursor_fn):
        with contextlib.suppress(Exception):
            pt = wintypes.POINT()
            if get_cursor_fn(ctypes.byref(pt)):
                cur_x, cur_y = int(pt.x), int(pt.y)

    approach_dist = math.hypot(x0 - cur_x, y0 - cur_y)
    if approach_dist > 4.0 and delay_s > 0.0:
        approach_steps = 4
        approach_delay = min(0.006, max(0.002, delay_s))
        for step_i in range(1, approach_steps + 1):
            if _canvas_stroke_cancelled(cancel_check):
                return {
                    "ok": False,
                    "error": "cancelled",
                    "points_drawn": 0,
                    "total_points": total,
                    "cancelled": True,
                    "released": True,
                    "start_xy": start_xy,
                    "end_xy": start_xy,
                }
            if not _canvas_focus_ok(expected_hwnd):
                return {
                    "ok": False,
                    "error": "focus_lost",
                    "points_drawn": 0,
                    "total_points": total,
                    "cancelled": False,
                    "released": True,
                    "start_xy": start_xy,
                    "end_xy": start_xy,
                }
            frac = step_i / approach_steps
            ease = 1.0 - ((1.0 - frac) ** 3)
            ax = x0 if step_i == approach_steps else int(round(cur_x + (x0 - cur_x) * ease))
            ay = y0 if step_i == approach_steps else int(round(cur_y + (y0 - cur_y) * ease))
            _move_pointer(ax, ay, pressed=False)
            time.sleep(approach_delay)
    else:
        _move_pointer(x0, y0, pressed=False)

    # Re-verify guards right before pressing MOUSEEVENTF_LEFTDOWN.
    if _canvas_stroke_cancelled(cancel_check):
        return {
            "ok": False,
            "error": "cancelled",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": True,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }
    if not _canvas_focus_ok(expected_hwnd):
        return {
            "ok": False,
            "error": "focus_lost",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }
    if not _canvas_point_guard_ok(point_guard, x0, y0):
        return {
            "ok": False,
            "error": "point_guard_rejected",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }

    if not _send_button(MOUSEEVENTF_LEFTDOWN):
        return {
            "ok": False,
            "error": "mouse_down_failed",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
        }

    points_drawn = 1
    last_x, last_y = x0, y0
    cancelled = False
    aborted_reason = ""
    _emit_cursor("click", x0, y0)

    try:
        if total == 1:
            if delay_s > 0.0:
                time.sleep(min(0.02, max(0.004, delay_s)))
        else:
            if delay_s > 0.0:
                time.sleep(min(0.012, max(0.002, delay_s)))
            emit_stride = max(2, total // 12)
            last_emit_t = time.monotonic()
            prev_x, prev_y = x0, y0

            for idx in range(1, total):
                tx, ty = int(points_px[idx][0]), int(points_px[idx][1])
                if _canvas_stroke_cancelled(cancel_check):
                    cancelled = True
                    aborted_reason = "cancelled"
                    break
                if not _canvas_focus_ok(expected_hwnd):
                    aborted_reason = "focus_lost"
                    break
                if not _canvas_point_guard_ok(point_guard, tx, ty):
                    aborted_reason = "point_guard_rejected"
                    break

                dx = tx - prev_x
                dy = ty - prev_y
                dist = math.hypot(dx, dy)
                substeps = 1 if dist <= 8.0 else min(120, max(2, int(math.ceil(dist / 8.0))))
                if delay_s <= 0.0:
                    sub_delay = 0.0
                elif substeps == 1:
                    sub_delay = delay_s
                else:
                    sub_delay = max(0.001, delay_s / min(substeps, 4))

                for sub_i in range(1, substeps + 1):
                    if sub_i == substeps:
                        ix, iy = tx, ty
                    else:
                        frac = sub_i / substeps
                        ix = int(round(prev_x + dx * frac))
                        iy = int(round(prev_y + dy * frac))
                        if _canvas_stroke_cancelled(cancel_check):
                            cancelled = True
                            aborted_reason = "cancelled"
                            break
                        if not _canvas_focus_ok(expected_hwnd):
                            aborted_reason = "focus_lost"
                            break
                        if not _canvas_point_guard_ok(point_guard, ix, iy):
                            aborted_reason = "point_guard_rejected"
                            break
                    _move_pointer(ix, iy, pressed=True)
                    last_x, last_y = ix, iy
                    if sub_delay > 0.0:
                        time.sleep(sub_delay)

                if aborted_reason:
                    break

                prev_x, prev_y = tx, ty
                points_drawn = idx + 1
                if event_bus is not None:
                    now = time.monotonic()
                    if idx == 1 or idx == total - 1 or (idx % emit_stride == 0) or (now - last_emit_t >= 0.03):
                        _emit_cursor("move", tx, ty)
                        last_emit_t = now

            if not aborted_reason and delay_s > 0.0:
                time.sleep(min(0.012, max(0.002, delay_s)))
    except Exception as exc:
        aborted_reason = f"win32_error:{type(exc).__name__}"
    finally:
        try:
            if not _send_button(MOUSEEVENTF_LEFTUP):
                _send_button(MOUSEEVENTF_LEFTUP)
        except Exception:
            with contextlib.suppress(Exception):
                _send_button(MOUSEEVENTF_LEFTUP)
        _emit_cursor("idle", last_x, last_y)

    ok = (not aborted_reason) and (not cancelled) and (points_drawn == total)
    out: dict[str, Any] = {
        "ok": ok,
        "points_drawn": points_drawn,
        "total_points": total,
        "cancelled": cancelled,
        "released": True,
        "start_xy": start_xy,
        "end_xy": [last_x, last_y],
    }
    if aborted_reason:
        out["error"] = aborted_reason
    return out


def perform_canvas_stroke(
    points: list[tuple[int, int]] | list[list[int]],
    *,
    window_bounds: tuple[int, int, int, int] | None = None,
    expected_hwnd: int = 0,
    event_bus: Any = None,
    label: str = "Dibujando",
    step_delay_s: float = 0.004,
    cancel_check: Callable[[], bool] | None = None,
    point_guard: Callable[[int, int], bool] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Executes a safe, strictly bounded continuous pen-down stroke inside a drawing canvas."""
    is_dry = bool(dry_run)
    if points is None or isinstance(points, (str, bytes)):
        return {
            "ok": False,
            "error": "invalid_stroke_points",
            "points_drawn": 0,
            "total_points": 0,
            "cancelled": False,
            "released": True,
            "start_xy": None,
            "end_xy": None,
            "dry_run": is_dry,
        }

    parsed_points: list[tuple[int, int]] = []
    try:
        for item in points:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                return {
                    "ok": False,
                    "error": "invalid_stroke_points",
                    "points_drawn": 0,
                    "total_points": 0,
                    "cancelled": False,
                    "released": True,
                    "start_xy": None,
                    "end_xy": None,
                    "dry_run": is_dry,
                }
            px = _coerce_finite_int(item[0])
            py = _coerce_finite_int(item[1])
            if px is None or py is None:
                return {
                    "ok": False,
                    "error": "invalid_stroke_points",
                    "points_drawn": 0,
                    "total_points": 0,
                    "cancelled": False,
                    "released": True,
                    "start_xy": None,
                    "end_xy": None,
                    "dry_run": is_dry,
                }
            parsed_points.append((px, py))
    except TypeError:
        return {
            "ok": False,
            "error": "invalid_stroke_points",
            "points_drawn": 0,
            "total_points": 0,
            "cancelled": False,
            "released": True,
            "start_xy": None,
            "end_xy": None,
            "dry_run": is_dry,
        }

    if not parsed_points:
        return {
            "ok": False,
            "error": "invalid_stroke_points",
            "points_drawn": 0,
            "total_points": 0,
            "cancelled": False,
            "released": True,
            "start_xy": None,
            "end_xy": None,
            "dry_run": is_dry,
        }

    clamped_points = parsed_points
    if window_bounds is not None:
        if not isinstance(window_bounds, (tuple, list)) or len(window_bounds) != 4:
            return {
                "ok": False,
                "error": "stroke_out_of_canvas_bounds",
                "points_drawn": 0,
                "total_points": len(parsed_points),
                "cancelled": False,
                "released": True,
                "start_xy": None,
                "end_xy": None,
                "dry_run": is_dry,
            }
        b_left = _coerce_finite_int(window_bounds[0])
        b_top = _coerce_finite_int(window_bounds[1])
        b_right = _coerce_finite_int(window_bounds[2])
        b_bottom = _coerce_finite_int(window_bounds[3])
        if (
            b_left is None
            or b_top is None
            or b_right is None
            or b_bottom is None
            or b_right <= b_left
            or b_bottom <= b_top
        ):
            return {
                "ok": False,
                "error": "stroke_out_of_canvas_bounds",
                "points_drawn": 0,
                "total_points": len(parsed_points),
                "cancelled": False,
                "released": True,
                "start_xy": None,
                "end_xy": None,
                "dry_run": is_dry,
            }
        any_inside = any(
            b_left <= px <= b_right and b_top <= py <= b_bottom
            for px, py in parsed_points
        )
        if not any_inside:
            return {
                "ok": False,
                "error": "stroke_out_of_canvas_bounds",
                "points_drawn": 0,
                "total_points": len(parsed_points),
                "cancelled": False,
                "released": True,
                "start_xy": None,
                "end_xy": None,
                "dry_run": is_dry,
            }
        clamped_points = [
            (max(b_left, min(b_right, px)), max(b_top, min(b_bottom, py)))
            for px, py in parsed_points
        ]

    total = len(clamped_points)
    start_xy = [clamped_points[0][0], clamped_points[0][1]]
    end_xy = [clamped_points[-1][0], clamped_points[-1][1]]

    try:
        expected_hwnd_i = int(expected_hwnd or 0)
    except (TypeError, ValueError):
        expected_hwnd_i = 0

    if _canvas_stroke_cancelled(cancel_check):
        return {
            "ok": False,
            "error": "cancelled",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": True,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
            "dry_run": is_dry,
        }

    if not is_dry and not _canvas_focus_ok(expected_hwnd_i):
        return {
            "ok": False,
            "error": "focus_lost",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
            "dry_run": is_dry,
        }

    if not _canvas_point_guard_ok(point_guard, clamped_points[0][0], clamped_points[0][1]):
        return {
            "ok": False,
            "error": "point_guard_rejected",
            "points_drawn": 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": start_xy,
            "dry_run": is_dry,
        }

    if is_dry:
        drawn = 1
        last_xy = start_xy
        for idx in range(1, total):
            px, py = clamped_points[idx]
            if _canvas_stroke_cancelled(cancel_check):
                return {
                    "ok": False,
                    "error": "cancelled",
                    "points_drawn": drawn,
                    "total_points": total,
                    "cancelled": True,
                    "released": True,
                    "start_xy": start_xy,
                    "end_xy": last_xy,
                    "dry_run": True,
                }
            if not _canvas_point_guard_ok(point_guard, px, py):
                return {
                    "ok": False,
                    "error": "point_guard_rejected",
                    "points_drawn": drawn,
                    "total_points": total,
                    "cancelled": False,
                    "released": True,
                    "start_xy": start_xy,
                    "end_xy": last_xy,
                    "dry_run": True,
                }
            drawn = idx + 1
            last_xy = [px, py]
        return {
            "ok": True,
            "points_drawn": drawn,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": last_xy,
            "dry_run": True,
        }

    raw_delay = _coerce_finite_float(step_delay_s)
    delay_s = max(0.0, min(0.25, 0.004 if raw_delay is None else raw_delay))
    dispatched = _dispatch_canvas_stroke_points(
        clamped_points,
        step_delay_s=delay_s,
        cancel_check=cancel_check,
        expected_hwnd=expected_hwnd_i,
        point_guard=point_guard,
        event_bus=event_bus,
        label=str(label or "Dibujando"),
    )

    if isinstance(dispatched, dict):
        ok = bool(dispatched.get("ok", False))
        raw_drawn = dispatched.get("points_drawn", total if ok else 0)
        drawn_i = _coerce_finite_int(raw_drawn)
        points_drawn = max(0, min(total, drawn_i if drawn_i is not None else (total if ok else 0)))
        cancelled = bool(dispatched.get("cancelled", False))
        released = bool(dispatched.get("released", True))
        raw_end = dispatched.get("end_xy")
        if isinstance(raw_end, (list, tuple)) and len(raw_end) == 2:
            ex = _coerce_finite_int(raw_end[0])
            ey = _coerce_finite_int(raw_end[1])
            final_end = [ex, ey] if (ex is not None and ey is not None) else (end_xy if ok else start_xy)
        elif ok:
            final_end = end_xy
        elif points_drawn > 0:
            final_end = list(clamped_points[points_drawn - 1])
        else:
            final_end = start_xy
        result: dict[str, Any] = {
            "ok": ok,
            "points_drawn": points_drawn,
            "total_points": total,
            "cancelled": cancelled,
            "released": released,
            "start_xy": start_xy,
            "end_xy": final_end,
            "dry_run": False,
        }
        if dispatched.get("error"):
            result["error"] = str(dispatched["error"])
        return result

    if isinstance(dispatched, bool):
        return {
            "ok": dispatched,
            "points_drawn": total if dispatched else 0,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": end_xy if dispatched else start_xy,
            "dry_run": False,
        }

    if isinstance(dispatched, int):
        drawn = max(0, min(total, dispatched))
        ok = drawn == total
        return {
            "ok": ok,
            "points_drawn": drawn,
            "total_points": total,
            "cancelled": False,
            "released": True,
            "start_xy": start_xy,
            "end_xy": list(clamped_points[drawn - 1]) if drawn > 0 else start_xy,
            "dry_run": False,
        }

    return {
        "ok": False,
        "error": "dispatch_failed",
        "points_drawn": 0,
        "total_points": total,
        "cancelled": False,
        "released": True,
        "start_xy": start_xy,
        "end_xy": start_xy,
        "dry_run": False,
    }


_CANVAS_SHAPE_ALIASES: dict[str, str] = {
    "circle": "circle",
    "circulo": "circle",
    "circunferencia": "circle",
    "oval": "ellipse",
    "ovalo": "ellipse",
    "ellipse": "ellipse",
    "elipse": "ellipse",
    "line": "line",
    "linea": "line",
    "segment": "line",
    "segmento": "line",
    "arrow": "arrow",
    "flecha": "arrow",
    "rect": "rect",
    "rectangle": "rect",
    "rectangulo": "rect",
    "box": "rect",
    "caja": "rect",
    "square": "square",
    "cuadrado": "square",
    "triangle": "triangle",
    "triangulo": "triangle",
    "star": "star",
    "estrella": "star",
    "heart": "heart",
    "corazon": "heart",
    "arc": "arc",
    "arco": "arc",
    "clock": "clock",
    "reloj": "clock",
    "analog clock": "clock",
    "reloj analogico": "clock",
    "reloj de pared": "clock",
    "house": "house",
    "casa": "house",
    "casita": "house",
    "sun": "sun",
    "sol": "sun",
    "smiley": "smiley",
    "carita": "smiley",
    "cara feliz": "smiley",
    "carita feliz": "smiley",
    "smiley face": "smiley",
    "happy face": "smiley",
}

_CLOCK_TIME_STR_RE = re.compile(r"(\d{1,2})\s*:\s*(\d{2})(?:\s*:\s*(\d{2}))?")


def _normalize_canvas_shape_name(shape: str) -> str:
    raw = str(shape or "").strip().lower()
    if not raw:
        return ""
    decomposed = unicodedata.normalize("NFD", raw)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    collapsed = re.sub(r"[\s_\-]+", " ", stripped).strip()
    return _CANVAS_SHAPE_ALIASES.get(collapsed, "")


def _closed_ellipse_stroke(
    cx: int,
    cy: int,
    rx: float,
    ry: float,
    *,
    segments: int = 48,
) -> list[tuple[int, int]]:
    seg_n = max(8, min(180, int(segments)))
    pts: list[tuple[int, int]] = []
    for idx in range(seg_n):
        angle = -math.pi / 2.0 + (2.0 * math.pi * idx) / seg_n
        px = int(round(cx + rx * math.cos(angle)))
        py = int(round(cy + ry * math.sin(angle)))
        pts.append((px, py))
    pts.append(pts[0])
    return pts


def _parse_clock_time_params(cfg: dict[str, Any]) -> tuple[float, float, float | None]:
    raw_hour = cfg.get("hour", cfg.get("hours", cfg.get("hora")))
    raw_min = cfg.get("minute", cfg.get("minutes", cfg.get("minuto")))
    raw_sec = cfg.get("seconds", cfg.get("second", cfg.get("segundo")))

    parsed_hour = _coerce_finite_float(raw_hour)
    parsed_min = _coerce_finite_float(raw_min)
    parsed_sec = _coerce_finite_float(raw_sec)

    time_str = cfg.get("time_hint", cfg.get("time"))
    if isinstance(time_str, str) and (parsed_hour is None or parsed_min is None):
        match = _CLOCK_TIME_STR_RE.search(time_str)
        if match:
            if parsed_hour is None:
                parsed_hour = float(int(match.group(1)))
            if parsed_min is None:
                parsed_min = float(int(match.group(2)))
            if parsed_sec is None and match.group(3) is not None:
                parsed_sec = float(int(match.group(3)))

    if parsed_hour is None and parsed_min is None:
        hour_val = 10.0
        min_val = 10.0
    elif parsed_hour is not None and parsed_min is None:
        hour_val = parsed_hour
        min_val = 0.0
    elif parsed_hour is None and parsed_min is not None:
        hour_val = 10.0
        min_val = parsed_min
    else:
        hour_val = float(parsed_hour)
        min_val = float(parsed_min)

    style = str(cfg.get("style", "") or "").strip().lower()
    if parsed_sec is None and style == "swiss":
        parsed_sec = 30.0

    return hour_val % 12.0, min_val % 60.0, (parsed_sec % 60.0 if parsed_sec is not None else None)


def generate_canvas_shape_strokes(
    shape: str,
    cx: int,
    cy: int,
    rx: int,
    ry: int | None = None,
    *,
    params: dict[str, Any] | None = None,
) -> list[list[tuple[int, int]]]:
    """Generates pure deterministic pen-down canvas strokes for recognizable 2D shapes."""
    canonical = _normalize_canvas_shape_name(shape)
    if not canonical:
        return []

    cx_i = _coerce_finite_int(cx)
    cy_i = _coerce_finite_int(cy)
    rx_raw = _coerce_finite_int(rx)
    ry_raw = rx_raw if ry is None else _coerce_finite_int(ry)
    if cx_i is None or cy_i is None or rx_raw is None or ry_raw is None:
        return []

    cfg = dict(params) if isinstance(params, dict) else {}
    rx_i = max(1, abs(rx_raw))
    ry_i = max(1, abs(ry_raw))

    if canonical == "circle":
        seg = _coerce_finite_int(cfg.get("segments")) or 48
        r = min(rx_i, ry_i)
        return [_closed_ellipse_stroke(cx_i, cy_i, r, r, segments=seg)]

    if canonical == "ellipse":
        seg = _coerce_finite_int(cfg.get("segments")) or 48
        return [_closed_ellipse_stroke(cx_i, cy_i, rx_i, ry_i, segments=seg)]

    if canonical == "line":
        x1 = _coerce_finite_int(cfg.get("x1"))
        y1 = _coerce_finite_int(cfg.get("y1"))
        x2 = _coerce_finite_int(cfg.get("x2"))
        y2 = _coerce_finite_int(cfg.get("y2"))
        if x1 is not None and y1 is not None and x2 is not None and y2 is not None:
            return [[(x1, y1), (x2, y2)]]
        angle_deg = _coerce_finite_float(cfg.get("angle_deg"))
        if angle_deg is not None:
            rad = math.radians(angle_deg)
            p1 = (int(round(cx_i - rx_i * math.cos(rad))), int(round(cy_i - ry_i * math.sin(rad))))
            p2 = (int(round(cx_i + rx_i * math.cos(rad))), int(round(cy_i + ry_i * math.sin(rad))))
            return [[p1, p2]]
        return [[(cx_i - rx_i, cy_i), (cx_i + rx_i, cy_i)]]

    if canonical == "arrow":
        x1 = _coerce_finite_int(cfg.get("x1"))
        y1 = _coerce_finite_int(cfg.get("y1"))
        x2 = _coerce_finite_int(cfg.get("x2"))
        y2 = _coerce_finite_int(cfg.get("y2"))
        if x1 is not None and y1 is not None and x2 is not None and y2 is not None:
            p1, p2 = (x1, y1), (x2, y2)
        else:
            direction = str(cfg.get("direction", "") or "").strip().lower()
            angle_deg = _coerce_finite_float(cfg.get("angle_deg"))
            if direction in ("left", "izquierda"):
                p1, p2 = (cx_i + rx_i, cy_i), (cx_i - rx_i, cy_i)
            elif direction in ("up", "arriba"):
                p1, p2 = (cx_i, cy_i + ry_i), (cx_i, cy_i - ry_i)
            elif direction in ("down", "abajo"):
                p1, p2 = (cx_i, cy_i - ry_i), (cx_i, cy_i + ry_i)
            elif angle_deg is not None:
                rad = math.radians(angle_deg)
                p1 = (int(round(cx_i - rx_i * math.cos(rad))), int(round(cy_i - ry_i * math.sin(rad))))
                p2 = (int(round(cx_i + rx_i * math.cos(rad))), int(round(cy_i + ry_i * math.sin(rad))))
            else:
                p1, p2 = (cx_i - rx_i, cy_i), (cx_i + rx_i, cy_i)

        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 1.0:
            p2 = (p1[0] + max(10, rx_i), p1[1])
            dx = p2[0] - p1[0]
            dy = p2[1] - p1[1]
            length = math.hypot(dx, dy)
        theta = math.atan2(dy, dx)
        head_len = max(8.0, min(length * 0.35, min(rx_i, ry_i) * 0.9))
        spread = math.radians(30.0)
        w1 = (
            int(round(p2[0] - head_len * math.cos(theta - spread))),
            int(round(p2[1] - head_len * math.sin(theta - spread))),
        )
        w2 = (
            int(round(p2[0] - head_len * math.cos(theta + spread))),
            int(round(p2[1] - head_len * math.sin(theta + spread))),
        )
        return [[p1, p2], [w1, p2, w2]]

    if canonical in ("rect", "square"):
        hx = min(rx_i, ry_i) if canonical == "square" else rx_i
        hy = min(rx_i, ry_i) if canonical == "square" else ry_i
        return [
            [
                (cx_i - hx, cy_i - hy),
                (cx_i + hx, cy_i - hy),
                (cx_i + hx, cy_i + hy),
                (cx_i - hx, cy_i + hy),
                (cx_i - hx, cy_i - hy),
            ]
        ]

    if canonical == "triangle":
        return [
            [
                (cx_i, cy_i - ry_i),
                (cx_i + rx_i, cy_i + ry_i),
                (cx_i - rx_i, cy_i + ry_i),
                (cx_i, cy_i - ry_i),
            ]
        ]

    if canonical == "star":
        inner_raw = _coerce_finite_float(cfg.get("inner_ratio"))
        inner_ratio = max(0.15, min(0.85, 0.40 if inner_raw is None else inner_raw))
        r_out = min(rx_i, ry_i)
        pts: list[tuple[int, int]] = []
        for idx in range(10):
            angle = -math.pi / 2.0 + idx * (math.pi / 5.0)
            scale = 1.0 if idx % 2 == 0 else inner_ratio
            pts.append(
                (
                    int(round(cx_i + r_out * scale * math.cos(angle))),
                    int(round(cy_i + r_out * scale * math.sin(angle))),
                )
            )
        pts.append(pts[0])
        return [pts]

    if canonical == "heart":
        seg = max(20, min(120, _coerce_finite_int(cfg.get("segments")) or 40))
        raw_pts: list[tuple[float, float]] = []
        for idx in range(seg):
            t = (2.0 * math.pi * idx) / seg
            hx = 16.0 * (math.sin(t) ** 3)
            hy = -(
                13.0 * math.cos(t)
                - 5.0 * math.cos(2.0 * t)
                - 2.0 * math.cos(3.0 * t)
                - math.cos(4.0 * t)
            )
            raw_pts.append((hx, hy))
        min_x = min(p[0] for p in raw_pts)
        max_x = max(p[0] for p in raw_pts)
        min_y = min(p[1] for p in raw_pts)
        max_y = max(p[1] for p in raw_pts)
        mid_x = 0.5 * (min_x + max_x)
        mid_y = 0.5 * (min_y + max_y)
        half_x = max(1e-6, 0.5 * (max_x - min_x))
        half_y = max(1e-6, 0.5 * (max_y - min_y))
        pts = [
            (
                int(round(cx_i + ((hx - mid_x) / half_x) * rx_i)),
                int(round(cy_i + ((hy - mid_y) / half_y) * ry_i)),
            )
            for hx, hy in raw_pts
        ]
        pts.append(pts[0])
        return [pts]

    if canonical == "arc":
        start_deg = _coerce_finite_float(cfg.get("start_deg"))
        end_deg = _coerce_finite_float(cfg.get("end_deg"))
        s_deg = 0.0 if start_deg is None else start_deg
        e_deg = 180.0 if end_deg is None else end_deg
        span = abs(e_deg - s_deg)
        default_seg = max(12, min(72, int(round(span / 7.5)) if span > 0 else 12))
        seg = max(4, min(180, _coerce_finite_int(cfg.get("segments")) or default_seg))
        pts = []
        for idx in range(seg + 1):
            deg = s_deg + (e_deg - s_deg) * (idx / seg)
            rad = math.radians(deg)
            pts.append(
                (
                    int(round(cx_i + rx_i * math.cos(rad))),
                    int(round(cy_i + ry_i * math.sin(rad))),
                )
            )
        return [pts]

    if canonical == "clock":
        r = min(rx_i, ry_i)
        strokes: list[list[tuple[int, int]]] = []

        # Stroke 1: circular clock face (48 vertices closed).
        strokes.append(_closed_ellipse_stroke(cx_i, cy_i, r, r, segments=48))

        # Strokes 2..13: 12 crisp radial hour tick marks (longer at 12, 3, 6, 9).
        r_outer = r * 0.92
        for hour_idx in range(12):
            angle = -math.pi / 2.0 + (2.0 * math.pi * hour_idx) / 12.0
            r_inner = r * (0.76 if hour_idx in (0, 3, 6, 9) else 0.84)
            p_out = (int(round(cx_i + r_outer * math.cos(angle))), int(round(cy_i + r_outer * math.sin(angle))))
            p_in = (int(round(cx_i + r_inner * math.cos(angle))), int(round(cy_i + r_inner * math.sin(angle))))
            strokes.append([p_out, p_in])

        # Stroke 14: small center hub circle.
        r_hub = max(4, int(r * 0.05))
        strokes.append(_closed_ellipse_stroke(cx_i, cy_i, r_hub, r_hub, segments=16))

        # Strokes 15..16 (+ optional 17): hour, minute, and optional seconds hands.
        hour_val, min_val, sec_val = _parse_clock_time_params(cfg)
        hour_pos = (hour_val % 12.0) + (min_val / 60.0)
        hour_angle = -math.pi / 2.0 + (2.0 * math.pi * hour_pos) / 12.0
        hour_len = 0.52 * r
        strokes.append(
            [
                (cx_i, cy_i),
                (
                    int(round(cx_i + hour_len * math.cos(hour_angle))),
                    int(round(cy_i + hour_len * math.sin(hour_angle))),
                ),
            ]
        )

        min_angle = -math.pi / 2.0 + (2.0 * math.pi * min_val) / 60.0
        min_len = 0.76 * r
        strokes.append(
            [
                (cx_i, cy_i),
                (
                    int(round(cx_i + min_len * math.cos(min_angle))),
                    int(round(cy_i + min_len * math.sin(min_angle))),
                ),
            ]
        )

        if sec_val is not None:
            sec_angle = -math.pi / 2.0 + (2.0 * math.pi * sec_val) / 60.0
            sec_len = 0.84 * r
            strokes.append(
                [
                    (cx_i, cy_i),
                    (
                        int(round(cx_i + sec_len * math.cos(sec_angle))),
                        int(round(cy_i + sec_len * math.sin(sec_angle))),
                    ),
                ]
            )

        return strokes

    if canonical == "house":
        w = min(rx_i, ry_i)
        y_roof = cy_i - int(round(w * 0.12))
        y_base = cy_i + w
        x_body_l = cx_i - int(round(w * 0.78))
        x_body_r = cx_i + int(round(w * 0.78))
        x_eave_l = cx_i - w
        x_eave_r = cx_i + w

        body = [
            (x_body_l, y_roof),
            (x_body_r, y_roof),
            (x_body_r, y_base),
            (x_body_l, y_base),
            (x_body_l, y_roof),
        ]
        roof = [
            (x_eave_l, y_roof),
            (cx_i, cy_i - w),
            (x_eave_r, y_roof),
            (x_eave_l, y_roof),
        ]
        door_l = cx_i - int(round(w * 0.50))
        door_r = cx_i - int(round(w * 0.10))
        door_t = cy_i + int(round(w * 0.36))
        door = [
            (door_l, y_base),
            (door_l, door_t),
            (door_r, door_t),
            (door_r, y_base),
            (door_l, y_base),
        ]
        win_l = cx_i + int(round(w * 0.16))
        win_r = cx_i + int(round(w * 0.56))
        win_t = y_roof + int(round(w * 0.24))
        win_b = y_roof + int(round(w * 0.64))
        window = [
            (win_l, win_t),
            (win_r, win_t),
            (win_r, win_b),
            (win_l, win_b),
            (win_l, win_t),
        ]
        return [body, roof, door, window]

    if canonical == "sun":
        r = min(rx_i, ry_i)
        r_core = max(6, int(round(r * 0.48)))
        strokes = [_closed_ellipse_stroke(cx_i, cy_i, r_core, r_core, segments=48)]
        r_in = r * 0.62
        r_out = r * 1.0
        for idx in range(8):
            angle = (2.0 * math.pi * idx) / 8.0
            strokes.append(
                [
                    (int(round(cx_i + r_in * math.cos(angle))), int(round(cy_i + r_in * math.sin(angle)))),
                    (int(round(cx_i + r_out * math.cos(angle))), int(round(cy_i + r_out * math.sin(angle)))),
                ]
            )
        return strokes

    if canonical == "smiley":
        r = min(rx_i, ry_i)
        face = _closed_ellipse_stroke(cx_i, cy_i, r, r, segments=48)
        eye_dx = int(round(r * 0.34))
        eye_dy = int(round(r * 0.24))
        r_eye = max(3, int(round(r * 0.08)))
        left_eye = _closed_ellipse_stroke(cx_i - eye_dx, cy_i - eye_dy, r_eye, r_eye, segments=16)
        right_eye = _closed_ellipse_stroke(cx_i + eye_dx, cy_i - eye_dy, r_eye, r_eye, segments=16)
        smile_cy = cy_i + int(round(r * 0.04))
        r_smile = max(4, int(round(r * 0.56)))
        smile_pts: list[tuple[int, int]] = []
        smile_segs = 20
        for idx in range(smile_segs + 1):
            deg = 25.0 + (130.0 * idx) / smile_segs
            rad = math.radians(deg)
            smile_pts.append(
                (
                    int(round(cx_i + r_smile * math.cos(rad))),
                    int(round(smile_cy + r_smile * math.sin(rad))),
                )
            )
        return [face, left_eye, right_eye, smile_pts]

    return []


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
    "nova agent —",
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
    "camara": ("cámara", "camera", "webcam", "cámara web"),
    "cámara": ("cámara", "camera", "webcam", "cámara web"),
    "camera": ("camera", "cámara", "webcam"),
    "webcam": ("cámara", "camera", "webcam"),
    "camara web": ("cámara", "camera", "webcam"),
    "cámara web": ("cámara", "camera", "webcam"),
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
    r"^(?:por\s+favor\s+)?(?:abre|[aá]breme|abrir|activa|activar|act[ií]vame|enciende|encender|prende|prender|"
    r"enfoca|enfocar|inicia|iniciar|ejecuta|ejecutar|lanza|lanzar|mu[eé]strame|pasa\s+a)\s+",
    flags=re.IGNORECASE,
)

_DESKTOP_QUERY_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:la\s+|una\s+|mi\s+|tu\s+)?carpeta\s+(?:d(?:el|e)\s+)?|"
    r"(?:el\s+|un\s+|mi\s+)?directorio\s+(?:d(?:el|e)\s+)?|"
    r"(?:el|la|los|las|un|una|mi|mis|tu)\s+"
    r"(?:"
    r"(?:app|aplicaci[oó]n|aplicativo|programa|software|herramienta|ventana|acceso\s+directo)\s+"
    r"(?:(?:de\s+(?:(?:mi|tu|el)\s+)?escritorio|de\s+windows|nativ[oa]|independiente|oficial|local)\s+)*"
    r"(?:d(?:el|e)|a|llamad[oa])?\s*"
    r"|"
    r"panel\s+(?!de\s+control\b)(?:d(?:el|e)\s+)?"
    r"|"
    r"navegador\s+"
    r")?|"
    r"(?:app|aplicaci[oó]n|aplicativo|programa|software|herramienta|ventana|acceso\s+directo)\s+"
    r"(?:(?:de\s+(?:(?:mi|tu|el)\s+)?escritorio|de\s+windows|nativ[oa]|independiente|oficial|local)\s+)*"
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
        r"sin\s+(?:abrir|usar|entrar\s+(?:a|en)|pasar\s+por|iniciar|lanzar|utilizar|escribir|guardar|modificar|editar|crear|tocar|borrar|eliminar|cerrar|cambiar|hacer|enviar|ejecutar|teclear|pegar|poner|nada)\b.*|"
        r"sin\s+(?:el\s+)?(?:google\s+chrome|chrome|edge|microsoft\s+edge|firefox|brave|navegador)\b.*|"
        r"(?:y|pero)\s+no\s+(?:en\s+|dentro\s+d(?:el|e)\s+|como\s+|el\s+)?(?:navegador|google\s+chrome|chrome|edge|microsoft\s+edge|firefox|brave|web)\b.*|"
        r"(?:y|pero)\s+no\s+(?:escrib\w*|guard\w*|modif\w*|edit\w*|cre\w*|toqu\w*|toc\w*|borr\w*|elimin\w*|cierr\w*|cerr\w*|cambi\w*|hag\w*|envi\w*|ejecut\w*|abr\w*|us\w*|pon\w*|peg\w*|tecle\w*)\b.*|"
        r"no\s+(?:en|dentro\s+d(?:el|e)|mediante|por|v[ií]a)\s+(?:el\s+)?(?:navegador|google\s+chrome|chrome|edge|microsoft\s+edge|firefox|brave|web)\b.*|"
        r",\s*no\s+(?:google\s+chrome|chrome|edge|firefox|navegador)\b.*"
        r")|[,;:]\s*(?:(?:pero|y)\s+)?(?:"
        r"sin\s+\S+.*|"
        r"no\s+(?:escrib\w*|guard\w*|modif\w*|edit\w*|cre\w*|toqu\w*|toc\w*|borr\w*|elimin\w*|cierr\w*|cerr\w*|cambi\w*|hag\w*|envi\w*|ejecut\w*|abr\w*|us\w*|pon\w*|peg\w*|tecle\w*)\b.*|"
        r"without\s+\S+.*|"
        r"(?:don'?t|do\s+not)\s+\S+.*"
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
        r"(?:que\s+(?:aparece|est[aá]|se\s+encuentra|tengo|tienes|veo|ves)\s+)?(?:en|desde|d(?:el|e))\s+(?:(?:el|mi|tu)\s+)?escritorio(?:\s+de\s+windows(?:\s+1[01])?)?|"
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
_START_APPS_INDEX: tuple[tuple[str, str, str, str], ...] = ()
_START_APPS_CACHE_TS: float = 0.0
_START_APPS_CACHE_VALID: bool = False
_WINREG_APPS_CACHE: list[dict[str, str]] = []
_WINREG_APPS_INDEX: tuple[tuple[str, str, str, str], ...] = ()
_WINREG_APPS_CACHE_TS: float = 0.0
_WINREG_APPS_CACHE_VALID: bool = False

# Mtime-validated shortcut index caches (Desktop & Start Menu)
_SHORTCUT_INDEX_LOCK = threading.Lock()
# Windows NTFS updates directory mtimes on ~15.6 ms system timer ticks; avoid caching
# directories modified within the last 35 ms so rapid test/user writes are never stale.
_MTIME_RACY_GUARD_NS = 35_000_000
_DESKTOP_DIR_CACHE: dict[
    str,
    tuple[
        int,
        int,
        tuple[tuple[str, str, int, str, str], ...],
        dict[str, tuple[int, str, str]],
    ],
] = {}
_START_MENU_DIR_CACHE: dict[
    str,
    tuple[
        int,
        tuple[tuple[str, int], ...],
        tuple[tuple[str, str, str], ...],
        dict[str, str],
    ],
] = {}

_CSIDL_PERSONAL = 0x0005  # Documents / Documentos
_CSIDL_MYMUSIC = 0x000D  # Music / Música
_CSIDL_MYVIDEO = 0x000E  # Videos / Vídeos
_CSIDL_DESKTOPDIRECTORY = 0x0010  # User Desktop (follows OneDrive redirection)
_CSIDL_COMMON_DESKTOPDIRECTORY = 0x0019  # Public Desktop
_CSIDL_MYPICTURES = 0x0027  # Pictures / Imágenes
_ONEDRIVE_ENV_VARS: tuple[str, ...] = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")


def _fold_text(text: str) -> str:
    s = (text or "").strip().lower()
    if not s:
        return ""
    if s.isascii():
        return " ".join(s.split())
    nfkd = unicodedata.normalize("NFKD", s)
    no_acc = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return " ".join(no_acc.split())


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
    if re.fullmatch(r'[^\\/:]+\.(?:lnk|exe)', text, flags=re.IGNORECASE):
        text = Path(text).stem.strip()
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
    """Clears the cached StartApps, WinReg, Desktop, and Start Menu shortcut caches."""
    global _START_APPS_CACHE, _START_APPS_INDEX, _START_APPS_CACHE_TS, _START_APPS_CACHE_VALID
    global _WINREG_APPS_CACHE, _WINREG_APPS_INDEX, _WINREG_APPS_CACHE_TS, _WINREG_APPS_CACHE_VALID
    with _START_APPS_LOCK:
        _START_APPS_CACHE = []
        _START_APPS_INDEX = ()
        _START_APPS_CACHE_TS = 0.0
        _START_APPS_CACHE_VALID = False
        _WINREG_APPS_CACHE = []
        _WINREG_APPS_INDEX = ()
        _WINREG_APPS_CACHE_TS = 0.0
        _WINREG_APPS_CACHE_VALID = False
    with _SHORTCUT_INDEX_LOCK:
        _DESKTOP_DIR_CACHE.clear()
        _START_MENU_DIR_CACHE.clear()


def _index_start_apps(items: list[dict[str, str]]) -> tuple[tuple[str, str, str, str], ...]:
    """Pre-folds StartApps/UWP records for sub-millisecond repeated matching."""
    indexed: list[tuple[str, str, str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        app_id = str(item.get("AppID") or item.get("app_id") or item.get("appid") or "").strip()
        if not app_id:
            continue
        app_id_low = app_id.lower()
        if app_id_low.startswith(("http://", "https://")) or app_id_low.endswith(_NON_APP_START_EXTS):
            continue
        indexed.append((_fold_text(name), _fold_text(app_id), app_id, app_id_low))
    return tuple(indexed)


def _get_cached_start_apps_index_if_valid() -> tuple[tuple[str, str, str, str], ...] | None:
    """Returns pre-folded StartApps index if valid and within TTL, else None."""
    if os.name != "nt":
        return None
    now = time.monotonic()
    with _START_APPS_LOCK:
        if _START_APPS_CACHE_VALID and (now - _START_APPS_CACHE_TS) < _START_APPS_CACHE_TTL_S:
            return _START_APPS_INDEX
    return None


def _get_cached_winreg_apps_index_if_valid() -> tuple[tuple[str, str, str, str], ...] | None:
    """Returns pre-folded WinReg UWP index if valid and within TTL, else None."""
    if os.name != "nt":
        return None
    now = time.monotonic()
    with _START_APPS_LOCK:
        if _WINREG_APPS_CACHE_VALID and (now - _WINREG_APPS_CACHE_TS) < _START_APPS_CACHE_TTL_S:
            return _WINREG_APPS_INDEX
    return None


def _discover_uwp_apps_from_winreg() -> list[dict[str, str]]:
    """Fast (<35ms) Windows registry scan of MSIX/UWP apps with human-readable DisplayNames."""
    global _WINREG_APPS_CACHE, _WINREG_APPS_INDEX, _WINREG_APPS_CACHE_TS, _WINREG_APPS_CACHE_VALID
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

    indexed = _index_start_apps(discovered)
    with _START_APPS_LOCK:
        _WINREG_APPS_CACHE = [dict(item) for item in discovered]
        _WINREG_APPS_INDEX = indexed
        _WINREG_APPS_CACHE_TS = time.monotonic()
        _WINREG_APPS_CACHE_VALID = True
    return discovered


def _list_windows_start_apps(*, refresh: bool = False) -> list[dict[str, str]]:
    """Lists installed Windows Start Menu / UWP / MSIX apps via Get-StartApps with a 60s TTL cache."""
    global _START_APPS_CACHE, _START_APPS_INDEX, _START_APPS_CACHE_TS, _START_APPS_CACHE_VALID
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

    indexed = _index_start_apps(cleaned_items)
    with _START_APPS_LOCK:
        _START_APPS_CACHE = [dict(item) for item in cleaned_items]
        _START_APPS_INDEX = indexed
        _START_APPS_CACHE_TS = time.monotonic()
        _START_APPS_CACHE_VALID = True
    return cleaned_items


def _is_junk_candidate(stem_folded: str, norm_folded: str) -> bool:
    if ("jarvis" in stem_folded and "jarvis" not in norm_folded) or (
        (stem_folded == "nova" or stem_folded.startswith("nova ")) and "nova" not in norm_folded
    ):
        return True
    return any(tok in stem_folded and tok not in norm_folded for tok in _JUNK_APP_TOKENS)


def _precompute_folded_hints(hints: list[str]) -> list[tuple[str, list[str], int]]:
    out: list[tuple[str, list[str], int]] = []
    for idx, hint in enumerate(hints):
        hint_f = _fold_text(hint)
        if not hint_f:
            continue
        out.append((hint_f, _TOKEN_RE.findall(hint_f), min(200, idx * 25)))
    return out


def _score_folded_candidate(cand_f: str, precomputed_hints: list[tuple[str, list[str], int]]) -> int:
    if not cand_f:
        return 0
    cand_tokens: list[str] | None = None
    best = 0
    for hint_f, hint_tokens, penalty in precomputed_hints:
        score = 0
        if cand_f == hint_f:
            score = 1000
        elif cand_f.startswith(hint_f + " ") or cand_f.startswith(hint_f + ".") or cand_f.startswith(hint_f + "-"):
            score = 850
        elif f" {hint_f} " in f" {cand_f} ":
            score = 800
        else:
            if hint_tokens and all(tok in cand_f for tok in hint_tokens):
                if cand_tokens is None:
                    cand_tokens = _TOKEN_RE.findall(cand_f)
                if all(tok in cand_tokens for tok in hint_tokens):
                    score = 650 + len(hint_tokens) * 30 - min(100, len(cand_tokens) * 5)
            if score == 0:
                if len(hint_f) >= 4 and cand_f.startswith(hint_f):
                    score = 500
                elif len(hint_f) >= 5 and hint_f in cand_f:
                    score = 350
        if score > 0:
            best = max(best, max(1, score - penalty))
    return best


def _score_candidate_text(cand_text: str, hints: list[str]) -> int:
    cand_f = _fold_text(cand_text)
    if not cand_f:
        return 0
    return _score_folded_candidate(cand_f, _precompute_folded_hints(hints))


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
                "nova agent —",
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


def _select_best_start_app_indexed(
    indexed_apps: tuple[tuple[str, str, str, str], ...],
    precomputed_hints: list[tuple[str, list[str], int]],
    norm_f: str,
) -> tuple[int, str] | None:
    """Scores pre-folded StartApps/UWP entries and returns (score, app_id) for the best match."""
    if not precomputed_hints or not indexed_apps:
        return None
    best: tuple[int, int, str] | None = None
    for name_f, appid_f, app_id, app_id_low in indexed_apps:
        if name_f and _is_junk_candidate(name_f, norm_f):
            continue
        if "_crx_" in app_id_low and "chrome" not in norm_f:
            continue
        s_name = _score_folded_candidate(name_f, precomputed_hints) if name_f else 0
        s_appid = _score_folded_candidate(appid_f, precomputed_hints)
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


def _select_best_start_app(
    start_apps: list[dict[str, str]],
    hints: list[str],
    norm_f: str,
) -> tuple[int, str] | None:
    """Scores StartApps/UWP entries by Name and AppID and returns (score, app_id) for the best match."""
    precomputed_hints = _precompute_folded_hints(hints)
    if not precomputed_hints:
        return None
    return _select_best_start_app_indexed(_index_start_apps(start_apps), precomputed_hints, norm_f)


def _windows_shgetfolderpath(csidl: int) -> Path | None:
    """Queries Win32 SHGetFolderPathW for an authoritative Windows Known Folder path."""
    if os.name != "nt":
        return None
    try:
        shell = ctypes.windll.shell32
        buf = ctypes.create_unicode_buffer(32768)
        if shell.SHGetFolderPathW(None, int(csidl), None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _windows_known_desktop_paths() -> list[Path]:
    """Windows' actual desktop paths, including redirected/OneDrive desktops."""
    if os.name != "nt":
        return []
    out: list[Path] = []
    # CSIDL_DESKTOPDIRECTORY (0x10) and CSIDL_COMMON_DESKTOPDIRECTORY (0x19).
    for folder in (_CSIDL_DESKTOPDIRECTORY, _CSIDL_COMMON_DESKTOPDIRECTORY):
        path = _windows_shgetfolderpath(folder)
        if path is not None:
            out.append(path)
    return out


def _onedrive_root_paths() -> list[Path]:
    """Returns deduplicated candidate OneDrive roots from Windows environment variables and USERPROFILE."""
    roots: list[Path] = []
    seen_raw: set[str] = set()
    candidates: list[Path] = []
    for env_name in _ONEDRIVE_ENV_VARS:
        val = os.environ.get(env_name, "").strip()
        if val:
            candidates.append(Path(val))
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if user_profile:
        candidates.append(Path(user_profile) / "OneDrive")
    for cand in candidates:
        key = os.path.normcase(os.path.normpath(str(cand)))
        if key not in seen_raw:
            seen_raw.add(key)
            roots.append(cand)
    return roots


def _desktop_search_paths() -> list[Path]:
    """
    Returns existing Desktop directories in strict priority order:
    1) Authoritative Windows Known Folders (SHGetFolderPathW CSIDL 0x10 / 0x19)
    2) OneDrive Desktop / Escritorio locations (OneDrive, OneDriveCommercial, OneDriveConsumer, USERPROFILE\\OneDrive)
    3) Fallback %USERPROFILE%\\Desktop and %PUBLIC%\\Desktop
    Deduplicated by resolved normcase path.
    """
    paths: list[Path] = list(_windows_known_desktop_paths())
    for od_root in _onedrive_root_paths():
        paths.append(od_root / "Desktop")
        paths.append(od_root / "Escritorio")
    for name in ("USERPROFILE", "PUBLIC"):
        value = os.environ.get(name, "").strip()
        if value:
            paths.append(Path(value) / "Desktop")
    seen_raw: set[str] = set()
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        raw_key = os.path.normcase(os.path.normpath(str(path)))
        if raw_key in seen_raw:
            continue
        seen_raw.add(raw_key)
        try:
            if not path.is_dir():
                continue
            key = os.path.normcase(str(path.resolve()))
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _get_desktop_dir_index(
    desk_dir: Path,
) -> tuple[tuple[tuple[str, str, int, str, str], ...], dict[str, tuple[int, str, str]]]:
    """
    Returns an mtime-validated cached snapshot of direct `.lnk`/`.exe` files in `desk_dir`.
    Automatically invalidates when `desk_dir`'s `st_mtime_ns` changes or on `clear_start_apps_cache()`.
    """
    dir_str = str(desk_dir)
    cache_key = os.path.normcase(dir_str)
    try:
        cur_mtime_ns = os.stat(dir_str).st_mtime_ns
    except OSError:
        return (), {}

    now_ns = time.time_ns()
    with _SHORTCUT_INDEX_LOCK:
        cached = _DESKTOP_DIR_CACHE.get(cache_key)
    if cached is not None:
        cached_mtime_ns, captured_ns, cached_entries, cached_exact = cached
        if (
            cached_mtime_ns == cur_mtime_ns
            and (captured_ns - cached_mtime_ns) >= _MTIME_RACY_GUARD_NS
            and (now_ns - cur_mtime_ns) >= _MTIME_RACY_GUARD_NS
        ):
            return cached_entries, cached_exact

    raw_items: list[tuple[str, str, str, int, str, str]] = []
    try:
        with os.scandir(dir_str) as it:
            for entry in it:
                name = entry.name
                dot_idx = name.rfind(".")
                if dot_idx <= 0:
                    continue
                ext = name[dot_idx:].lower()
                if ext not in (".lnk", ".exe"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                stem = name[:dot_idx]
                stem_f = _fold_text(stem)
                kind = "exe" if ext == ".exe" else "lnk"
                tie = 1 if ext == ".lnk" else 0
                raw_items.append((name.casefold(), stem, stem_f, tie, kind, entry.path))
    except OSError:
        return (), {}

    raw_items.sort(key=lambda item: item[0])
    entries = tuple((stem, stem_f, tie, kind, full_path) for _cf, stem, stem_f, tie, kind, full_path in raw_items)
    exact_by_folded: dict[str, tuple[int, str, str]] = {}
    for _stem, stem_f, tie, kind, full_path in entries:
        if not stem_f:
            continue
        prev = exact_by_folded.get(stem_f)
        if prev is None or tie > prev[0]:
            exact_by_folded[stem_f] = (tie, kind, full_path)

    captured_ns = time.time_ns()
    with _SHORTCUT_INDEX_LOCK:
        _DESKTOP_DIR_CACHE[cache_key] = (cur_mtime_ns, captured_ns, entries, exact_by_folded)
    return entries, exact_by_folded


def _get_start_menu_root_index(
    sm_root: Path,
) -> tuple[tuple[tuple[str, str, str], ...], dict[str, str]]:
    """
    Returns an mtime-validated cached recursive snapshot of `.lnk` shortcuts under `sm_root`.
    Validates every subdirectory's `st_mtime_ns` and invalidates immediately on any change.
    """
    root_str = str(sm_root)
    cache_key = os.path.normcase(root_str)
    now_ns = time.time_ns()

    with _SHORTCUT_INDEX_LOCK:
        cached = _START_MENU_DIR_CACHE.get(cache_key)
    if cached is not None:
        captured_ns, dir_mtimes, cached_entries, cached_exact = cached
        valid = True
        for dpath, prev_mtime_ns in dir_mtimes:
            try:
                cur_mtime_ns = os.stat(dpath).st_mtime_ns
            except OSError:
                valid = False
                break
            if (
                cur_mtime_ns != prev_mtime_ns
                or (captured_ns - prev_mtime_ns) < _MTIME_RACY_GUARD_NS
                or (now_ns - cur_mtime_ns) < _MTIME_RACY_GUARD_NS
            ):
                valid = False
                break
        if valid:
            return cached_entries, cached_exact

    dir_mtimes_list: list[tuple[str, int]] = []
    entries_list: list[tuple[str, str, str]] = []
    exact_by_folded: dict[str, str] = {}

    def _scan_dir(dpath: str) -> None:
        try:
            st_mtime = os.stat(dpath).st_mtime_ns
        except OSError:
            return
        dir_mtimes_list.append((dpath, st_mtime))
        subdirs: list[str] = []
        try:
            with os.scandir(dpath) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            subdirs.append(entry.path)
                            continue
                        name = entry.name
                        if not name.lower().endswith(".lnk"):
                            continue
                        if not entry.is_file():
                            continue
                    except OSError:
                        continue
                    stem = name[:-4]
                    stem_f = _fold_text(stem)
                    entries_list.append((stem, stem_f, entry.path))
                    if stem_f and stem_f not in exact_by_folded:
                        exact_by_folded[stem_f] = entry.path
        except OSError:
            return
        for sd in subdirs:
            _scan_dir(sd)

    _scan_dir(root_str)
    entries = tuple(entries_list)
    dir_mtimes = tuple(dir_mtimes_list)
    captured_ns = time.time_ns()
    with _SHORTCUT_INDEX_LOCK:
        _START_MENU_DIR_CACHE[cache_key] = (captured_ns, dir_mtimes, entries, exact_by_folded)
    return entries, exact_by_folded


_DEFAULT_OS_STARTFILE = getattr(os, "startfile", None)

_PROTOCOL_APP_ALIASES: dict[str, str] = {
    "camara": "microsoft.windows.camera:",
    "cámara": "microsoft.windows.camera:",
    "camera": "microsoft.windows.camera:",
    "webcam": "microsoft.windows.camera:",
    "camara web": "microsoft.windows.camera:",
    "cámara web": "microsoft.windows.camera:",
}
_ALLOWED_PROTOCOL_URIS: frozenset[str] = frozenset(_PROTOCOL_APP_ALIASES.values())
_CAMERA_DEVICE_SUFFIX_RE = re.compile(
    r"(?:\s+(?:de\s+mi|del|de\s+la|de\s+este|de\s+esta)\s+"
    r"(?:ordenador|pc|laptop|port[aá]til|computador[a]?|equipo|m[aá]quina|compu))?"
    r"(?:\s+(?:porque|para\s+que)\b.*)?$",
    flags=re.IGNORECASE,
)


def resolve_protocol_app_uri(app_name: str) -> str | None:
    """Resolves allowlisted Windows protocol app aliases (e.g. Cámara/Webcam -> `microsoft.windows.camera:`)."""
    cleaned = normalize_desktop_app_query(app_name)
    raw_cand = cleaned or str(app_name or "").strip()
    if not raw_cand:
        return None
    direct_low = re.sub(r"\s+", " ", raw_cand.strip().lower())
    if direct_low in _PROTOCOL_APP_ALIASES:
        return _PROTOCOL_APP_ALIASES[direct_low]
    folded = _fold_text(direct_low)
    if folded in _PROTOCOL_APP_ALIASES:
        return _PROTOCOL_APP_ALIASES[folded]
    stripped = _CAMERA_DEVICE_SUFFIX_RE.sub("", folded).strip(" \t\r\n.,:;!?")
    if stripped in _PROTOCOL_APP_ALIASES:
        return _PROTOCOL_APP_ALIASES[stripped]
    return None


def _is_visual_stopped_or_paused() -> bool:
    """Checks cancellation plus visual STOP/Pause state without circular import side-effects."""
    if visual_input_cancelled():
        return True
    try:
        import sys

        vis = sys.modules.get("jarvis.tools.visual_agent")
        if vis is not None:
            stop_fn = getattr(vis, "is_visual_safety_stop_set", None)
            pause_fn = getattr(vis, "is_visual_pause_set", None)
            if (callable(stop_fn) and bool(stop_fn())) or (callable(pause_fn) and bool(pause_fn())):
                return True
    except Exception:
        pass
    return False


def _launch_protocol_uri(uri: str) -> bool:
    """Launches an allowlisted Windows protocol URI (e.g. `microsoft.windows.camera:`). Patchable seam for tests."""
    clean = str(uri or "").strip()
    if not clean or clean not in _ALLOWED_PROTOCOL_URIS:
        return False
    if os.name != "nt" or _is_visual_stopped_or_paused():
        return False
    cur_startfile = getattr(os, "startfile", None)
    if (
        os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        and cur_startfile is _DEFAULT_OS_STARTFILE
    ):
        return False
    if not callable(cur_startfile):
        return False
    cur_startfile(clean)
    return True


def open_application(app_name: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Opens a native Windows protocol alias (e.g. Camera) or installed app, strictly respecting STOP/Pause."""
    raw = str(app_name or "").strip()
    cleaned = normalize_desktop_app_query(raw) or raw
    if not cleaned:
        return {"ok": False, "verified": False, "error": "Debes indicar el nombre de la aplicación."}
    if _is_visual_stopped_or_paused():
        return {
            "ok": False,
            "verified": False,
            "blocked": True,
            "app": cleaned,
            "error": "Acción bloqueada porque NOVA está detenida o en pausa.",
        }
    proto_uri = resolve_protocol_app_uri(cleaned)
    if proto_uri:
        launched = True if dry_run else bool(_launch_protocol_uri(proto_uri))
        return {
            "ok": launched,
            "verified": launched,
            "mode": "launched_protocol_app",
            "app": cleaned,
            "target_kind": "protocol",
            "protocol_uri": proto_uri,
            "executable": proto_uri,
            "dry_run": dry_run,
        }
    target = _resolve_installed_app_launch_target(cleaned)
    if target is None:
        return {
            "ok": False,
            "verified": False,
            "found": False,
            "app": cleaned,
            "error": f"No se encontró la aplicación '{cleaned}'.",
        }
    kind, path = target
    if not dry_run and os.name == "nt":
        if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
            return {
                "ok": False,
                "verified": False,
                "blocked": True,
                "app": cleaned,
                "target_kind": kind,
                "executable": path,
                "error": "Lanzamiento real bloqueado en modo offscreen.",
            }
        try:
            if kind == "lnk":
                os.startfile(path)
            elif kind == "appx":
                subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{path}"], shell=False)
            else:
                subprocess.Popen([path], shell=False)
        except OSError as exc:
            return {
                "ok": False,
                "verified": False,
                "app": cleaned,
                "error": f"No se pudo iniciar '{cleaned}': {type(exc).__name__}",
            }
    return {
        "ok": True,
        "verified": True,
        "mode": "launched_application",
        "app": cleaned,
        "target_kind": kind,
        "executable": path,
        "dry_run": dry_run,
    }


def _resolve_installed_app_launch_target(
    app_name: str,
    *,
    start_apps_override: list[dict[str, str]] | None = None,
) -> tuple[str, str] | None:
    """Resolves a local executable, Desktop/Start Menu shortcut, protocol alias, or Windows StartApp target."""
    proto_uri = resolve_protocol_app_uri(app_name)
    if proto_uri:
        return ("protocol", proto_uri)
    cleaned = normalize_desktop_app_query(app_name)
    norm = re.sub(r"\s+", " ", (cleaned or "").strip().lower())
    if not norm:
        return None
    norm_f = _fold_text(norm)
    hints = _build_app_hints(norm)
    precomputed_hints = _precompute_folded_hints(hints)

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    prog_files = os.environ.get("PROGRAMFILES", "").strip()
    prog_files_x86 = os.environ.get("PROGRAMFILES(X86)", "").strip()
    sys_root = os.environ.get("SYSTEMROOT", "").strip() or "C:\\Windows"

    def _p(base: str, *parts: str) -> str:
        return str(Path(base).joinpath(*parts)) if base else ""

    direct_system_exes: dict[str, tuple[str, ...]] = {
        "notepad": (_p(sys_root, "System32", "notepad.exe"),),
        "bloc de notas": (_p(sys_root, "System32", "notepad.exe"),),
        "calculadora": (_p(sys_root, "System32", "calc.exe"),),
        "calculator": (_p(sys_root, "System32", "calc.exe"),),
        "calc": (_p(sys_root, "System32", "calc.exe"),),
        "taskmgr": (_p(sys_root, "System32", "Taskmgr.exe"),),
        "administrador de tareas": (_p(sys_root, "System32", "Taskmgr.exe"),),
        "panel de control": (_p(sys_root, "System32", "control.exe"),),
        "cmd": (_p(sys_root, "System32", "cmd.exe"),),
        "powershell": (_p(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),),
        "paint": (_p(sys_root, "System32", "mspaint.exe"),),
        "mspaint": (_p(sys_root, "System32", "mspaint.exe"),),
    }

    # 0) Fast path for built-in Windows system executables: check only for an exact Desktop
    # `.lnk`/`.exe` override (O(1) stat per desktop dir, no full Desktop scan on cold start),
    # then immediately return the System32 executable.
    direct_sys_cands = direct_system_exes.get(norm) or direct_system_exes.get(norm_f)
    if direct_sys_cands:
        desk_dirs = _desktop_search_paths()
        for ext, kind in ((".lnk", "lnk"), (".exe", "exe")):
            for desk_dir in desk_dirs:
                override_path = desk_dir / f"{norm_f}{ext}"
                if override_path.is_file():
                    return (kind, str(override_path))
        for cand in direct_sys_cands:
            if cand and os.path.isfile(cand):
                return ("exe", cand)
    else:
        desk_dirs = _desktop_search_paths()

    # 1) O(1) exact Desktop override lookup using mtime-validated Desktop index.
    # Preserves `.lnk` over `.exe` preference and shell folder priority (Known Folder > OneDrive > Fallback).
    desktop_indices: list[
        tuple[tuple[tuple[str, str, int, str, str], ...], dict[str, tuple[int, str, str]]]
    ] = []
    best_exact_desktop: tuple[int, str, str] | None = None
    for desk_dir in desk_dirs:
        idx_entry = _get_desktop_dir_index(desk_dir)
        desktop_indices.append(idx_entry)
        cand_exact = idx_entry[1].get(norm_f)
        if cand_exact is not None and (best_exact_desktop is None or cand_exact[0] > best_exact_desktop[0]):
            best_exact_desktop = cand_exact
            if best_exact_desktop[0] == 1:
                return (best_exact_desktop[1], best_exact_desktop[2])
    if best_exact_desktop is not None:
        return (best_exact_desktop[1], best_exact_desktop[2])

    # 2) Direct known executables (<0.5 ms) — avoids scanning Desktop/Start Menu when no exact Desktop override exists.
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
    }
    for cand in known_exes.get(norm) or known_exes.get(norm_f) or ():
        if cand and os.path.isfile(cand):
            return ("exe", cand)

    # 3) Fuzzy match over cached Desktop entries (zero extra filesystem I/O).
    best_desktop: tuple[int, int, str, str] | None = None
    for entries, _exact_map in desktop_indices:
        for _stem, stem_f, tie, kind, full_path in entries:
            if _is_junk_candidate(stem_f, norm_f):
                continue
            sc = _score_folded_candidate(stem_f, precomputed_hints)
            if sc <= 0:
                continue
            cand_tuple = (sc, tie, kind, full_path)
            if best_desktop is None or cand_tuple[:2] > best_desktop[:2]:
                best_desktop = cand_tuple
    if best_desktop is not None:
        return (best_desktop[2], best_desktop[3])

    # 4) Start Menu Programs scan (.lnk) using mtime-validated recursive index cache.
    best_start_menu: tuple[int, str] | None = None
    for env_key in ("APPDATA", "PROGRAMDATA"):
        env_val = os.environ.get(env_key, "").strip()
        if not env_val:
            continue
        sm_root = Path(env_val) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not sm_root.is_dir():
            continue
        entries, exact_map = _get_start_menu_root_index(sm_root)
        exact_sm = exact_map.get(norm_f)
        if exact_sm is not None:
            return ("lnk", exact_sm)
        for _stem, stem_f, full_path in entries:
            if _is_junk_candidate(stem_f, norm_f):
                continue
            sc = _score_folded_candidate(stem_f, precomputed_hints)
            if sc <= 0:
                continue
            if best_start_menu is None or sc > best_start_menu[0]:
                best_start_menu = (sc, full_path)
    if best_start_menu is not None:
        return ("lnk", best_start_menu[1])

    # 5) PATH executables (.exe) & LocalAppData\Programs
    for h in hints:
        if len(h) < 3 or ("." in h and not h.endswith(".exe")):
            continue
        query_exe = h if h.endswith(".exe") else f"{h}.exe"
        exe_cand = shutil.which(query_exe)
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

    # 6) Windows StartApps / UWP / MSIX discovery (override -> cached StartApps -> fast winreg -> Get-StartApps)
    if start_apps_override is not None:
        best_override = _select_best_start_app(list(start_apps_override), hints, norm_f)
        return ("appx", best_override[1]) if best_override is not None else None

    cached_start_index = _get_cached_start_apps_index_if_valid()
    if cached_start_index is not None:
        best_cached = _select_best_start_app_indexed(cached_start_index, precomputed_hints, norm_f)
        if best_cached is not None:
            return ("appx", best_cached[1])

    cached_winreg_index = _get_cached_winreg_apps_index_if_valid()
    if cached_winreg_index is not None:
        best_reg = _select_best_start_app_indexed(cached_winreg_index, precomputed_hints, norm_f)
        if best_reg is not None and best_reg[0] >= 650:
            return ("appx", best_reg[1])
    else:
        winreg_apps = _discover_uwp_apps_from_winreg()
        if winreg_apps:
            best_reg = _select_best_start_app(winreg_apps, hints, norm_f)
            if best_reg is not None and best_reg[0] >= 650:
                return ("appx", best_reg[1])

    if cached_start_index is None:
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


_KNOWN_USER_FOLDER_CSIDLS: dict[str, int] = {
    "Escritorio": _CSIDL_DESKTOPDIRECTORY,
    "Documentos": _CSIDL_PERSONAL,
    "Imágenes": _CSIDL_MYPICTURES,
    "Música": _CSIDL_MYMUSIC,
    "Videos": _CSIDL_MYVIDEO,
}


def _resolve_known_user_folder_path(label_es: str, sub_en: str) -> Path:
    """
    Resolves a Windows known user folder honoring:
    1) Authoritative Windows Known Folders (`SHGetFolderPathW`, including OneDrive-redirected paths)
    2) OneDrive-redirected environment paths (English & Spanish folder names)
    3) Fallback `%USERPROFILE%` / `Path.home()` subdirectories.
    """
    if label_es == "Escritorio":
        for known_desk in _windows_known_desktop_paths():
            try:
                if known_desk.is_dir():
                    return known_desk
            except OSError:
                continue
    else:
        csidl = _KNOWN_USER_FOLDER_CSIDLS.get(label_es)
        if csidl is not None:
            known_path = _windows_shgetfolderpath(csidl)
            if known_path is not None:
                try:
                    if known_path.is_dir():
                        return known_path
                except OSError:
                    pass

    folded_es = _fold_text(label_es).title()
    sub_candidates: list[str] = []
    for sub in (sub_en, label_es, folded_es):
        if sub and sub not in sub_candidates:
            sub_candidates.append(sub)

    for od_root in _onedrive_root_paths():
        for sub in sub_candidates:
            cand = od_root / sub
            try:
                if cand.is_dir():
                    return cand
            except OSError:
                continue

    user_profile = os.environ.get("USERPROFILE", "").strip()
    home = Path(user_profile) if user_profile else Path.home()
    for sub in sub_candidates:
        cand = home / sub
        try:
            if cand.exists():
                return cand
        except OSError:
            continue
    return home / sub_en


def _open_or_focus_known_folder(
    norm_key: str,
    wins: list[dict[str, Any]],
    *,
    dry_run: bool,
    has_override: bool,
) -> dict[str, Any] | None:
    key = norm_key if norm_key in _KNOWN_USER_FOLDERS else _fold_text(norm_key)
    if key not in _KNOWN_USER_FOLDERS:
        return None
    label_es, sub_en = _KNOWN_USER_FOLDERS[key]
    folder_path = _resolve_known_user_folder_path(label_es, sub_en)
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


_CALC_BUTTON_MAP: dict[str, tuple[str, tuple[str, ...]]] = {
    "0": ("num0Button", ("Cero", "Zero", "0")),
    "1": ("num1Button", ("Uno", "One", "1")),
    "2": ("num2Button", ("Dos", "Two", "2")),
    "3": ("num3Button", ("Tres", "Three", "3")),
    "4": ("num4Button", ("Cuatro", "Four", "4")),
    "5": ("num5Button", ("Cinco", "Five", "5")),
    "6": ("num6Button", ("Seis", "Six", "6")),
    "7": ("num7Button", ("Siete", "Seven", "7")),
    "8": ("num8Button", ("Ocho", "Eight", "8")),
    "9": ("num9Button", ("Nueve", "Nine", "9")),
    ".": ("decimalSeparatorButton", ("Separador decimal", "Decimal separator", ".", ",")),
    "+": ("plusButton", ("Más", "Mas", "Plus", "+")),
    "-": ("minusButton", ("Menos", "Minus", "-")),
    "*": ("multiplyButton", ("Multiplicar por", "Multiply by", "Por", "*")),
    "/": ("divideButton", ("Dividir por", "Divide by", "/")),
    "=": ("equalButton", ("Igual a", "Equals", "=")),
    "C": ("clearButton", ("Borrar", "Clear", "Limpiar", "Clear entry", "Borrar entrada")),
    "CE": ("clearEntryButton", ("Borrar entrada", "Clear entry", "CE")),
    "(": ("openParenthesisButton", ("Paréntesis abierto", "Open parenthesis", "(")),
    ")": ("closeParenthesisButton", ("Paréntesis cerrado", "Close parenthesis", ")")),
}

_CALC_EXPR_PHRASE_REPLACERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bmultiplicad[oa]\s+por\b", flags=re.IGNORECASE), " * "),
    (re.compile(r"\bdividid[oa]\s+(?:entre|por)\b", flags=re.IGNORECASE), " / "),
    (re.compile(r"\bdivided\s+by\b", flags=re.IGNORECASE), " / "),
    (re.compile(r"\bmultiplied\s+by\b", flags=re.IGNORECASE), " * "),
    (re.compile(r"\b(?:por|times)\b", flags=re.IGNORECASE), " * "),
    (re.compile(r"\bentre\b", flags=re.IGNORECASE), " / "),
    (re.compile(r"\b(?:m[aá]s|plus)\b", flags=re.IGNORECASE), " + "),
    (re.compile(r"\b(?:menos|minus)\b", flags=re.IGNORECASE), " - "),
    (re.compile(r"[×·]"), " * "),
    (re.compile(r"÷"), " / "),
    (re.compile(r"[−–]"), " - "),
    (re.compile(r"(?<=\d)\s*[xX]\s*(?=\d)"), " * "),
)

_CALC_EXPR_EXTRACT_RE = re.compile(r"[\d(][\d\s.,+\-*/()]*\d(?:\s*\))*")
_CALC_VERB_CONJ_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:multiplica|multiplicar)\s+(\d[\d.,]*)\s+y\s+(\d[\d.,]*)", flags=re.IGNORECASE), r"\1 * \2"),
    (re.compile(r"\b(?:suma|sumar)\s+(\d[\d.,]*)\s+y\s+(\d[\d.,]*)", flags=re.IGNORECASE), r"\1 + \2"),
    (re.compile(r"\b(?:resta|restar)\s+(\d[\d.,]*)\s+y\s+(\d[\d.,]*)", flags=re.IGNORECASE), r"\1 - \2"),
    (re.compile(r"\b(?:divide|dividir)\s+(\d[\d.,]*)\s+y\s+(\d[\d.,]*)", flags=re.IGNORECASE), r"\1 / \2"),
)
_CALC_DISPLAY_PREFIX_RE = re.compile(
    r"(?:la\s+pantalla\s+muestra|display\s+is|el\s+resultado\s+es|result\s+is)\s*[:\-]?\s*([+\-−]?\s*\d[\d\s.,]*)",
    flags=re.IGNORECASE,
)
_CALC_ERROR_DISPLAY_RE = re.compile(
    r"(?:no\s+se\s+puede\s+dividir|cannot\s+divide|resultado\s+no\s+definido|result\s+is\s+undefined|"
    r"desbordamiento|overflow|entrada\s+no\s+v[aá]lida|invalid\s+input)",
    flags=re.IGNORECASE,
)


def _safe_eval_arithmetic_ast(expr: str) -> Decimal | None:
    """Safely evaluates a validated arithmetic expression via AST (never `eval()`)."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _eval_node(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return _eval_node(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return Decimal(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            val = _eval_node(node.operand)
            return val if isinstance(node.op, ast.UAdd) else -val
        if isinstance(node, ast.BinOp):
            left = _eval_node(node.left)
            right = _eval_node(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise ZeroDivisionError("division by zero")
                return left / right
        raise ValueError("unsupported AST node")

    try:
        return _eval_node(tree)
    except (ValueError, ZeroDivisionError, InvalidOperation, ArithmeticError):
        return None


def _format_decimal_clean(val: Decimal) -> str:
    norm = val.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _normalize_numeric_string(raw: str) -> str | None:
    """Normalizes localized number strings (e.g. '1.234,5', '1,234.5', '−391') to canonical decimal text."""
    s = str(raw or "").strip().replace("−", "-").replace("–", "-").replace("\u00a0", " ")
    s = re.sub(r"\s+", "", s)
    if not s:
        return None
    if not re.fullmatch(r"[+\-]?\d[\d.,]*", s):
        return None
    sign = ""
    if s[0] in ("+", "-"):
        sign = "-" if s[0] == "-" else ""
        s = s[1:]
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) >= 1:
            s = "".join(parts)
        elif all(len(p) == 3 for p in parts[1:]):
            s = "".join(parts)
        else:
            s = s.replace(",", ".")
    elif "." in s:
        parts = s.split(".")
        if len(parts) > 2 and all(len(p) == 3 for p in parts[1:]):
            s = "".join(parts)
    try:
        dec = Decimal(sign + s)
    except InvalidOperation:
        return None
    return _format_decimal_clean(dec)


def parse_calculator_expression(raw: str) -> dict[str, Any]:
    """Parses Spanish/English math phrasing or raw arithmetic into normalized tokens & safe expected result."""
    text = str(raw or "").strip()
    if not text:
        return {"ok": False, "expression": "", "tokens": [], "expected_value": "", "error": "Expresión aritmética vacía."}

    transformed = text
    for pat, repl in _CALC_VERB_CONJ_PATTERNS:
        transformed = pat.sub(repl, transformed)
    for pat, repl in _CALC_EXPR_PHRASE_REPLACERS:
        transformed = pat.sub(repl, transformed)
    transformed = re.sub(r"(?<=\d),(?=\d)", ".", transformed)

    candidates = _CALC_EXPR_EXTRACT_RE.findall(transformed)
    candidate = ""
    for cand in candidates:
        compact = re.sub(r"\s+", "", cand).strip(".,;:")
        while compact.count(")") > compact.count("(") and compact.endswith(")"):
            compact = compact[:-1]
        if any(op in compact for op in ("+", "-", "*", "/")):
            candidate = compact
            break
    if not candidate and candidates:
        candidate = re.sub(r"\s+", "", candidates[0]).strip(".,;:")
        while candidate.count(")") > candidate.count("(") and candidate.endswith(")"):
            candidate = candidate[:-1]
    if not candidate:
        return {
            "ok": False,
            "expression": "",
            "tokens": [],
            "expected_value": "",
            "error": f"No se encontró una expresión aritmética válida en '{text[:80]}'.",
        }
    if not re.fullmatch(r"[0-9.+\-*/()]+", candidate):
        return {
            "ok": False,
            "expression": "",
            "tokens": [],
            "expected_value": "",
            "error": f"Caracteres no aritméticos en la expresión: '{candidate[:60]}'.",
        }

    tokens = [ch for ch in candidate if ch in _CALC_BUTTON_MAP]
    if not tokens or not any(ch.isdigit() for ch in tokens):
        return {
            "ok": False,
            "expression": "",
            "tokens": [],
            "expected_value": "",
            "error": "La expresión aritmética no contiene dígitos válidos.",
        }
    if tokens[-1] != "=":
        tokens.append("=")

    expected_dec = _safe_eval_arithmetic_ast(candidate)
    expected_str = _format_decimal_clean(expected_dec) if expected_dec is not None else ""
    return {
        "ok": True,
        "expression": candidate,
        "tokens": tokens,
        "expected_value": expected_str,
        "error": "",
    }


def parse_calculator_display_text(raw_text: str) -> str | None:
    """Extracts the normalized numeric result from Windows Calculator UIA (`CalculatorResults`) or OCR text."""
    text = str(raw_text or "").strip()
    if not text or _CALC_ERROR_DISPLAY_RE.search(text):
        return None
    m = _CALC_DISPLAY_PREFIX_RE.search(text)
    if m:
        return _normalize_numeric_string(m.group(1))
    direct = _normalize_numeric_string(text)
    if direct is not None:
        return direct
    for line in text.splitlines():
        cleaned = line.strip()
        if not cleaned or any(op in cleaned for op in ("×", "÷", "=", "+", "*")):
            continue
        val = _normalize_numeric_string(cleaned)
        if val is not None:
            return val
    return None


def calculator_values_match(observed: str | None, expected: str | None, *, tol: Decimal = Decimal("0.0001")) -> bool:
    """Compares observed and expected calculator results with locale normalization and decimal tolerance."""
    obs_norm = _normalize_numeric_string(str(observed or ""))
    exp_norm = _normalize_numeric_string(str(expected or ""))
    if obs_norm is None or exp_norm is None:
        return False
    if obs_norm == exp_norm:
        return True
    try:
        return abs(Decimal(obs_norm) - Decimal(exp_norm)) <= tol
    except InvalidOperation:
        return False


def wait_for_app_window_and_focus(
    app_name: str,
    *,
    launch_if_missing: bool = True,
    timeout_s: float = 6.0,
    poll_s: float = 0.12,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """
    Finds an open native Windows application window (or launches it when `launch_if_missing=True`),
    polls with bounded timeout until the window appears, brings it to the foreground, and VERIFIES
    foreground HWND via `verify_foreground_hwnd(hwnd)`. Never fakes focus success.
    """
    raw_app = str(app_name or "").strip()
    if not raw_app:
        return {
            "ok": False,
            "focused": False,
            "verified_foreground": False,
            "launched": False,
            "app": "",
            "window": "",
            "hwnd": 0,
            "pid": 0,
            "cancelled": False,
            "error": "Nombre de aplicación vacío.",
        }

    def _is_cancelled() -> bool:
        if visual_input_cancelled():
            return True
        if callable(cancel_check):
            try:
                return bool(cancel_check())
            except Exception:
                return True
        return False

    if _is_cancelled():
        return {
            "ok": False,
            "focused": False,
            "verified_foreground": False,
            "launched": False,
            "app": raw_app,
            "window": "",
            "hwnd": 0,
            "pid": 0,
            "cancelled": True,
            "error": "Operación cancelada antes de enfocar la ventana.",
        }

    budget_s = max(0.2, min(15.0, float(timeout_s or 6.0)))
    step_s = max(0.02, min(0.5, float(poll_s or 0.12)))
    deadline = time.monotonic() + budget_s

    wins = _enum_visible_windows()
    match = _find_matching_desktop_window(raw_app, wins)
    launched = False

    if match is None and launch_if_missing:
        target = _resolve_installed_app_launch_target(raw_app)
        if target is None:
            return {
                "ok": False,
                "focused": False,
                "verified_foreground": False,
                "launched": False,
                "app": raw_app,
                "window": "",
                "hwnd": 0,
                "pid": 0,
                "cancelled": False,
                "error": f"No se encontró ventana abierta ni aplicación instalada para '{raw_app}'.",
            }
        kind, path = target
        if os.name == "nt":
            try:
                if kind == "appx":
                    subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{path}"], shell=False)
                elif kind == "lnk":
                    os.startfile(path)
                else:
                    subprocess.Popen([path], shell=False)
                launched = True
            except OSError as exc:
                return {
                    "ok": False,
                    "focused": False,
                    "verified_foreground": False,
                    "launched": False,
                    "app": raw_app,
                    "window": "",
                    "hwnd": 0,
                    "pid": 0,
                    "cancelled": False,
                    "error": f"No se pudo iniciar '{raw_app}': {type(exc).__name__}",
                }
        while time.monotonic() < deadline:
            if _is_cancelled():
                return {
                    "ok": False,
                    "focused": False,
                    "verified_foreground": False,
                    "launched": launched,
                    "app": raw_app,
                    "window": "",
                    "hwnd": 0,
                    "pid": 0,
                    "cancelled": True,
                    "error": "Operación cancelada mientras se esperaba la ventana.",
                }
            wins = _enum_visible_windows()
            match = _find_matching_desktop_window(raw_app, wins)
            if match is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(step_s, remaining))

    if match is None:
        return {
            "ok": False,
            "focused": False,
            "verified_foreground": False,
            "launched": launched,
            "app": raw_app,
            "window": "",
            "hwnd": 0,
            "pid": 0,
            "cancelled": False,
            "error": f"No apareció ninguna ventana visible de '{raw_app}' dentro de {budget_s:.1f}s.",
        }

    hwnd = int(match.get("hwnd") or 0)
    win_title = str(match.get("title") or raw_app)
    pid = int(match.get("pid") or 0)
    if hwnd <= 0:
        return {
            "ok": False,
            "focused": False,
            "verified_foreground": False,
            "launched": launched,
            "app": raw_app,
            "window": win_title,
            "hwnd": 0,
            "pid": pid,
            "cancelled": False,
            "error": f"Ventana '{win_title}' sin identificador HWND válido.",
        }

    focused = False
    verified_fg = False
    for attempt in range(3):
        if _is_cancelled():
            return {
                "ok": False,
                "focused": False,
                "verified_foreground": False,
                "launched": launched,
                "app": raw_app,
                "window": win_title,
                "hwnd": hwnd,
                "pid": pid,
                "cancelled": True,
                "error": "Operación cancelada al intentar enfocar la ventana.",
            }
        focused = bool(_focus_hwnd_win32(hwnd))
        verified_fg = bool(verify_foreground_hwnd(hwnd))
        if focused and verified_fg:
            break
        if attempt < 2:
            time.sleep(min(step_s, 0.08))

    if not (focused and verified_fg):
        return {
            "ok": False,
            "focused": focused,
            "verified_foreground": verified_fg,
            "launched": launched,
            "app": raw_app,
            "window": win_title,
            "hwnd": hwnd,
            "pid": pid,
            "cancelled": False,
            "error": f"No se pudo verificar el foco en primer plano de '{win_title}' (hwnd={hwnd}).",
        }

    return {
        "ok": True,
        "focused": True,
        "verified_foreground": True,
        "launched": launched,
        "app": raw_app,
        "window": win_title,
        "hwnd": hwnd,
        "pid": pid,
        "cancelled": False,
        "error": "",
    }


def _run_ps_uia_json(ps_script: str, *, timeout_s: float = 7.0) -> dict[str, Any]:
    """Executes a fixed, parameterized Windows UIAutomation PowerShell helper and parses JSON output."""
    if os.name != "nt":
        return {"ok": False, "error": "UI Automation solo disponible en Windows."}
    try:
        proc = subprocess.run(
            ["powershell", "-NoLogo", "-NonInteractive", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, min(15.0, float(timeout_s or 7.0))),
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "timeout": True, "error": "Tiempo de espera agotado en UI Automation."}
    except OSError as exc:
        return {"ok": False, "error": f"Error lanzando UI Automation: {type(exc).__name__}"}

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return {"ok": False, "error": "UI Automation no devolvió salida."}
    try:
        parsed = json.loads(raw_out)
        return parsed if isinstance(parsed, dict) else {"ok": False, "error": "Respuesta UIA inválida."}
    except Exception:
        return {"ok": False, "error": "No se pudo interpretar respuesta UIA.", "raw": raw_out[:300]}


_DEFAULT_RUN_PS_UIA_JSON = _run_ps_uia_json


def _try_warm_uia_desktop_action(
    hwnd: int,
    desktop: dict[str, Any],
    *,
    timeout_s: float = 4.0,
) -> dict[str, Any] | None:
    """Attempts a typed UIA desktop op via warm PersistentUIAWorker; returns None on fallback."""
    if os.name != "nt" or _run_ps_uia_json is not _DEFAULT_RUN_PS_UIA_JSON:
        return None
    try:
        from jarvis.perception.uia_worker import WORKER

        return WORKER.desktop_action(int(hwnd), desktop, timeout_s=timeout_s)
    except Exception:
        return None


def invoke_uia_calculator_sequence(
    hwnd: int,
    tokens: list[str],
    *,
    timeout_s: float = 8.0,
    cancel_check: Callable[[], bool] | None = None,
    clear_first: bool = True,
) -> dict[str, Any]:
    """
    Operates Windows 10/11 Calculator via UI Automation `InvokePattern` using stable AutomationIds
    plus localized ES/EN button-name fallbacks, always clearing prior display state before digits,
    preferring warm PersistentUIAWorker with automatic cold PowerShell fallback, then reading back
    `CalculatorResults`.
    """
    target_hwnd = int(hwnd or 0)
    if target_hwnd <= 0:
        return {"ok": False, "method": "uia_invoke", "error": "HWND de Calculadora inválido."}
    if callable(cancel_check) and cancel_check():
        return {"ok": False, "method": "uia_invoke", "cancelled": True, "error": "Cancelado antes de invocar UIA."}

    validated_specs: list[dict[str, Any]] = []
    for tok in tokens:
        if tok not in _CALC_BUTTON_MAP:
            return {"ok": False, "method": "uia_invoke", "error": f"Token de Calculadora no permitido: {tok!r}"}
        aid, names = _CALC_BUTTON_MAP[tok]
        validated_specs.append({"id": aid, "names": list(names), "optional": False})

    worker_used = "persistent"
    res = _try_warm_uia_desktop_action(
        target_hwnd,
        {"action": "calc_sequence", "steps": validated_specs, "clear_first": bool(clear_first)},
        timeout_s=min(8.0, max(1.5, float(timeout_s or 6.0))),
    )
    if res is None:
        worker_used = "cold_ps"
        specs_json = json.dumps(validated_specs, ensure_ascii=False).replace("'", "''")
        clr_flag = "$true" if clear_first else "$false"
        ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]{target_hwnd}))
if ($null -eq $root) {{
    @{{ ok = $false; error = 'No se pudo obtener elemento UIA para el HWND.' }} | ConvertTo-Json -Compress
    exit 0
}}
$invPat = [System.Windows.Automation.InvokePattern]::Pattern
function Read-Disp {{
    $rc = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'CalculatorResults')
    $re = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $rc)
    if ($null -ne $re) {{ return [string]$re.Current.Name }}
    return ''
}}
function Is-Zero([string]$raw) {{
    $t = ($raw -replace '\\s+', ' ').Trim()
    return ($t -match '^[0]+(?:[.,]0+)?$' -or $t -match '(?i)(?:muestra|is|es)\\s*[:\\-]?\\s*0(?:[.,]0+)?\\s*$')
}}
function Press-Btn([string]$aid, $names) {{
    $el = $null
    if (-not [string]::IsNullOrWhiteSpace($aid)) {{
        $cId = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
        $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cId)
    }}
    if ($null -eq $el -and $null -ne $names) {{
        foreach ($nm in $names) {{
            $cNm = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, [string]$nm)
            $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cNm)
            if ($null -ne $el) {{ break }}
        }}
    }}
    if ($null -eq $el) {{ return @{{ found = $false; invoked = $false }} }}
    $pat = $null
    if ($el.TryGetCurrentPattern($invPat, [ref]$pat) -and $null -ne $pat) {{
        $pat.Invoke()
        return @{{ found = $true; invoked = $true }}
    }}
    return @{{ found = $true; invoked = $false }}
}}
$invoked = 0
$clearFirst = {clr_flag}
$cleared = $false
if ($clearFirst) {{
    for ($a = 0; $a -lt 2; $a++) {{
        $clr = Press-Btn 'clearButton' @('Borrar', 'Clear', 'Limpiar')
        if (-not $clr.invoked) {{ $clr = Press-Btn 'clearEntryButton' @('Borrar entrada', 'Clear entry') }}
        if ($clr.invoked) {{ $invoked++ }}
        for ($p = 0; $p -lt 6; $p++) {{
            Start-Sleep -Milliseconds 15
            if (Is-Zero (Read-Disp)) {{ $cleared = $true; break }}
        }}
        if ($cleared) {{ break }}
    }}
}}
$beforeDisp = Read-Disp
$steps = ConvertFrom-Json '{specs_json}'
foreach ($st in $steps) {{
    $stId = [string]$st.id
    if ($clearFirst -and $cleared -and ($stId -eq 'clearButton' -or $stId -eq 'clearEntryButton')) {{ continue }}
    $r = Press-Btn $stId $st.names
    if (-not $r.found) {{
        if ($st.optional) {{ continue }}
        @{{ ok = $false; invoked_count = $invoked; cleared = $cleared; error = ('Botón UIA no encontrado: ' + $stId) }} | ConvertTo-Json -Compress
        exit 0
    }}
    if (-not $r.invoked) {{
        if ($st.optional) {{ continue }}
        @{{ ok = $false; invoked_count = $invoked; cleared = $cleared; error = ('Sin InvokePattern en botón: ' + $stId) }} | ConvertTo-Json -Compress
        exit 0
    }}
    $invoked++
    Start-Sleep -Milliseconds 12
}}
$dispRaw = ''
$prevRaw = $beforeDisp
$stable = 0
for ($p = 0; $p -lt 12; $p++) {{
    Start-Sleep -Milliseconds 15
    $dispRaw = Read-Disp
    if (-not [string]::IsNullOrWhiteSpace($dispRaw) -and $dispRaw -eq $prevRaw) {{
        $stable++
        if ($stable -ge 2 -and ($dispRaw -ne $beforeDisp -or $p -ge 3)) {{ break }}
    }} else {{
        $stable = 0
    }}
    $prevRaw = $dispRaw
}}
@{{ ok = $true; invoked_count = $invoked; cleared = $cleared; display_raw = $dispRaw; window_title = [string]$root.Current.Name }} | ConvertTo-Json -Compress
"""
        res = _run_ps_uia_json(ps_script, timeout_s=timeout_s)

    if not res.get("ok"):
        return {
            "ok": False,
            "method": "uia_invoke",
            "worker": worker_used,
            "invoked_count": int(res.get("invoked_count") or 0),
            "cleared": bool(res.get("cleared")),
            "display_raw": "",
            "display_value": "",
            "error": str(res.get("error") or "Error invocando botones UIA en Calculadora."),
        }
    disp_raw = str(res.get("display_raw") or "").strip()
    disp_val = parse_calculator_display_text(disp_raw) or ""
    return {
        "ok": True,
        "method": "uia_invoke",
        "worker": worker_used,
        "invoked_count": int(res.get("invoked_count") or 0),
        "cleared": bool(res.get("cleared")),
        "display_raw": disp_raw,
        "display_value": disp_val,
        "window_title": str(res.get("window_title") or ""),
        "error": "",
    }


def read_uia_window_state(
    hwnd: int,
    *,
    automation_id: str = "",
    control_name: str = "",
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Reads UIA text/value state from a target HWND (preferring warm PersistentUIAWorker with cold PS fallback)."""
    target_hwnd = int(hwnd or 0)
    if target_hwnd <= 0:
        return {"ok": False, "found": False, "text": "", "display_raw": "", "error": "HWND inválido."}
    safe_aid = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(automation_id or ""))[:64]
    safe_name = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(control_name or ""))[:64]

    res = _try_warm_uia_desktop_action(
        target_hwnd,
        {"action": "read_state", "automation_id": safe_aid, "control_name": safe_name, "max_items": 20},
        timeout_s=min(5.0, max(1.0, float(timeout_s or 4.0))),
    )
    if res is None:
        ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]{target_hwnd}))
if ($null -eq $root) {{
    @{{ ok = $false; found = $false; text = ''; error = 'Elemento raíz UIA no encontrado.' }} | ConvertTo-Json -Compress
    exit 0
}}
$valPatId = [System.Windows.Automation.ValuePattern]::Pattern
$txtPatId = [System.Windows.Automation.TextPattern]::Pattern
$aid = '{safe_aid}'
$cname = '{safe_name}'
if ($aid -ne '' -or $cname -ne '') {{
    $el = $null
    if ($aid -ne '') {{
        $c1 = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
        $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c1)
    }}
    if ($null -eq $el -and $cname -ne '') {{
        $c2 = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $cname)
        $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c2)
    }}
    if ($null -eq $el) {{
        @{{ ok = $false; found = $false; text = ''; window_title = [string]$root.Current.Name; error = 'Control UIA solicitado no encontrado.' }} | ConvertTo-Json -Compress
        exit 0
    }}
    if ($el.Current.IsPassword) {{
        @{{ ok = $false; found = $false; text = ''; window_title = [string]$root.Current.Name; error = 'Control sensible omitido.' }} | ConvertTo-Json -Compress
        exit 0
    }}
    $txt = [string]$el.Current.Name
    $vp = $null
    if ($el.TryGetCurrentPattern($valPatId, [ref]$vp) -and $null -ne $vp -and -not [string]::IsNullOrEmpty($vp.Current.Value)) {{
        $txt = [string]$vp.Current.Value
    }}
    @{{ ok = $true; found = $true; text = $txt; display_raw = $txt; window_title = [string]$root.Current.Name }} | ConvertTo-Json -Compress
    exit 0
}}
$ct = [System.Windows.Automation.ControlType]
$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Document)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Edit)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Text))
)
$items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$parts = New-Object System.Collections.Generic.List[string]
foreach ($el in $items) {{
    if ($parts.Count -ge 20) {{ break }}
    if ($el.Current.IsPassword) {{ continue }}
    $vp = $null
    $tp = $null
    $s = ''
    if ($el.TryGetCurrentPattern($valPatId, [ref]$vp) -and $null -ne $vp) {{
        $s = [string]$vp.Current.Value
    }} elseif ($el.TryGetCurrentPattern($txtPatId, [ref]$tp) -and $null -ne $tp) {{
        $s = [string]$tp.DocumentRange.GetText(500)
    }} else {{
        $s = [string]$el.Current.Name
    }}
    $s = ($s -replace '\\r\\n', "`n").Trim()
    if (-not [string]::IsNullOrWhiteSpace($s)) {{ $parts.Add($s) }}
}}
$joined = ($parts -join "`n")
if ($joined.Length -gt 2000) {{ $joined = $joined.Substring(0, 2000) }}
@{{ ok = $true; found = ($parts.Count -gt 0); text = $joined; display_raw = $joined; window_title = [string]$root.Current.Name }} | ConvertTo-Json -Compress
"""
        res = _run_ps_uia_json(ps_script, timeout_s=timeout_s)
    return {
        "ok": bool(res.get("ok")),
        "found": bool(res.get("found")),
        "text": str(res.get("text") or ""),
        "display_raw": str(res.get("display_raw") or res.get("text") or ""),
        "window_title": str(res.get("window_title") or ""),
        "error": str(res.get("error") or ""),
    }


def invoke_uia_control_by_name(
    hwnd: int,
    *,
    automation_id: str = "",
    control_name: str = "",
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Invokes a native UIA control inside `hwnd` by AutomationId or Name (warm worker first, cold PS fallback)."""
    target_hwnd = int(hwnd or 0)
    safe_aid = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(automation_id or ""))[:64]
    safe_name = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(control_name or ""))[:64]
    if target_hwnd <= 0 or (not safe_aid and not safe_name):
        return {"ok": False, "invoked": False, "error": "Se requiere HWND y automation_id o control_name."}

    res = _try_warm_uia_desktop_action(
        target_hwnd,
        {"action": "invoke_control", "automation_id": safe_aid, "control_name": safe_name},
        timeout_s=min(5.0, max(1.0, float(timeout_s or 4.0))),
    )
    if res is None:
        ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]{target_hwnd}))
if ($null -eq $root) {{
    @{{ ok = $false; invoked = $false; error = 'HWND UIA no encontrado.' }} | ConvertTo-Json -Compress
    exit 0
}}
$el = $null
$aid = '{safe_aid}'
$cname = '{safe_name}'
if ($aid -ne '') {{
    $c1 = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
    $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c1)
}}
if ($null -eq $el -and $cname -ne '') {{
    $c2 = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $cname)
    $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c2)
}}
if ($null -eq $el) {{
    @{{ ok = $false; invoked = $false; error = 'Control UIA no encontrado en la ventana.' }} | ConvertTo-Json -Compress
    exit 0
}}
$risk = '(?i)delete|remove|trash|eliminar|borrar|papelera|suprimir|discard|descartar|enviar|send'
if (($el.Current.Name+' '+$el.Current.HelpText+' '+$el.Current.AutomationId+' '+$root.Current.Name) -match $risk -or
    ($cname -and $el.Current.Name -ne $cname)) {{
    @{{ok=$false; invoked=$false; error='Control cambiado o sensible. Revisa la ventana.'}} | ConvertTo-Json -Compress
    exit 0
}}
$inv = $null
$tog = $null
$sel = $null
if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$inv) -and $null -ne $inv) {{
    $inv.Invoke()
    @{{ ok = $true; invoked = $true; pattern = 'InvokePattern'; name = [string]$el.Current.Name }} | ConvertTo-Json -Compress
}} elseif ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$tog) -and $null -ne $tog) {{
    $tog.Toggle()
    @{{ ok = $true; invoked = $true; pattern = 'TogglePattern'; name = [string]$el.Current.Name }} | ConvertTo-Json -Compress
}} elseif ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sel) -and $null -ne $sel) {{
    $sel.Select()
    @{{ ok = $true; invoked = $true; pattern = 'SelectionItemPattern'; name = [string]$el.Current.Name }} | ConvertTo-Json -Compress
}} else {{
    @{{ ok = $false; invoked = $false; error = 'El control no admite Invoke/Toggle/SelectionPattern.' }} | ConvertTo-Json -Compress
}}
"""
        res = _run_ps_uia_json(ps_script, timeout_s=timeout_s)
    return {
        "ok": bool(res.get("ok")),
        "invoked": bool(res.get("invoked")),
        "pattern": str(res.get("pattern") or ""),
        "name": str(res.get("name") or ""),
        "error": str(res.get("error") or ""),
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
        # Share the approach guard with any typing that follows the click.
        pointer = None if action == "drag" else PointerWatch(_read_pointer_position)
        with visual_input_cancel_scope(lambda: False, pointer=pointer):
            if not visual_input_cancelled():
                result = _dispatch_keyboard_mouse(args, action)
                if not visual_input_cancelled():
                    return result
        return {"action": action, "ok": False, "verified": False, "retry_safe": False,
                "status": "yielded_to_user" if pointer and pointer.taken else "cancelled"}

    def _dispatch_keyboard_mouse(args: dict[str, Any], action: str) -> dict[str, Any]:
        x = args.get("x")
        y = args.get("y")
        text = str(args.get("text") or "")
        scroll_delta = int(args.get("scroll_delta") or -360)
        label = str(args.get("label") or action)
        window_hint = str(args.get("window_hint") or "").strip()
        expected_hwnd = 0
        if window_hint:
            foc = focus_window_by_query(window_hint)
            if isinstance(foc, dict) and foc.get("ok") and foc.get("hwnd"):
                expected_hwnd = int(foc["hwnd"])

        user32 = ctypes.windll.user32
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        tx = int(x) if x is not None else pt.x
        ty = int(y) if y is not None else pt.y
        extra_result: dict[str, Any] | None = None

        try:
            if action in ("move", "hover"):
                smooth_move_cursor(tx, ty, event_bus=event_bus, label=label)
            elif action in ("click", "double_click", "right_click", "middle_click"):
                perform_click_at(tx, ty, action=action, event_bus=event_bus, label=label)
            elif action == "drag":
                to_x = args.get("to_x")
                to_y = args.get("to_y")
                if to_x is None or to_y is None:
                    raise ValueError("La acción 'drag' requiere 'to_x' y 'to_y'.")
                extra_result = perform_precision_drag(
                    tx,
                    ty,
                    int(to_x),
                    int(to_y),
                    expected_hwnd=expected_hwnd,
                    event_bus=event_bus,
                    label=label or "Arrastrando",
                )
                tx, ty = int(to_x), int(to_y)
            elif action == "scroll":
                horizontal = bool(args.get("horizontal", False))
                extra_result = send_mouse_wheel(
                    scroll_delta,
                    x=tx if x is not None else None,
                    y=ty if y is not None else None,
                    horizontal=horizontal,
                    event_bus=event_bus,
                    label=label or "Desplazando",
                )
            elif action == "type_text":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.05)
                if text and not visual_input_cancelled():
                    _send_unicode_text(text)
            elif action == "clear_and_type":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.05)
                if visual_input_cancelled():
                    return {"ok": False}
                clear_first = True if args.get("clear_first") is None else bool(args.get("clear_first"))
                extra_result = send_clear_and_type(text, clear_first=clear_first)
            elif action == "select_dropdown":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.06)
                if visual_input_cancelled():
                    return {"ok": False}
                press_enter = False if args.get("press_enter") is None else bool(args.get("press_enter"))
                extra_result = select_dropdown_option(text, press_enter=press_enter)
            elif action == "hotkey":
                if text and not send_vk_combo(text) and not visual_input_cancelled():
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

        proto_uri = resolve_protocol_app_uri(app_name) or resolve_protocol_app_uri(raw_req)
        if proto_uri:
            if _is_visual_stopped_or_paused():
                return {
                    "ok": False,
                    "verified": False,
                    "blocked": True,
                    "app": app_name,
                    "target_kind": "protocol",
                    "protocol_uri": proto_uri,
                    "error": "Acción bloqueada porque NOVA está detenida o en pausa.",
                }
            launched = True if dry_run else bool(_launch_protocol_uri(proto_uri))
            return {
                "ok": launched,
                "verified": launched,
                "mode": "launched_protocol_app",
                "app": app_name,
                "target_kind": "protocol",
                "protocol_uri": proto_uri,
                "executable": proto_uri,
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
            if kind == "protocol":
                if _is_visual_stopped_or_paused():
                    return {
                        "ok": False,
                        "verified": False,
                        "blocked": True,
                        "app": app_name,
                        "target_kind": "protocol",
                        "protocol_uri": path,
                        "error": "Acción bloqueada porque NOVA está detenida o en pausa.",
                    }
                launched = True if dry_run else bool(_launch_protocol_uri(path))
                return {
                    "ok": launched,
                    "verified": launched,
                    "mode": "launched_protocol_app",
                    "app": app_name,
                    "target_kind": "protocol",
                    "protocol_uri": path,
                    "executable": path,
                    "dry_run": dry_run,
                }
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
            "error": f"No encontré ventana abierta, acceso directo del Escritorio ni aplicación instalada con el nombre '{app_name}'.",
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
            description="Control real de teclado y ratón (move, hover, click, double_click, right_click, middle_click, drag, scroll, type_text, clear_and_type, select_dropdown, hotkey) con escala DPI y desplazamiento horizontal/vertical.",
            risk_level=RiskLevel.R1,
            side_effects=["gui_input"],
            verification_strategy="win32_cursor_readback",
            parameters_schema={
                "action": "string",
                "x": "integer",
                "y": "integer",
                "to_x": "integer",
                "to_y": "integer",
                "scroll_delta": "integer",
                "horizontal": "boolean",
                "text": "string",
                "label": "string",
                "window_hint": "string",
            },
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
