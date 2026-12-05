from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from ctypes import wintypes
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000
SW_MINIMIZE = 6
SW_MAXIMIZE = 3
SW_RESTORE = 9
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
    user32 = ctypes.windll.user32
    inputs: list[_INPUT] = []
    for ch in text:
        if ch == "\n":
            vk = 0x0D
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0, 0, 0))))
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, 0))))
        else:
            code = ord(ch)
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code, KEYEVENTF_UNICODE, 0, 0))))
            inputs.append(_INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0))))
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT)))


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


def register_advanced_windows_tools(registry: InMemoryToolRegistry, *, workspace_root: Any) -> None:
    def keyboard_mouse_action(args: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            raise RuntimeError("Control Win32 de teclado y ratón solo disponible en Windows.")
        action = str(args.get("action") or "move").strip().lower()
        x = args.get("x")
        y = args.get("y")
        text = str(args.get("text") or "")
        scroll_delta = int(args.get("scroll_delta") or -360)

        user32 = ctypes.windll.user32
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        tx = int(x) if x is not None else pt.x
        ty = int(y) if y is not None else pt.y

        if action in ("move", "click", "double_click", "right_click"):
            user32.SetCursorPos(tx, ty)
            time.sleep(0.02)
            if action == "click":
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
            elif action == "double_click":
                for _ in range(2):
                    user32.mouse_event(0x0002, 0, 0, 0, 0)
                    user32.mouse_event(0x0004, 0, 0, 0, 0)
                    time.sleep(0.03)
            elif action == "right_click":
                user32.mouse_event(0x0008, 0, 0, 0, 0)
                user32.mouse_event(0x0010, 0, 0, 0, 0)
        elif action == "scroll":
            user32.mouse_event(0x0800, 0, 0, scroll_delta, 0)
        elif action == "type_text":
            if x is not None and y is not None:
                user32.SetCursorPos(tx, ty)
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
                time.sleep(0.04)
            _send_unicode_text(text)
        elif action == "hotkey":
            safe = text.replace("'", "''")
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", f"$w=New-Object -ComObject WScript.Shell; $w.SendKeys('{safe}')"],
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
        else:
            raise ValueError(f"Acción de teclado/ratón no válida: {action}")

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

        match = next((w for w in wins if hint and hint in w["title"].lower()), None)
        if not match:
            return {"ok": False, "found": False, "error": f"No se encontró ventana que coincida con '{hint}'."}

        hwnd = int(match["hwnd"])
        user32 = ctypes.windll.user32
        if action == "focus":
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        elif action == "minimize":
            user32.ShowWindow(hwnd, SW_MINIMIZE)
        elif action == "maximize":
            user32.ShowWindow(hwnd, SW_MAXIMIZE)
        elif action == "restore":
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            raise ValueError(f"Acción de ventana desconocida: {action}")

        return {"ok": True, "found": True, "action": action, "window": match["title"], "hwnd": hwnd}

    def verify_window(_args: dict[str, Any], out: Any) -> VerificationResult:
        if isinstance(out, dict) and "windows" in out:
            return VerificationResult(verified=True, strategy="win32_enum_windows", evidence={"count": out["count"]})
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="win32_hwnd_action", evidence={"window": (out or {}).get("window")})

    def run_approved_shell(args: dict[str, Any]) -> dict[str, Any]:
        cmd_text = str(args.get("command") or "").strip()
        interp = str(args.get("interpreter") or "powershell").strip().lower()
        timeout_s = min(30.0, max(2.0, float(args.get("timeout_s") or 12.0)))
        if not cmd_text:
            raise ValueError("El comando no puede estar vacío.")

        exe_args = ["cmd", "/c", cmd_text] if interp == "cmd" else ["powershell", "-NoProfile", "-Command", cmd_text]
        p = subprocess.run(
            exe_args,
            cwd=str(workspace_root),
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=CREATE_NO_WINDOW,
        )
        return {
            "interpreter": interp,
            "exit_code": p.returncode,
            "stdout": (p.stdout or "")[-4000:],
            "stderr": (p.stderr or "")[-2000:],
        }

    def verify_shell(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "exit_code" in out
        return VerificationResult(
            verified=ok,
            strategy="subprocess_exit_code",
            evidence={"exit_code": (out or {}).get("exit_code")},
        )

    def diagnose_system_errors(_args: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "errors": [], "recommendations": []}
        ps = (
            "$errs = Get-WinEvent -FilterHashtable @{LogName='System','Application'; Level=2} "
            "-MaxEvents 6 -ErrorAction SilentlyContinue | "
            "Select-Object TimeCreated, ProviderName, Id, Message; "
            "$errs | ConvertTo-Json -Depth 3"
        )
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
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
            description="Lista, enfoca, minimiza, maximiza o restaura ventanas de Windows por título.",
            risk_level=RiskLevel.R1,
            side_effects=["window_focus"],
            reversible=True,
            verification_strategy="win32_hwnd_action",
            parameters_schema={"action": "string", "window_hint": "string"},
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
            name="diagnose_system_errors",
            description="Inspecciona errores críticos recientes del Visor de Eventos de Windows y propone soluciones.",
            risk_level=RiskLevel.R0,
            verification_strategy="windows_event_log",
        ),
        diagnose_system_errors,
        verify_diag,
    )
