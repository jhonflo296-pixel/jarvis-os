from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import time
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
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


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
    if os.name != "nt":
        return tx, ty
    user32 = ctypes.windll.user32
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    sx, sy = int(pt.x), int(pt.y)
    steps_n = max(1, int(steps))
    delay = max(0.004, float(duration_s) / steps_n)
    for i in range(1, steps_n + 1):
        t = i / steps_n
        ease = 1.0 - ((1.0 - t) ** 3)
        cx = int(round(sx + (tx - sx) * ease))
        cy = int(round(sy + (ty - sy) * ease))
        user32.SetCursorPos(cx, cy)
        if event_bus is not None and (i == 1 or i % 2 == 0 or i == steps_n):
            event_bus.publish("agent.cursor", {"state": "move", "x": cx, "y": cy, "label": label})
        time.sleep(delay)
    after_pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(after_pt))
    return int(after_pt.x), int(after_pt.y)


def perform_click_at(
    tx: int,
    ty: int,
    *,
    action: str = "click",
    event_bus: Any = None,
    label: str = "",
) -> tuple[int, int]:
    """Smoothly moves JARVIS cursor + OS pointer and executes a verified Win32 mouse action."""
    ax, ay = smooth_move_cursor(tx, ty, event_bus=event_bus, label=label)
    if os.name != "nt":
        return ax, ay
    user32 = ctypes.windll.user32
    if event_bus is not None:
        event_bus.publish("agent.cursor", {"state": action, "x": ax, "y": ay, "label": label})
    if action == "click":
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
    elif action == "double_click":
        for _ in range(2):
            user32.mouse_event(0x0002, 0, 0, 0, 0)
            user32.mouse_event(0x0004, 0, 0, 0, 0)
            time.sleep(0.035)
    elif action == "right_click":
        user32.mouse_event(0x0008, 0, 0, 0, 0)
        user32.mouse_event(0x0010, 0, 0, 0, 0)
    return ax, ay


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

_APP_WINDOW_ALIASES: dict[str, tuple[str, ...]] = {
    "antigravity": ("antigravity",),
    "vscode": ("visual studio code", "code"),
    "vs code": ("visual studio code", "code"),
    "code": ("visual studio code", "code"),
    "chrome": ("google chrome", "chrome"),
    "google chrome": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "msedge"),
    "msedge": ("microsoft edge", "msedge"),
    "bloc de notas": ("bloc de notas", "notepad"),
    "notepad": ("notepad", "bloc de notas"),
    "calculadora": ("calculadora", "calculator", "calc"),
    "calc": ("calculadora", "calculator", "calc"),
    "spotify": ("spotify",),
    "discord": ("discord",),
    "whatsapp": ("whatsapp",),
    "telegram": ("telegram",),
    "word": ("word", "winword"),
    "excel": ("excel",),
    "explorador": ("explorador", "file explorer", "explorer"),
    "explorer": ("explorador", "file explorer", "explorer"),
    "administrador de tareas": ("administrador de tareas", "task manager", "taskmgr"),
    "task manager": ("task manager", "administrador de tareas", "taskmgr"),
    "taskmgr": ("administrador de tareas", "task manager", "taskmgr"),
    "barra de tareas": ("barra de tareas", "taskbar", "configuración"),
    "taskbar": ("taskbar", "barra de tareas", "configuración"),
    "configuracion": ("configuración", "settings"),
    "configuración": ("configuración", "settings"),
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
    "whatsapp",
    "youtube",
    "messenger",
    "instagram",
    "facebook",
    "telegram",
    "twitter",
    "discord",
)

_BROWSER_TITLE_SUFFIXES = (" - google chrome", " - microsoft edge", " - mozilla firefox")


def _find_matching_desktop_window(app_name: str, windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Finds an existing desktop window matching app_name while strictly avoiding browser/WhatsApp hijacks."""
    norm = re.sub(r"\s+", " ", (app_name or "").strip().lower())
    if not norm:
        return None
    hints = list(_APP_WINDOW_ALIASES.get(norm, (norm,)))
    if norm not in hints:
        hints.insert(0, norm)
    wants_browser_or_chat = any(tok in norm for tok in _BROWSER_OR_CHAT_TOKENS)

    native_matches: list[dict[str, Any]] = []
    browser_matches: list[dict[str, Any]] = []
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
        if not any(h in tl for h in hints):
            continue
        is_browser_tab = ("whatsapp" in tl) or any(tl.endswith(sfx) for sfx in _BROWSER_TITLE_SUFFIXES)
        if not wants_browser_or_chat:
            if is_browser_tab:
                continue
            native_matches.append(win)
        else:
            if is_browser_tab:
                browser_matches.append(win)
            else:
                native_matches.append(win)

    if native_matches:
        return native_matches[0]
    if wants_browser_or_chat and browser_matches:
        return browser_matches[0]
    return None


def _resolve_installed_app_launch_target(app_name: str) -> tuple[str, str] | None:
    """Resolves a local executable or Start Menu/Desktop .lnk shortcut for app_name without opening web chats."""
    norm = re.sub(r"\s+", " ", (app_name or "").strip().lower())
    if not norm:
        return None
    hints = list(_APP_WINDOW_ALIASES.get(norm, (norm,)))
    if norm not in hints:
        hints.insert(0, norm)

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    prog_files = os.environ.get("PROGRAMFILES", "").strip()
    prog_files_x86 = os.environ.get("PROGRAMFILES(X86)", "").strip()

    def _p(base: str, *parts: str) -> str:
        return str(Path(base).joinpath(*parts)) if base else ""

    known_exes: dict[str, tuple[str, ...]] = {
        "antigravity": (
            _p(local_app, "Programs", "Antigravity", "Antigravity.exe"),
            _p(prog_files, "Antigravity", "Antigravity.exe"),
        ),
        "chrome": (
            _p(prog_files, "Google", "Chrome", "Application", "chrome.exe"),
            _p(prog_files_x86, "Google", "Chrome", "Application", "chrome.exe"),
        ),
        "vscode": (
            _p(local_app, "Programs", "Microsoft VS Code", "Code.exe"),
            _p(prog_files, "Microsoft VS Code", "Code.exe"),
        ),
        "vs code": (
            _p(local_app, "Programs", "Microsoft VS Code", "Code.exe"),
        ),
        "notepad": ("C:\\Windows\\System32\\notepad.exe",),
        "bloc de notas": ("C:\\Windows\\System32\\notepad.exe",),
        "calculadora": ("C:\\Windows\\System32\\calc.exe",),
        "calc": ("C:\\Windows\\System32\\calc.exe",),
        "edge": (
            _p(prog_files_x86, "Microsoft", "Edge", "Application", "msedge.exe"),
            _p(prog_files, "Microsoft", "Edge", "Application", "msedge.exe"),
        ),
        "taskmgr": ("C:\\Windows\\System32\\Taskmgr.exe",),
        "administrador de tareas": ("C:\\Windows\\System32\\Taskmgr.exe",),
        "panel de control": ("C:\\Windows\\System32\\control.exe",),
        "cmd": ("C:\\Windows\\System32\\cmd.exe",),
        "powershell": ("C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",),
        "paint": ("C:\\Windows\\System32\\mspaint.exe",),
        "mspaint": ("C:\\Windows\\System32\\mspaint.exe",),
    }
    for cand in known_exes.get(norm, ()):
        if cand and Path(cand).is_file():
            return ("exe", cand)

    for h in hints:
        exe_cand = shutil.which(h) or shutil.which(f"{h}.exe")
        if exe_cand and Path(exe_cand).is_file():
            return ("exe", exe_cand)

    if local_app:
        titled = norm.replace(" ", "")
        for folder in (norm.title(), titled, norm):
            p = Path(local_app) / "Programs" / folder / f"{folder}.exe"
            if p.is_file():
                return ("exe", str(p))

    search_roots: list[Path] = []
    for env_key, rel_parts in (
        ("APPDATA", ("Microsoft", "Windows", "Start Menu", "Programs")),
        ("PROGRAMDATA", ("Microsoft", "Windows", "Start Menu", "Programs")),
        ("USERPROFILE", ("Desktop",)),
    ):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            search_roots.append(Path(env_val).joinpath(*rel_parts))
    for root in search_roots:
        if not root.exists():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                stem_low = lnk.stem.lower()
                if "jarvis" in stem_low and "jarvis" not in norm:
                    continue
                if any(h in stem_low for h in hints):
                    return ("lnk", str(lnk))
        except Exception:
            continue
    return None


def _focus_hwnd_win32(hwnd: int) -> bool:
    if os.name != "nt" or hwnd <= 0:
        return False
    try:
        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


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

        try:
            if action == "move":
                smooth_move_cursor(tx, ty, event_bus=event_bus, label=label)
            elif action in ("click", "double_click", "right_click"):
                perform_click_at(tx, ty, action=action, event_bus=event_bus, label=label)
            elif action == "scroll":
                if event_bus is not None:
                    event_bus.publish("agent.cursor", {"state": "move", "x": tx, "y": ty, "label": "Desplazando"})
                user32.mouse_event(0x0800, 0, 0, scroll_delta, 0)
            elif action == "type_text":
                if x is not None and y is not None:
                    perform_click_at(tx, ty, action="click", event_bus=event_bus, label=label)
                    time.sleep(0.05)
                if text:
                    _send_unicode_text(text)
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
        return {"action": action, "target_xy": [tx, ty], "actual_xy": [after_pt.x, after_pt.y], "text_len": len(text)}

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

        if os.name != "nt":
            return {"ok": False, "found": False, "error": "Gestión Win32 de ventanas solo disponible en Windows."}

        match = next((w for w in wins if hint and hint in w["title"].lower()), None)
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
        raw_req = str(args.get("app_name") or args.get("app") or "").strip()
        if not raw_req:
            raise ValueError("Debes indicar el nombre de la aplicación o carpeta a abrir o enfocar.")
        app_name = re.sub(
            r"^(?:(?:la\s+)?carpeta\s+|(?:el\s+)?directorio\s+|(?:el|la|los|las)\s+(?:app\s+|aplicaci[oó]n\s+|programa\s+|ventana\s+|panel\s+)?|mi\s+(?:carpeta\s+|app\s+)?|mis\s+)",
            "",
            raw_req,
            flags=re.IGNORECASE,
        ).strip() or raw_req
        dry_run = bool(args.get("dry_run", False))
        win_override = args.get("windows_override")
        wins = list(win_override) if isinstance(win_override, list) else _enum_visible_windows()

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

        target = _resolve_installed_app_launch_target(app_name) if win_override is None else None
        if target is not None:
            kind, path = target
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

    registry.register(
        ToolSpec(
            name="keyboard_mouse_action",
            description="Control real de teclado y ratón (move, click, double_click, right_click, scroll, type_text, hotkey) con escala DPI.",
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
            description="Abre o enfoca cualquier aplicación o ventana local de Windows (ej. 'Antigravity', 'Chrome', 'VS Code', 'Spotify', 'Calculadora') sin confundirla con chats ni WhatsApp.",
            risk_level=RiskLevel.R1,
            side_effects=["window_focus_or_app_launch"],
            reversible=True,
            verification_strategy="app_focused_or_launched",
            parameters_schema={"app_name": "string", "dry_run": "boolean"},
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
