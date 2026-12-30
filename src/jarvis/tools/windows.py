from __future__ import annotations

import ctypes
import json
import os
import re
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


_INTERACTIVE_UIA_TYPES: frozenset[str] = frozenset({
    "ControlType.Button",
    "ControlType.Edit",
    "ControlType.MenuItem",
    "ControlType.TabItem",
    "ControlType.Hyperlink",
    "ControlType.CheckBox",
    "ControlType.RadioButton",
    "ControlType.ComboBox",
    "ControlType.ListItem",
    "ControlType.SplitButton",
    "ControlType.Slider",
    "ControlType.Document",
})

_CONTAINER_UIA_TYPES: frozenset[str] = frozenset({
    "ControlType.Pane",
    "ControlType.Group",
    "ControlType.Custom",
    "ControlType.ScrollBar",
    "ControlType.Thumb",
    "ControlType.Separator",
})


def _prioritize_uia_controls(raw_controls: Any, *, max_controls: int = 35) -> list[dict[str, Any]]:
    """
    Normalizes UIA controls, preserves all password fields (with masked text & `is_password=True`),
    skips unnamed empty container nodes, and prioritizes interactive controls before non-interactive ones.
    """
    if isinstance(raw_controls, dict):
        items = [raw_controls]
    elif isinstance(raw_controls, list):
        items = [c for c in raw_controls if isinstance(c, dict)]
    else:
        return []

    pw_list: list[dict[str, Any]] = []
    interactive_list: list[dict[str, Any]] = []
    other_list: list[dict[str, Any]] = []

    for ctrl in items:
        ctype = str(ctrl.get("control_type") or "").strip()
        name = str(ctrl.get("name") or "").strip()
        aid = str(ctrl.get("automation_id") or "").strip()
        is_pw = bool(ctrl.get("is_password") or ctrl.get("IsPassword"))
        is_interactive = bool(ctrl.get("is_interactive")) or (ctype in _INTERACTIVE_UIA_TYPES)
        if not is_pw and not is_interactive and ctype in _CONTAINER_UIA_TYPES and not name and not aid:
            continue
        norm = dict(ctrl)
        norm["name"] = "[campo sensible oculto]" if is_pw else name
        norm["automation_id"] = aid
        norm["control_type"] = ctype
        norm["is_password"] = is_pw
        norm["is_interactive"] = is_interactive
        if is_pw:
            pw_list.append(norm)
        elif is_interactive:
            interactive_list.append(norm)
        else:
            other_list.append(norm)

    limit = max(1, int(max_controls))
    out: list[dict[str, Any]] = list(pw_list)
    for item in interactive_list:
        if len(out) >= limit:
            break
        out.append(item)
    for item in other_list:
        if len(out) >= limit:
            break
        out.append(item)
    return out


def inspect_window_uia_tree(window_hint: str = "", max_controls: int = 35) -> dict[str, Any]:
    """
    Uses Windows UI Automation (`System.Windows.Automation`) via fixed parameterized script (no model-generated code)
    to extract semantic UI controls (`Name`, `AutomationId`, `ControlType`, `IsPassword`, `BoundingRectangle`),
    prioritizing password and interactive controls over empty structural containers.
    """
    if os.name != "nt":
        return {"found": False, "controls": []}
    safe_hint = re.sub(r"[\r\n\x00`'\[\]\*\?]", "", str(window_hint or ""))[:60]
    try:
        limit_val = max(1, min(100, int(max_controls)))
    except (TypeError, ValueError):
        limit_val = 35
    ps_script = f"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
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
$interactiveTypes = @(
    'ControlType.Button','ControlType.Edit','ControlType.MenuItem',
    'ControlType.TabItem','ControlType.Hyperlink','ControlType.CheckBox',
    'ControlType.RadioButton','ControlType.ComboBox','ControlType.ListItem',
    'ControlType.SplitButton','ControlType.Slider','ControlType.Document'
)
$containerTypes = @(
    'ControlType.Pane','ControlType.Group','ControlType.Custom',
    'ControlType.ScrollBar','ControlType.Thumb','ControlType.Separator'
)
$pwList = @()
$interactiveList = @()
$otherList = @()
$limit = {limit_val}
$maxScan = [Math]::Max($limit * 12, 400)
$scanned = 0
foreach ($c in $ctrls) {{
    $scanned++
    if ($scanned -gt $maxScan) {{ break }}
    try {{
        $rect = $c.Current.BoundingRectangle
        if ($rect.Width -le 0 -or $rect.Height -le 0) {{ continue }}
        $ctype = [string]$c.Current.ControlType.ProgrammaticName
        $cname = [string]$c.Current.Name
        $caid = [string]$c.Current.AutomationId
        $isPw = [bool]$c.Current.IsPassword
    }} catch {{ continue }}
    $isInteractive = $interactiveTypes -contains $ctype
    if (-not $isPw -and -not $isInteractive -and ($containerTypes -contains $ctype) -and [string]::IsNullOrWhiteSpace($cname) -and [string]::IsNullOrWhiteSpace($caid)) {{
        continue
    }}
    $safeName = if ($isPw) {{ '[campo sensible oculto]' }} else {{ $cname }}
    $item = @{{
        name = $safeName
        automation_id = $caid
        control_type = $ctype
        is_password = $isPw
        is_interactive = $isInteractive
        rect = @{{ x = [int]$rect.X; y = [int]$rect.Y; w = [int]$rect.Width; h = [int]$rect.Height }}
    }}
    if ($isPw) {{
        $pwList += $item
    }} elseif ($isInteractive) {{
        if ($interactiveList.Count -lt $limit) {{ $interactiveList += $item }}
    }} else {{
        if ($otherList.Count -lt $limit) {{ $otherList += $item }}
    }}
}}
$list = @()
foreach ($x in $pwList) {{ $list += $x }}
foreach ($x in $interactiveList) {{
    if ($list.Count -ge $limit) {{ break }}
    $list += $x
}}
foreach ($x in $otherList) {{
    if ($list.Count -ge $limit) {{ break }}
    $list += $x
}}
@{{ found = $true; window_title = $targetWin.Current.Name; controls = @($list) }} | ConvertTo-Json -Depth 5
"""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"found": False, "controls": [], "timeout": True, "error": "Tiempo de espera agotado al inspeccionar UIA."}
    except OSError as exc:
        return {"found": False, "controls": [], "error": f"Error lanzando PowerShell UIA: {type(exc).__name__}"}

    try:
        parsed = json.loads(p.stdout or "{}")
        if not isinstance(parsed, dict):
            return {"found": False, "controls": []}
        if "controls" in parsed:
            parsed["controls"] = _prioritize_uia_controls(parsed.get("controls"), max_controls=limit_val)
        return parsed
    except Exception:
        return {"found": False, "controls": [], "raw": (p.stdout or "")[:500]}


def _poll_spawned_process(
    proc: Any,
    *,
    max_wait_s: float = 0.25,
    poll_interval_s: float = 0.02,
) -> tuple[bool, int | None]:
    """Bounded fast poll after `Popen`: returns `(pid_alive, exit_code)` as soon as confirmed.

    Polls in ~20ms steps up to `max_wait_s` instead of sleeping an unconditional 0.25s floor,
    while catching immediate crashes / non-zero exit codes reliably.
    """
    pid = int(getattr(proc, "pid", 0) or 0)
    poll_fn = getattr(proc, "poll", None)
    deadline = time.monotonic() + max(0.0, float(max_wait_s))
    step = max(0.005, min(0.025, float(poll_interval_s)))
    settled = False

    while True:
        rc: int | None = None
        if callable(poll_fn):
            try:
                rc = poll_fn()
            except Exception:
                rc = None
        if rc is not None:
            return False, int(rc)
        alive = pid > 0 and psutil.pid_exists(pid)
        if alive and settled:
            return True, None
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            if callable(poll_fn):
                try:
                    rc = poll_fn()
                except Exception:
                    rc = None
                if rc is not None:
                    return False, int(rc)
            return (pid > 0 and psutil.pid_exists(pid)), None
        time.sleep(min(step, remaining))
        settled = True


def _poll_process_by_name(
    exe_name: str,
    *,
    max_wait_s: float = 0.35,
    poll_interval_s: float = 0.025,
) -> int:
    """Bounded fast poll for ShellExecute-launched processes returning first matching PID."""
    target = str(exe_name or "").strip().lower()
    if not target:
        return 0
    deadline = time.monotonic() + max(0.0, float(max_wait_s))
    step = max(0.005, min(0.03, float(poll_interval_s)))
    while True:
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if (p.info.get("name") or "").lower() == target:
                    return int(p.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return 0
        time.sleep(min(step, remaining))


def register_windows_tools(
    registry: InMemoryToolRegistry,
    *,
    allowed_applications: list[str],
    protected_processes: set[str],
    cancel_token: CancellationToken | None = None,
    permission_checker: Callable[[str], bool] | None = None,
) -> None:
    allowed_set = {a.lower() for a in allowed_applications}
    norm_protected = {p.lower() for p in protected_processes}
    protected_stems = {p[:-4] if p.endswith(".exe") else p for p in norm_protected}

    def open_application(args: dict[str, Any]) -> dict[str, Any]:
        raw = str(args.get("app") or "").strip().lower()
        if not raw:
            raise ValueError("Debes indicar el nombre de la aplicación a abrir.")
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
                found_pid = _poll_process_by_name(exe_name, max_wait_s=0.35, poll_interval_s=0.025)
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
        alive, exit_code = _poll_spawned_process(proc, max_wait_s=0.25, poll_interval_s=0.02)
        out: dict[str, Any] = {
            "app": raw,
            "executable": target,
            "pid": proc.pid,
            "pid_alive": alive,
        }
        if exit_code is not None:
            out["exit_code"] = exit_code
            if exit_code != 0:
                out["ok"] = False
                out["error"] = f"La aplicación '{raw}' terminó inmediatamente con código de salida {exit_code}."
        return out

    def verify_open_app(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="pid_exists")
        exit_code = out.get("exit_code")
        if exit_code is not None and int(exit_code) != 0:
            return VerificationResult(
                verified=False,
                strategy="process_exit_code",
                evidence={
                    "pid": int(out.get("pid") or 0),
                    "pid_alive": False,
                    "exit_code": int(exit_code),
                    "process_present": False,
                },
                message=str(out.get("error") or f"El proceso finalizó con código {exit_code}."),
            )
        pid = int(out.get("pid") or 0)
        exe = Path(str(out.get("executable") or "")).stem.lower()
        pid_live = pid > 0 and psutil.pid_exists(pid)
        proc_found = pid_live
        if not proc_found and exe:
            for p in psutil.process_iter(["name"]):
                try:
                    if exe in str(p.info.get("name") or "").lower():
                        proc_found = True
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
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
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        procs.sort(key=lambda x: x["ram_mb"], reverse=True)
        return {"processes": procs[:limit]}

    def verify_list_procs(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and len(out.get("processes", [])) > 0
        return VerificationResult(verified=ok, strategy="process_count", evidence={"count": len((out or {}).get("processes", []))})

    def terminate_process(args: dict[str, Any]) -> dict[str, Any]:
        try:
            pid = int(args.get("pid") or 0)
        except (TypeError, ValueError):
            raise ValueError("Se requiere PID válido") from None
        pname = str(args.get("process_name") or "").strip().lower()
        p_stem = pname[:-4] if pname.endswith(".exe") else pname
        if pid <= 0:
            raise ValueError("Se requiere PID válido")
        if pid <= 4 or pid in (os.getpid(), os.getppid()):
            raise PermissionError(f"Proceso crítico del sistema o del propio agente protegido: PID {pid}")
        if pname in norm_protected or (p_stem and p_stem in protected_stems):
            raise PermissionError(f"Proceso crítico protegido: {pname}")
        try:
            proc = psutil.Process(pid)
            actual_name = proc.name().lower()
        except psutil.NoSuchProcess:
            raise ValueError(f"El proceso con PID {pid} no existe o ya finalizó.") from None
        except psutil.AccessDenied:
            raise PermissionError(f"Acceso denegado por Windows al proceso protegido PID {pid}.") from None
        actual_stem = actual_name[:-4] if actual_name.endswith(".exe") else actual_name
        if actual_name in norm_protected or actual_stem in protected_stems:
            raise PermissionError(f"Proceso crítico protegido: {actual_name}")
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except psutil.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1.0)
        except psutil.AccessDenied:
            raise PermissionError(f"Windows bloqueó el cierre del proceso protegido: {actual_name}") from None
        except psutil.NoSuchProcess:
            pass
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
        if os.name != "nt":
            return {"hwnd": 0, "title": ""}
        try:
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
        except Exception:
            return {"hwnd": 0, "title": ""}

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
