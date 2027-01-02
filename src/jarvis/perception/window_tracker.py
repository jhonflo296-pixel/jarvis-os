from __future__ import annotations

import ctypes
import os
import threading
import time
from collections import deque
from ctypes import wintypes
from typing import Any

import psutil

from jarvis.core.state import BoundedEventBus
from jarvis.perception.context_store import ContextStore

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MINIMIZESTART = 0x0016
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_NAMECHANGE = 0x800C
WINEVENT_OUTOFCONTEXT = 0x0000
WM_QUIT = 0x0012
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
MONITOR_DEFAULTTONEAREST = 2

if os.name == "nt":
    WIN_EVENT_PROC = ctypes.WINFUNCTYPE(
        None,
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.HWND,
        wintypes.LONG,
        wintypes.LONG,
        wintypes.DWORD,
        wintypes.DWORD,
    )

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]
else:
    WIN_EVENT_PROC = None


def _classify_window_category(title: str, process_name: str, class_name: str, display_mode: str) -> str:
    cls = (class_name or "").lower()
    proc = (process_name or "").lower()
    tl = (title or "").lower()
    if cls in ("shell_traywnd", "shell_secondarytraywnd"):
        return "taskbar"
    if cls == "windows.ui.core.corewindow" and any(k in tl for k in ("inicio", "start", "search", "búsqueda")):
        return "start_menu"
    if cls == "cabinetwclass" or proc == "explorer.exe" and ("explorador" in tl or "explorer" in tl):
        return "file_explorer"
    if any(b in proc for b in ("chrome.exe", "msedge.exe", "firefox.exe", "comet.exe", "brave.exe", "opera.exe")):
        return "browser"
    if any(t in proc for t in ("windowsterminal.exe", "wt.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe")) or cls in (
        "cascadia_hosting_window_class",
        "consolewindowclass",
    ):
        return "terminal"
    if any(i in proc for i in ("code.exe", "pycharm", "devenv.exe", "idea64.exe", "cursor.exe", "antigravity.exe")):
        return "ide"
    if display_mode in ("exclusive_fullscreen", "borderless_fullscreen") or any(
        g in proc for g in ("steam", "unreal", "unity", "valorant", "minecraft", "eldenring", "roblox")
    ):
        return "game_or_fullscreen"
    return "desktop_app"


class WindowTracker:
    """
    Event-driven + reconciled Win32 window, taskbar, focus & display-mode tracker.
    Never treats invisible background services as visible user windows.
    """

    def __init__(
        self,
        *,
        context_store: ContextStore,
        event_bus: BoundedEventBus | None = None,
        reconcile_interval_s: float = 1.5,
    ) -> None:
        self.context_store = context_store
        self.event_bus = event_bus
        self.reconcile_interval_s = max(0.4, float(reconcile_interval_s))
        self._running = False
        self._stop_evt = threading.Event()
        self._hook_thread: threading.Thread | None = None
        self._reconcile_thread: threading.Thread | None = None
        self._hook_thread_id: int = 0
        self._hook_cb: Any = None
        self._pid_cache: dict[int, tuple[float, str]] = {}
        self._latency_ms: deque[float] = deque(maxlen=200)
        self._last_hwnd: int = 0
        self._last_title: str = ""
        self._lock = threading.RLock()

    def _proc_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        now = time.monotonic()
        with self._lock:
            cached = self._pid_cache.get(pid)
            if cached and (now - cached[0]) < 15.0:
                return cached[1]
        try:
            name = psutil.Process(pid).name()
        except Exception:
            name = ""
        with self._lock:
            if len(self._pid_cache) >= 512:
                cutoff = now - 15.0
                self._pid_cache = {k: v for k, v in self._pid_cache.items() if v[0] >= cutoff}
            self._pid_cache[pid] = (now, name)
        return name

    def _resolve_monitor_index(self, u32: Any, hmon: Any, mi: Any) -> int:
        """Resolve 1-based monitor index matching capture.py:list_monitors (EnumDisplayMonitors order)."""
        fallback = 1 if (int(getattr(mi, "dwFlags", 0)) & 1) else 2
        if not hasattr(u32, "EnumDisplayMonitors"):
            return fallback
        target_rect = (
            int(mi.rcMonitor.left),
            int(mi.rcMonitor.top),
            int(mi.rcMonitor.right),
            int(mi.rcMonitor.bottom),
        )
        try:
            target_hmon = int(hmon) if hmon else 0
        except (TypeError, ValueError):
            target_hmon = 0
        monitors: list[tuple[int, tuple[int, int, int, int] | None]] = []
        try:
            mon_enum_t = ctypes.WINFUNCTYPE(
                ctypes.c_bool,
                wintypes.HANDLE,
                wintypes.HDC,
                ctypes.POINTER(wintypes.RECT),
                wintypes.LPARAM,
            )

            def _mon_cb(hm: Any, _hdc: Any, lprc: Any, _data: Any) -> bool:
                try:
                    hm_int = int(hm) if hm else 0
                except (TypeError, ValueError):
                    hm_int = 0
                rect_tuple: tuple[int, int, int, int] | None = None
                try:
                    if lprc:
                        rc = lprc.contents if hasattr(lprc, "contents") else lprc
                        rect_tuple = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                except Exception:
                    rect_tuple = None
                monitors.append((hm_int, rect_tuple))
                return True

            u32.EnumDisplayMonitors(None, None, mon_enum_t(_mon_cb), 0)
        except Exception:
            return fallback
        if not monitors:
            return fallback
        if target_hmon:
            for idx, (hm_int, _rt) in enumerate(monitors, 1):
                if hm_int == target_hmon:
                    return idx
        for idx, (_hm_int, rt) in enumerate(monitors, 1):
            if rt == target_rect:
                return idx
        return fallback

    def inspect_hwnd(self, hwnd: int | None) -> dict[str, Any] | None:
        if os.name != "nt" or not hwnd:
            return None
        try:
            hwnd_i = int(hwnd)
        except (TypeError, ValueError):
            return None
        if hwnd_i <= 0:
            return None
        try:
            u32 = ctypes.windll.user32
            if not u32.IsWindowVisible(hwnd_i):
                return None
            ln = u32.GetWindowTextLengthW(hwnd_i)
            if ln <= 0:
                return None
            buf = ctypes.create_unicode_buffer(ln + 1)
            copied = u32.GetWindowTextW(hwnd_i, buf, ln + 1)
            if copied <= 0:
                return None
            title = buf.value.strip()
            if not title:
                return None

            cls_buf = ctypes.create_unicode_buffer(128)
            u32.GetClassNameW(hwnd_i, cls_buf, 128)
            cls_name = cls_buf.value.strip()

            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd_i, ctypes.byref(pid))
            proc_name = self._proc_name(int(pid.value))

            rect = wintypes.RECT()
            if not u32.GetWindowRect(hwnd_i, ctypes.byref(rect)):
                return None
            width = max(0, rect.right - rect.left)
            height = max(0, rect.bottom - rect.top)
            minimized = bool(u32.IsIconic(hwnd_i))
            maximized = bool(u32.IsZoomed(hwnd_i))
            if not minimized and (width <= 1 or height <= 1):
                return None

            mon_index = 1
            mon_full = False
            try:
                hmon = u32.MonitorFromWindow(hwnd_i, MONITOR_DEFAULTTONEAREST)
                if hmon:
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                        mw = max(1, mi.rcMonitor.right - mi.rcMonitor.left)
                        mh = max(1, mi.rcMonitor.bottom - mi.rcMonitor.top)
                        if not minimized and width >= mw and height >= mh:
                            mon_full = True
                        mon_index = self._resolve_monitor_index(u32, hmon, mi)
            except Exception:
                pass

            if minimized:
                display_mode = "minimized"
            elif mon_full:
                try:
                    style = int(u32.GetWindowLongW(hwnd_i, GWL_STYLE))
                    display_mode = "borderless_fullscreen" if (style & WS_CAPTION) == 0 else "exclusive_fullscreen"
                except Exception:
                    display_mode = "borderless_fullscreen"
            elif maximized:
                display_mode = "maximized"
            else:
                display_mode = "windowed"

            category = _classify_window_category(title, proc_name, cls_name, display_mode)
            return {
                "hwnd": hwnd_i,
                "title": title,
                "process_name": proc_name,
                "pid": int(pid.value),
                "class_name": cls_name,
                "minimized": minimized,
                "maximized": maximized,
                "display_mode": display_mode,
                "monitor_index": mon_index,
                "rect": {"left": rect.left, "top": rect.top, "right": rect.right, "bottom": rect.bottom, "width": width, "height": height},
                "category": category,
                "timestamp": time.time(),
            }
        except Exception:
            return None

    def enumerate_visible_windows(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if os.name != "nt":
            return []
        out: list[dict[str, Any]] = []
        try:
            u32 = ctypes.windll.user32
            enum_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd: int, _lp: int) -> bool:
                if len(out) >= limit:
                    return False
                info = self.inspect_hwnd(int(hwnd))
                if info is not None:
                    out.append(info)
                return True

            u32.EnumWindows(enum_t(_cb), 0)
        except Exception:
            pass
        return out

    def get_active_window(self) -> dict[str, Any]:
        if os.name != "nt":
            return {}
        try:
            hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
            info = self.inspect_hwnd(hwnd)
            return info or {}
        except Exception:
            return {}

    def reconcile_once(self, *, source: str = "reconcile") -> dict[str, Any]:
        t0 = time.perf_counter()
        active = self.get_active_window()
        wins = self.enumerate_visible_windows(limit=60)
        if active:
            self.context_store.update_window_state(active_window=active, open_windows=wins, source=source)
            with self._lock:
                self._last_hwnd = int(active.get("hwnd") or 0)
                self._last_title = str(active.get("title") or "")
        elif wins:
            self.context_store.update_window_state(active_window=wins[0], open_windows=wins, source=source)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with self._lock:
            self._latency_ms.append(round(elapsed_ms, 3))
        return {"active_window": active, "open_windows_count": len(wins), "latency_ms": round(elapsed_ms, 3)}

    def get_taskbar_and_shell_state(self) -> dict[str, Any]:
        """Inspects taskbar window status and Start/Explorer visibility on Windows."""
        wins = self.enumerate_visible_windows(limit=60)
        explorers = [w for w in wins if w.get("category") == "file_explorer"]
        minimized = [w for w in wins if w.get("minimized")]
        return {
            "visible_windows_count": len(wins),
            "minimized_count": len(minimized),
            "file_explorers": [{"title": w["title"], "hwnd": w["hwnd"]} for w in explorers[:10]],
            "minimized_windows": [{"title": w["title"], "process_name": w["process_name"]} for w in minimized[:15]],
        }

    def latency_stats(self) -> dict[str, float]:
        with self._lock:
            arr = sorted(self._latency_ms)
        if not arr:
            return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0}
        p50 = arr[int(0.5 * (len(arr) - 1))]
        p95 = arr[int(0.95 * (len(arr) - 1))]
        return {"count": len(arr), "p50_ms": round(p50, 2), "p95_ms": round(p95, 2)}

    def start(self) -> None:
        with self._lock:
            reconcile_alive = bool(self._reconcile_thread and self._reconcile_thread.is_alive())
            hook_alive = (os.name != "nt") or bool(self._hook_thread and self._hook_thread.is_alive())
            if self._running and reconcile_alive and hook_alive:
                return
            first_start = not self._running
            self._running = True
            self._stop_evt.clear()
        if first_start:
            try:
                self.reconcile_once(source="startup")
            except Exception:
                pass
        with self._lock:
            if os.name == "nt" and not (self._hook_thread and self._hook_thread.is_alive()):
                self._hook_thread = threading.Thread(target=self._hook_loop, daemon=True, name="jarvis-win-hook")
                self._hook_thread.start()
            if not (self._reconcile_thread and self._reconcile_thread.is_alive()):
                self._reconcile_thread = threading.Thread(target=self._reconcile_loop, daemon=True, name="jarvis-win-reconcile")
                self._reconcile_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_evt.set()
            hook_tid = int(self._hook_thread_id or 0)
            hook_th = self._hook_thread
            rec_th = self._reconcile_thread
        if os.name == "nt" and hook_tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(hook_tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        for th in (hook_th, rec_th):
            if th is not None and th.is_alive():
                th.join(timeout=1.5)
        with self._lock:
            if not (self._hook_thread and self._hook_thread.is_alive()):
                self._hook_thread = None
                self._hook_cb = None
            if not (self._reconcile_thread and self._reconcile_thread.is_alive()):
                self._reconcile_thread = None

    def _on_win_event(
        self,
        _hook: Any,
        event_id: int,
        hwnd: Any,
        _id_obj: int,
        _id_child: int,
        _ev_thread: int,
        _ev_time: int,
    ) -> None:
        if not self._running or not hwnd:
            return
        try:
            t0 = time.perf_counter()
            hwnd_i = int(hwnd)
            info = self.inspect_hwnd(hwnd_i)
            if info is None:
                return
            with self._lock:
                last_hwnd = self._last_hwnd
                last_title = self._last_title
            should_update = int(event_id) in (
                EVENT_SYSTEM_FOREGROUND,
                EVENT_SYSTEM_MINIMIZESTART,
                EVENT_SYSTEM_MINIMIZEEND,
            ) or (hwnd_i == last_hwnd and info["title"] != last_title)
            if not should_update:
                return
            if self.context_store.paused:
                return
            self.context_store.update_window_state(active_window=info, source=f"hook_0x{int(event_id):04x}")
            with self._lock:
                self._last_hwnd = int(info["hwnd"])
                self._last_title = str(info["title"])
                self._latency_ms.append(round((time.perf_counter() - t0) * 1000.0, 3))
            if self.event_bus is not None:
                topic = "perception.focus_changed" if event_id == EVENT_SYSTEM_FOREGROUND else "perception.window_state_changed"
                self.event_bus.publish(topic, info)
        except Exception:
            return

    def _hook_loop(self) -> None:
        if os.name != "nt" or WIN_EVENT_PROC is None:
            return
        hooks: list[Any] = []
        u32: Any = None
        try:
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            u32.SetWinEventHook.argtypes = [
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HMODULE,
                WIN_EVENT_PROC,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
            ]
            u32.SetWinEventHook.restype = wintypes.HANDLE
            u32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
            u32.UnhookWinEvent.restype = wintypes.BOOL
            self._hook_thread_id = int(k32.GetCurrentThreadId())
            self._hook_cb = WIN_EVENT_PROC(self._on_win_event)
            hooks = [
                u32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, 0, self._hook_cb, 0, 0, WINEVENT_OUTOFCONTEXT),
                u32.SetWinEventHook(EVENT_SYSTEM_MINIMIZESTART, EVENT_SYSTEM_MINIMIZEEND, 0, self._hook_cb, 0, 0, WINEVENT_OUTOFCONTEXT),
                u32.SetWinEventHook(EVENT_OBJECT_NAMECHANGE, EVENT_OBJECT_NAMECHANGE, 0, self._hook_cb, 0, 0, WINEVENT_OUTOFCONTEXT),
            ]
            msg = wintypes.MSG()
            while self._running:
                ret = u32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
                if ret <= 0:
                    break
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if u32 is not None:
                for h in hooks:
                    if h:
                        try:
                            u32.UnhookWinEvent(h)
                        except Exception:
                            pass
            self._hook_thread_id = 0

    def _reconcile_loop(self) -> None:
        while not self._stop_evt.wait(self.reconcile_interval_s):
            try:
                if not self._running or self.context_store.paused:
                    continue
                self.reconcile_once(source="periodic_reconcile")
            except Exception:
                pass
