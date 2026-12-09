from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.state import CancellationToken
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000

APP_ALIASES: dict[str, str] = {
    "notepad": "notepad.exe",
    "bloc de notas": "notepad.exe",
    "calc": "calc.exe",
    "calculadora": "calc.exe",
    "explorer": "explorer.exe",
    "explorador": "explorer.exe",
    "chrome": "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "code": "code",
    "wt": "wt.exe",
    "terminal": "wt.exe",
    "taskmgr": "taskmgr.exe",
    "administrador de tareas": "taskmgr.exe",
    "control": "control.exe",
    "panel de control": "control.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
}


def inspect_window_uia_tree(window_hint: str = "", max_controls: int = 35) -> dict[str, Any]:
    """
    Uses Windows UI Automation (`System.Windows.Automation`) via fixed parameterized script (no model-generated code)
    to extract semantic UI controls (`Name`, `AutomationId`, `ControlType`, `BoundingRectangle`).
    """
    safe_hint = window_hint.replace("'", "")[:60]
    ps_script = f"""
Add-Type -AssemblyName UIAutomationClient
$root = [System.Windows.Automation.AutomationElement]::RootElement
$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$targetWin = $null
foreach ($w in $wins) {{
    $n = $w.Current.Name
    if ([string]::IsNullOrWhiteSpace($n)) {{ continue }}
    if ('{safe_hint}' -eq '' -or $n -like '*{safe_hint}*') {{ $targetWin = $w; break }}
}}
if (-not $targetWin) {{
    @{{ found = $false; controls = @() }} | ConvertTo-Json -Depth 4
    exit 0
}}
$ctrls = $targetWin.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
$list = @()
$limit = {int(max_controls)}
foreach ($c in $ctrls) {{
    if ($list.Count -ge $limit) {{ break }}
    $rect = $c.Current.BoundingRectangle
    if ($rect.Width -le 0 -or $rect.Height -le 0) {{ continue }}
    $list += @{{
        name = $c.Current.Name
        automation_id = $c.Current.AutomationId
        control_type = $c.Current.ControlType.ProgrammaticName
        rect = @{{ x = [int]$rect.X; y = [int]$rect.Y; w = [int]$rect.Width; h = [int]$rect.Height }}
    }}
}}
@{{ found = $true; window_title = $targetWin.Current.Name; controls = $list }} | ConvertTo-Json -Depth 5
"""
    if os.name != "nt":
        return {"found": False, "controls": []}
    p = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=8,
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        return json.loads(p.stdout or "{}")
    except Exception:
        return {"found": False, "raw": (p.stdout or "")[:500]}


def register_windows_tools(
    registry: InMemoryToolRegistry,
    *,
    allowed_applications: list[str],
    protected_processes: set[str],
    cancel_token: CancellationToken | None = None,
    permission_checker: Callable[[str], bool] | None = None,
) -> None:
    allowed_set = {a.lower() for a in allowed_applications}

    def open_application(args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("app") or "").strip().lower()
        target = APP_ALIASES.get(raw, raw)
        exe_name = Path(target).name.lower()
        dynamically_allowed = bool(
            permission_checker and (permission_checker(raw) or permission_checker(exe_name))
        )
        if not dynamically_allowed and exe_name not in allowed_set and raw not in allowed_set:
            raise PermissionError(f"Aplicación no incluida en lista permitida: {raw}")

        # Launch safely with shell=False; fall back to Win32 ShellExecute on elevation-gated utilities (e.g. taskmgr.exe)
        try:
            proc = subprocess.Popen(
                [target],
                shell=False,
                creationflags=CREATE_NO_WINDOW if exe_name in ("powershell.exe",) else 0,
            )
        except OSError as exc:
            if os.name == "nt" and (getattr(exc, "winerror", None) == 740 or exe_name == "taskmgr.exe"):
                os.startfile(target)
                time.sleep(0.35)
                found_pid = 0
                for p in psutil.process_iter(["pid", "name"]):
                    if (p.info.get("name") or "").lower() == exe_name:
                        found_pid = int(p.info["pid"])
                        break
                return {
                    "app": raw,
                    "executable": target,
                    "pid": found_pid,
                    "pid_alive": found_pid > 0,
                    "launched_via_shell": True,
                }
            raise
        if cancel_token:
            cancel_token.register_pid(proc.pid)
        time.sleep(0.25)
        alive = psutil.pid_exists(proc.pid)
        return {"app": raw, "executable": target, "pid": proc.pid, "pid_alive": alive}

    def verify_open_app(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="pid_exists")
        pid = int(out.get("pid") or 0)
        exe = Path(str(out.get("executable") or "")).stem.lower()
        pid_live = psutil.pid_exists(pid)
        # Note: Windows UWP apps (e.g. calc.exe) hand off to ApplicationFrameHost/CalculatorApp
        proc_found = pid_live or any(exe in (p.info.get("name") or "").lower() for p in psutil.process_iter(["name"]))
        return VerificationResult(
            verified=bool(proc_found),
            strategy="psutil_pid_or_process_table",
            evidence={"pid": pid, "pid_alive": pid_live, "process_present": proc_found},
        )

    def list_processes(args: dict[str, Any]) -> dict[str, Any]:
        limit = min(50, max(5, int(args.get("limit") or 20)))
        procs = []
        for p in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                mi = p.info.get("memory_info")
                rss_mb = round(mi.rss / (1024 * 1024), 1) if mi else 0.0
                procs.append({"pid": p.info["pid"], "name": p.info["name"], "ram_mb": rss_mb})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        procs.sort(key=lambda x: x["ram_mb"], reverse=True)
        return {"processes": procs[:limit]}

    def verify_list_procs(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and len(out.get("processes", [])) > 0
        return VerificationResult(verified=ok, strategy="process_count", evidence={"count": len((out or {}).get("processes", []))})

    def terminate_process(args: dict[str, Any]) -> dict[str, Any]:
        pid = int(args.get("pid") or 0)
        pname = str(args.get("process_name") or "").lower()
        if not pid:
            raise ValueError("Se requiere PID válido")
        proc = psutil.Process(pid)
        actual_name = proc.name().lower()
        if actual_name in protected_processes or pname in protected_processes:
            raise PermissionError(f"Proceso crítico protegido: {actual_name}")
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except psutil.TimeoutExpired:
            proc.kill()
        return {"terminated_pid": pid, "name": actual_name, "alive_after": psutil.pid_exists(pid)}

    def verify_terminate(_args: dict[str, Any], out: Any) -> VerificationResult:
        pid = int((out or {}).get("terminated_pid") or 0)
        alive = psutil.pid_exists(pid)
        return VerificationResult(verified=not alive, strategy="pid_absent", evidence={"pid": pid, "alive": alive})

    def uia_handler(args: dict[str, Any]) -> dict[str, Any]:
        return inspect_window_uia_tree(str(args.get("window_hint") or ""))

    def uia_verifier(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("found"))
        return VerificationResult(verified=ok, strategy="uia_controls_found", evidence={"controls_count": len((out or {}).get("controls", []))})

    def get_active_window(_args: dict[str, Any]) -> dict[str, Any]:
        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        title = ""
        if hwnd:
            ln = u.GetWindowTextLengthW(hwnd)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                u.GetWindowTextW(hwnd, buf, ln + 1)
                title = buf.value
        return {"hwnd": int(hwnd), "title": title}

    registry.register(
        ToolSpec(
            name="open_application",
            description="Abre una aplicación Windows permitida mediante subprocess con shell=False y confirma su PID.",
            risk_level=RiskLevel.R1,
            side_effects=["process_spawn"],
            reversible=True,
            verification_strategy="psutil_pid_or_process_table",
            parameters_schema={"app": "string"},
        ),
        open_application,
        verify_open_app,
    )
    registry.register(
        ToolSpec(
            name="list_processes",
            description="Lista procesos activos ordenados por consumo real de RAM.",
            risk_level=RiskLevel.R0,
            verification_strategy="process_count",
        ),
        list_processes,
        verify_list_procs,
    )
    registry.register(
        ToolSpec(
            name="terminate_process",
            description="Finaliza un proceso no crítico aprobado explícitamente por PID (R2; bloquea críticos como R3).",
            risk_level=RiskLevel.R2,
            side_effects=["process_terminate"],
            verification_strategy="pid_absent",
            parameters_schema={"pid": "integer", "process_name": "string"},
        ),
        terminate_process,
        verify_terminate,
    )
    registry.register(
        ToolSpec(
            name="inspect_window_uia",
            description="Obtiene controles semánticos reales mediante Windows UI Automation.",
            risk_level=RiskLevel.R0,
            verification_strategy="uia_controls_found",
            parameters_schema={"window_hint": "string"},
        ),
        uia_handler,
        uia_verifier,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="get_active_window",
            description="Obtiene el título de la ventana activa de Windows.",
            risk_level=RiskLevel.R0,
            verification_strategy="none",
        ),
        get_active_window,
        untrusted_output=True,
    )
