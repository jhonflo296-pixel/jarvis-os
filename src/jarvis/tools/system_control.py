from __future__ import annotations

import ctypes
import os
import subprocess
import time
import unicodedata
from ctypes import wintypes
from pathlib import Path
from typing import Any

import psutil

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.hardware import collect_real_hardware_telemetry
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows_control import WM_CLOSE, _enum_visible_windows, send_vk_combo

if os.name == "nt":
    import winreg
else:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]

CORE_PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "csrss.exe",
        "lsass.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "smss.exe",
        "svchost.exe",
        "explorer.exe",
        "dwm.exe",
        "system",
        "system idle process",
        "registry",
        "memory compression",
        "memcompression",
        "audiodg.exe",
        "sihost.exe",
        "ctfmon.exe",
        "fontdrvhost.exe",
        "taskmgr.exe",
        "searchhost.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "textinputhost.exe",
        "runtimebroker.exe",
        "securityhealthservice.exe",
        "msmpeng.exe",
    }
)

# Canonical panel key -> (aliases, launch_kind, target_or_uri, spanish_label)
WINDOWS_SYSTEM_PANELS: dict[str, tuple[tuple[str, ...], str, str, str]] = {
    "task_manager": (
        ("administrador de tareas", "gestor de tareas", "task manager", "taskmgr", "taskmgr.exe"),
        "shell",
        "taskmgr.exe",
        "Administrador de tareas",
    ),
    "taskbar": (
        ("barra de tareas", "taskbar", "configuracion de barra de tareas", "configuración de barra de tareas", "ajustes de barra de tareas"),
        "uri",
        "ms-settings:taskbar",
        "Configuración de barra de tareas",
    ),
    "startup_apps": (
        ("aplicaciones de inicio", "apps de inicio", "programas de inicio", "inicio automatico", "inicio automático", "arranque"),
        "uri",
        "ms-settings:startupapps",
        "Aplicaciones de inicio",
    ),
    "settings": (
        ("configuracion", "configuración", "configuracion de windows", "configuración de windows", "ajustes", "settings"),
        "uri",
        "ms-settings:",
        "Configuración de Windows",
    ),
    "control_panel": (
        ("panel de control", "control panel", "control.exe"),
        "shell",
        "control.exe",
        "Panel de control",
    ),
    "resource_monitor": (
        ("monitor de recursos", "resource monitor", "resmon", "perfmon"),
        "exe_args",
        "perfmon.exe|/res",
        "Monitor de recursos",
    ),
    "sound": (
        ("sonido", "configuracion de sonido", "configuración de sonido"),
        "uri",
        "ms-settings:sound",
        "Configuración de sonido",
    ),
    "network": (
        ("wifi", "wi-fi", "red", "redes", "configuracion de red", "configuración de red"),
        "uri",
        "ms-settings:network-wifi",
        "Red y Wi-Fi",
    ),
    "bluetooth": (
        ("bluetooth",),
        "uri",
        "ms-settings:bluetooth",
        "Bluetooth y dispositivos",
    ),
    "display": (
        ("pantalla", "configuracion de pantalla", "configuración de pantalla", "monitor"),
        "uri",
        "ms-settings:display",
        "Configuración de pantalla",
    ),
    "battery": (
        ("bateria", "batería", "energia", "energía", "ahorro de energia", "ahorro de energía"),
        "uri",
        "ms-settings:batterysaver",
        "Energía y batería",
    ),
    "storage": (
        ("almacenamiento", "espacio en disco"),
        "uri",
        "ms-settings:storagesense",
        "Almacenamiento",
    ),
    "windows_update": (
        ("windows update", "actualizaciones", "actualizacion de windows", "actualización de windows"),
        "uri",
        "ms-settings:windowsupdate",
        "Windows Update",
    ),
    "device_manager": (
        ("administrador de dispositivos", "dispositivos", "devmgmt"),
        "shell",
        "devmgmt.msc",
        "Administrador de dispositivos",
    ),
    "services": (
        ("servicios", "services", "servicios de windows", "services.msc"),
        "shell",
        "services.msc",
        "Servicios de Windows",
    ),
    "event_viewer": (
        ("visor de eventos", "eventos", "eventvwr"),
        "shell",
        "eventvwr.msc",
        "Visor de eventos",
    ),
    "system_info": (
        ("informacion del sistema", "información del sistema", "msinfo32"),
        "shell",
        "msinfo32.exe",
        "Información del sistema",
    ),
    "snipping_tool": (
        ("recortes", "herramienta recortes", "snipping tool"),
        "shell",
        "SnippingTool.exe",
        "Herramienta Recortes",
    ),
    "terminal": (
        ("terminal", "windows terminal", "wt", "wt.exe"),
        "shell",
        "wt.exe",
        "Windows Terminal",
    ),
    "powershell": (
        ("powershell", "powershell.exe"),
        "shell",
        "powershell.exe",
        "PowerShell",
    ),
    "cmd": (
        ("cmd", "cmd.exe", "simbolo del sistema", "símbolo del sistema"),
        "shell",
        "cmd.exe",
        "Símbolo del sistema",
    ),
}

_SAFE_SYSTEM_HOTKEYS: dict[str, str] = {
    "ctrl+shift+esc": "Abrir Administrador de tareas",
    "win+i": "Abrir Configuración de Windows",
    "win+tab": "Abrir Vista de tareas",
    "win+d": "Mostrar u ocultar Escritorio",
    "win+x": "Abrir menú de administración rápida",
    "win+t": "Enfocar iconos de la barra de tareas",
    "win+e": "Abrir Explorador de archivos",
    "alt+tab": "Cambiar de ventana",
}

_HKCU_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_HKCU_STARTUP_APPROVED_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


def _fold_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").strip().lower())
    no_acc = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return " ".join(no_acc.split())


def resolve_system_panel(query: str) -> tuple[str, str, str, str] | None:
    """Resolves a Spanish/English Windows panel name into `(panel_key, launch_kind, target, label_es)`."""
    raw = _fold_text(query)
    if not raw:
        return None
    if raw in WINDOWS_SYSTEM_PANELS:
        _aliases, kind, target, label = WINDOWS_SYSTEM_PANELS[raw]
        return raw, kind, target, label
    # Exact alias match first (accent-insensitive)
    for key, (aliases, kind, target, label) in WINDOWS_SYSTEM_PANELS.items():
        if any(raw == _fold_text(al) for al in aliases):
            return key, kind, target, label
    # Substring fallback ordered longest-alias-first so specific queries win
    ranked: list[tuple[int, str, str, str, str]] = []
    for key, (aliases, kind, target, label) in WINDOWS_SYSTEM_PANELS.items():
        for al in aliases:
            al_f = _fold_text(al)
            if len(al_f) >= 4 and (al_f in raw or raw in al_f):
                ranked.append((len(al_f), key, kind, target, label))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    _ln, key, kind, target, label = ranked[0]
    return key, kind, target, label


def launch_system_panel(query: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Launches a native Windows tool or Settings URI cleanly without hitting elevation or PATH issues."""
    resolved = resolve_system_panel(query)
    if resolved is None:
        return {
            "ok": False,
            "found": False,
            "query": query,
            "error": f"Panel o herramienta de Windows no reconocida: '{query}'.",
        }
    key, kind, target, label = resolved
    if not dry_run:
        if os.name != "nt":
            return {"ok": False, "panel": key, "error": "Los paneles nativos de Windows requieren Windows."}
        try:
            if kind == "exe_args":
                parts = target.split("|")
                subprocess.Popen(parts, shell=False)
            else:
                os.startfile(target)
        except OSError as exc:
            return {
                "ok": False,
                "found": True,
                "panel": key,
                "target": target,
                "label": label,
                "error": f"No se pudo abrir '{label}': {type(exc).__name__}",
            }
    return {
        "ok": True,
        "found": True,
        "panel": key,
        "launch_kind": kind,
        "target": target,
        "label": label,
        "dry_run": dry_run,
    }


def _collect_visible_window_pids() -> dict[int, list[str]]:
    """Maps PID -> visible window titles currently displayed on desktop / taskbar."""
    if os.name != "nt":
        return {}
    user32 = ctypes.windll.user32
    wins = _enum_visible_windows()
    by_pid: dict[int, list[str]] = {}
    for w in wins:
        hwnd = int(w.get("hwnd") or 0)
        title = str(w.get("title") or "").strip()
        if not hwnd or not title:
            continue
        pid_c = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_c))
        pid = int(pid_c.value)
        if pid > 0:
            by_pid.setdefault(pid, []).append(title)
    return by_pid


def _collect_grouped_processes(
    protected_names: set[str],
    *,
    top_limit: int = 12,
) -> dict[str, Any]:
    """Groups running processes by app name into foreground-window apps and non-critical background apps."""
    own_pid = os.getpid()
    parent_pid = os.getppid()
    win_pids = _collect_visible_window_pids()

    grouped: dict[str, dict[str, Any]] = {}
    for proc in psutil.process_iter(["pid", "name", "memory_info", "cpu_percent"]):
        try:
            pid = int(proc.info["pid"])
            raw_name = str(proc.info.get("name") or f"pid-{pid}")
            norm_name = raw_name.lower()
            mi = proc.info.get("memory_info")
            ram_mb = float(mi.rss) / (1024.0 * 1024.0) if mi else 0.0
            cpu_pct = float(proc.info.get("cpu_percent") or 0.0)
        except (psutil.NoSuchProcess, psutil.AccessDenied, TypeError, ValueError):
            continue

        entry = grouped.get(norm_name)
        if entry is None:
            entry = {
                "name": raw_name,
                "norm_name": norm_name,
                "pids": [],
                "process_count": 0,
                "ram_mb": 0.0,
                "cpu_pct": 0.0,
                "window_titles": [],
                "protected": False,
            }
            grouped[norm_name] = entry

        entry["pids"].append(pid)
        entry["process_count"] += 1
        entry["ram_mb"] += ram_mb
        entry["cpu_pct"] += cpu_pct
        if pid in win_pids:
            for t in win_pids[pid]:
                if t not in entry["window_titles"]:
                    entry["window_titles"].append(t)
        if norm_name in protected_names or pid in (own_pid, parent_pid):
            entry["protected"] = True

    foreground_apps: list[dict[str, Any]] = []
    background_apps: list[dict[str, Any]] = []
    all_apps: list[dict[str, Any]] = []

    for entry in grouped.values():
        cleaned = {
            "name": entry["name"],
            "process_count": entry["process_count"],
            "pids": entry["pids"][:24],
            "ram_mb": round(entry["ram_mb"], 1),
            "cpu_pct": round(entry["cpu_pct"], 1),
            "window_titles": entry["window_titles"][:6],
            "protected": bool(entry["protected"]),
            "can_close": not bool(entry["protected"]),
        }
        all_apps.append(cleaned)
        if cleaned["window_titles"]:
            foreground_apps.append(cleaned)
        elif not cleaned["protected"]:
            background_apps.append(cleaned)

    foreground_apps.sort(key=lambda x: x["ram_mb"], reverse=True)
    background_apps.sort(key=lambda x: x["ram_mb"], reverse=True)
    all_apps.sort(key=lambda x: x["ram_mb"], reverse=True)

    return {
        "total_process_groups": len(all_apps),
        "foreground_apps": foreground_apps[:top_limit],
        "background_apps": background_apps[:top_limit],
        "top_consumers": all_apps[:top_limit],
    }


def _read_user_startup_apps() -> list[dict[str, Any]]:
    """Lists user-level Windows startup entries from HKCU Run (+ StartupApproved) and Startup folder."""
    entries: list[dict[str, Any]] = []
    if os.name != "nt" or winreg is None:
        return entries

    approved_map: dict[str, bool] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _HKCU_STARTUP_APPROVED_PATH, 0, winreg.KEY_READ) as k_app:
            idx = 0
            while True:
                try:
                    vname, raw_bytes, _vtype = winreg.EnumValue(k_app, idx)
                    idx += 1
                    first_b = raw_bytes[0] if isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) > 0 else 2
                    approved_map[str(vname).lower()] = (int(first_b) % 2 == 0) and int(first_b) not in (3, 7)
                except OSError:
                    break
    except OSError:
        pass

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _HKCU_RUN_PATH, 0, winreg.KEY_READ) as k_run:
            idx = 0
            while True:
                try:
                    vname, vcmd, _vtype = winreg.EnumValue(k_run, idx)
                    idx += 1
                    entries.append(
                        {
                            "name": str(vname),
                            "command": str(vcmd),
                            "source": "HKCU_Run",
                            "enabled": approved_map.get(str(vname).lower(), True),
                        }
                    )
                except OSError:
                    break
    except OSError:
        pass

    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        if startup_dir.is_dir():
            try:
                for item in sorted(startup_dir.iterdir()):
                    if item.is_file() and item.suffix.lower() in (".lnk", ".exe", ".bat", ".cmd"):
                        entries.append(
                            {
                                "name": item.stem,
                                "command": str(item),
                                "source": "StartupFolder",
                                "enabled": True,
                            }
                        )
            except OSError:
                pass
    return entries


def _set_user_startup_state(app_name: str, *, enabled: bool, dry_run: bool = False) -> dict[str, Any]:
    """Reversibly enables/disables a HKCU startup app via Windows Task Manager's StartupApproved Run key."""
    hint = (app_name or "").strip().lower()
    if not hint:
        return {"ok": False, "error": "Debes indicar el nombre de la aplicación de inicio."}
    entries = _read_user_startup_apps()
    matches = [e for e in entries if hint in e["name"].lower() or hint in e["command"].lower()]
    if not matches:
        return {
            "ok": False,
            "found": False,
            "target": app_name,
            "available_startup_apps": [e["name"] for e in entries[:15]],
            "error": f"No se encontró '{app_name}' entre las aplicaciones de inicio del usuario.",
        }

    target_entry = matches[0]
    if target_entry["source"] != "HKCU_Run":
        return {
            "ok": False,
            "found": True,
            "entry": target_entry,
            "error": "La entrada proviene de la carpeta Inicio; usa 'open_panel' -> 'startup_apps' para gestionarla.",
        }

    reg_name = target_entry["name"]
    if not dry_run and os.name == "nt" and winreg is not None:
        raw_val = (b"\x02" if enabled else b"\x03") + (b"\x00" * 11)
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _HKCU_STARTUP_APPROVED_PATH, 0, winreg.KEY_SET_VALUE) as k_app:
                winreg.SetValueEx(k_app, reg_name, 0, winreg.REG_BINARY, raw_val)
        except OSError as exc:
            return {
                "ok": False,
                "found": True,
                "app_name": reg_name,
                "error": f"No se pudo actualizar estado de inicio en registro HKCU: {type(exc).__name__}",
            }

    return {
        "ok": True,
        "found": True,
        "app_name": reg_name,
        "enabled": enabled,
        "reversible": True,
        "registry_key": f"HKCU\\{_HKCU_STARTUP_APPROVED_PATH}",
        "dry_run": dry_run,
    }


def _build_pid_hwnd_map() -> dict[int, list[int]]:
    pid_to_hwnds: dict[int, list[int]] = {}
    if os.name != "nt":
        return pid_to_hwnds
    user32 = ctypes.windll.user32
    for w in _enum_visible_windows():
        hwnd = int(w.get("hwnd") or 0)
        if not hwnd:
            continue
        p_dw = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p_dw))
        pid_to_hwnds.setdefault(int(p_dw.value), []).append(hwnd)
    return pid_to_hwnds


def _find_close_candidates(
    raw: str,
    protected_names: set[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    own_pid = os.getpid()
    parent_pid = os.getppid()
    low = raw.lower()
    is_pid_req = low.isdigit()
    req_pid = int(low) if is_pid_req else -1
    req_stem = low[:-4] if low.endswith(".exe") else low
    protected_stems = {x[:-4] if x.endswith(".exe") else x for x in protected_names}

    if is_pid_req and (req_pid <= 4 or req_pid in (own_pid, parent_pid)):
        return [], [f"pid:{req_pid}"]

    matched: list[dict[str, Any]] = []
    blocked_names: list[str] = []
    for proc in psutil.process_iter(["pid", "name", "memory_info"]):
        try:
            pid = int(proc.info["pid"])
            pname = str(proc.info.get("name") or "")
            p_low = pname.lower()
            p_stem = p_low[:-4] if p_low.endswith(".exe") else p_low
            if is_pid_req:
                is_match = pid == req_pid
            elif len(req_stem) < 3:
                is_match = p_low == low or p_stem == req_stem
            else:
                is_match = p_low == low or p_stem == req_stem or req_stem in p_stem
            if not is_match:
                continue
            if p_low in protected_names or p_stem in protected_stems or pid <= 4 or pid in (own_pid, parent_pid):
                blocked_names.append(pname or str(pid))
                continue
            mi = proc.info.get("memory_info")
            ram_mb = float(mi.rss) / (1024.0 * 1024.0) if mi else 0.0
            matched.append({"pid": pid, "name": pname, "ram_mb": ram_mb})
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, TypeError, ValueError):
            continue
    return matched, blocked_names


def _terminate_matched_pids(
    matched_pids: list[int],
    pid_to_hwnds: dict[int, list[int]],
) -> tuple[list[int], list[int], list[int]]:
    if os.name == "nt":
        user32 = ctypes.windll.user32
        for pid in matched_pids:
            for hwnd in pid_to_hwnds.get(pid, []):
                try:
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                except Exception:
                    pass
        if any(pid in pid_to_hwnds for pid in matched_pids):
            time.sleep(0.25)

    closed_pids: list[int] = []
    remaining_pids: list[int] = []
    access_denied_pids: list[int] = []
    for pid in matched_pids:
        if not psutil.pid_exists(pid):
            closed_pids.append(pid)
            continue
        try:
            proc_obj = psutil.Process(pid)
            proc_obj.terminate()
            try:
                proc_obj.wait(timeout=2.0)
            except psutil.TimeoutExpired:
                proc_obj.kill()
                proc_obj.wait(timeout=1.0)
        except psutil.AccessDenied:
            access_denied_pids.append(pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        if psutil.pid_exists(pid):
            remaining_pids.append(pid)
        else:
            closed_pids.append(pid)
    return closed_pids, remaining_pids, access_denied_pids


def _close_non_critical_app(
    target: str,
    *,
    protected_names: set[str],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely closes a non-critical background or desktop app by PID or process name."""
    raw = (target or "").strip()
    if not raw:
        return {"ok": False, "error": "Debes indicar qué aplicación o PID deseas cerrar."}

    matched, blocked_names = _find_close_candidates(raw, protected_names)
    if blocked_names and not matched:
        return {
            "ok": False,
            "blocked": True,
            "target": raw,
            "protected_matches": sorted(set(blocked_names)),
            "reason": f"Proceso crítico protegido contra cierre automático ({', '.join(sorted(set(blocked_names)))}).",
        }

    if not matched:
        return {
            "ok": False,
            "found": False,
            "target": raw,
            "error": f"No se encontró proceso en ejecución coincidente con '{raw}'.",
        }

    est_ram = round(sum(m["ram_mb"] for m in matched), 1)
    matched_pids = [m["pid"] for m in matched]
    win_pids = _collect_visible_window_pids()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "target": raw,
            "matched_pids": matched_pids,
            "matched_names": sorted({m["name"] for m in matched}),
            "estimated_free_ram_mb": est_ram,
            "has_windows": any(p in win_pids for p in matched_pids),
        }

    pid_to_hwnds = _build_pid_hwnd_map()
    closed_pids, remaining_pids, access_denied_pids = _terminate_matched_pids(matched_pids, pid_to_hwnds)
    out: dict[str, Any] = {
        "ok": len(closed_pids) > 0 and len(remaining_pids) == 0,
        "dry_run": False,
        "target": raw,
        "matched_names": sorted({m["name"] for m in matched}),
        "closed_pids": closed_pids,
        "remaining_pids": remaining_pids,
        "freed_ram_mb": est_ram if closed_pids else 0.0,
    }
    if access_denied_pids:
        out["access_denied_pids"] = access_denied_pids
        out["reason"] = "Uno o más procesos protegidos/elevados de Windows denegaron el cierre."
    return out


def _compute_laptop_health_score(
    hw: dict[str, Any],
    procs: dict[str, Any],
    startup_apps: list[dict[str, Any]],
) -> tuple[int, str, list[str], list[str]]:
    cpu_pct = float((hw.get("cpu") or {}).get("usage_percent") or 0.0)
    ram_pct = float((hw.get("ram") or {}).get("used_percent") or 0.0)
    ram_avail = float((hw.get("ram") or {}).get("available_gb") or 0.0)
    disk_pct = float((hw.get("disk_c") or {}).get("used_percent") or 0.0)

    bottlenecks: list[str] = []
    recommendations: list[str] = []
    score = 100
    if ram_pct >= 88.0:
        score -= 30
        bottlenecks.append(f"RAM saturada al {ram_pct:.1f}% (solo {ram_avail:.2f} GB libres).")
    elif ram_pct >= 76.0:
        score -= 15
        bottlenecks.append(f"Uso elevado de RAM ({ram_pct:.1f}%).")
    if cpu_pct >= 80.0:
        score -= 25
        bottlenecks.append(f"CPU muy exigida ({cpu_pct:.1f}%).")
    elif cpu_pct >= 55.0:
        score -= 10
    if disk_pct >= 90.0:
        score -= 20
        bottlenecks.append(f"Disco C casi lleno ({disk_pct:.1f}% usado).")

    heavy_bg = [b for b in (procs.get("background_apps") or []) if float(b.get("ram_mb") or 0.0) >= 350.0]
    if heavy_bg:
        score -= min(15, 5 * len(heavy_bg))
        names_bg = ", ".join(f"{b['name']} ({b['ram_mb']} MB)" for b in heavy_bg[:3])
        bottlenecks.append(f"Apps pesadas en segundo plano sin ventana visible: {names_bg}.")
        recommendations.append(f"Puedes cerrar o desactivar en segundo plano: {', '.join(b['name'] for b in heavy_bg[:3])}.")

    enabled_startup = [s for s in startup_apps if s.get("enabled")]
    if len(enabled_startup) >= 8:
        score -= 5
        recommendations.append(f"Hay {len(enabled_startup)} apps activas al inicio; conviene desactivar las que no necesites al arrancar.")

    score = max(5, min(100, int(score)))
    status = "Óptimo" if score >= 75 else ("Moderado" if score >= 50 else "Sobrecargado")
    if not recommendations:
        recommendations.append("El consumo general está equilibrado; puedes revisar o cerrar procesos en segundo plano si deseas liberar más RAM.")
    return score, status, bottlenecks, recommendations


def register_system_control_tools(
    registry: InMemoryToolRegistry,
    *,
    protected_processes: set[str],
    perception: Any = None,
) -> None:
    """Registers real Windows laptop health audit, taskbar state, panel launcher, and background/startup controls."""
    merged_protected = {p.lower() for p in protected_processes} | set(CORE_PROTECTED_PROCESSES)

    def evaluate_laptop_health(args: dict[str, Any]) -> dict[str, Any]:
        include_startup = bool(args.get("include_startup", True))
        top_limit = min(20, max(5, int(args.get("top_limit") or 10)))

        hw = collect_real_hardware_telemetry()
        procs = _collect_grouped_processes(merged_protected, top_limit=top_limit)
        startup_apps = _read_user_startup_apps() if include_startup else []

        taskbar_state: dict[str, Any] = {}
        if perception is not None and hasattr(perception, "window_tracker"):
            try:
                taskbar_state = perception.window_tracker.get_taskbar_and_shell_state()
            except Exception:
                taskbar_state = {}
        if not taskbar_state:
            wins = _enum_visible_windows()
            taskbar_state = {"visible_windows_count": len(wins), "sample_windows": [w["title"] for w in wins[:12]]}

        cpu_pct = float((hw.get("cpu") or {}).get("usage_percent") or 0.0)
        ram_pct = float((hw.get("ram") or {}).get("used_percent") or 0.0)
        ram_avail = float((hw.get("ram") or {}).get("available_gb") or 0.0)
        disk_pct = float((hw.get("disk_c") or {}).get("used_percent") or 0.0)
        score, status, bottlenecks, recommendations = _compute_laptop_health_score(hw, procs, startup_apps)

        top_fg = procs["foreground_apps"][0]["name"] if procs["foreground_apps"] else "ninguna"
        top_bg = procs["background_apps"][0] if procs["background_apps"] else None
        bg_note = f"Mayor proceso en segundo plano: {top_bg['name']} ({top_bg['ram_mb']} MB)." if top_bg else "Sin apps pesadas en segundo plano."
        summary_es = (
            f"Estado {status} ({score}/100): CPU {cpu_pct:.1f}%, RAM {ram_pct:.1f}% ({ram_avail:.2f} GB libres), "
            f"Disco C {disk_pct:.1f}%. Ventanas activas: {taskbar_state.get('visible_windows_count', 0)} (principal: {top_fg}). {bg_note}"
        )

        return {
            "ok": True,
            "health_score": score,
            "status": status,
            "hardware": hw,
            "foreground_apps": procs["foreground_apps"],
            "background_apps": procs["background_apps"],
            "top_consumers": procs["top_consumers"],
            "startup_apps": startup_apps,
            "taskbar": taskbar_state,
            "bottlenecks": bottlenecks,
            "recommendations": recommendations,
            "summary_es": summary_es,
        }

    def verify_eval(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and "hardware" in out and "background_apps" in out
        return VerificationResult(
            verified=ok,
            strategy="real_system_health_audit",
            evidence={
                "health_score": (out or {}).get("health_score"),
                "status": (out or {}).get("status"),
                "bg_count": len((out or {}).get("background_apps", [])),
            },
        )

    def manage_background_apps(args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list_background").strip().lower()
        target = str(args.get("target") or args.get("app") or args.get("process_name") or "").strip()
        dry_run = bool(args.get("dry_run", False))

        if action == "list_background":
            procs = _collect_grouped_processes(merged_protected, top_limit=min(25, max(8, int(args.get("limit") or 15))))
            return {
                "ok": True,
                "action": action,
                "foreground_apps": procs["foreground_apps"],
                "background_apps": procs["background_apps"],
            }
        if action == "list_startup":
            entries = _read_user_startup_apps()
            return {"ok": True, "action": action, "count": len(entries), "startup_apps": entries}
        if action == "taskbar_state":
            state: dict[str, Any] = {}
            if perception is not None and hasattr(perception, "window_tracker"):
                try:
                    state = perception.window_tracker.get_taskbar_and_shell_state()
                except Exception:
                    state = {}
            if not state:
                wins = _enum_visible_windows()
                state = {"visible_windows_count": len(wins), "windows": [w["title"] for w in wins[:20]]}
            return {"ok": True, "action": action, **state}
        if action == "open_panel":
            return launch_system_panel(target or "task_manager", dry_run=dry_run)
        if action == "hotkey":
            combo = "+".join(p.strip().lower() for p in target.split("+") if p.strip())
            if combo not in _SAFE_SYSTEM_HOTKEYS:
                return {
                    "ok": False,
                    "blocked": True,
                    "allowed_hotkeys": list(_SAFE_SYSTEM_HOTKEYS.keys()),
                    "error": f"Atajo del sistema no permitido: '{target}'.",
                }
            dispatched = True if dry_run else send_vk_combo(combo)
            return {
                "ok": bool(dispatched),
                "action": action,
                "hotkey": combo,
                "description": _SAFE_SYSTEM_HOTKEYS[combo],
                "dry_run": dry_run,
            }
        if action in ("disable_startup", "enable_startup"):
            return _set_user_startup_state(target, enabled=(action == "enable_startup"), dry_run=dry_run)
        if action in ("close_app", "stop_background"):
            return _close_non_critical_app(target, protected_names=merged_protected, dry_run=dry_run)
        return {"ok": False, "error": f"Acción de control de sistema desconocida: '{action}'."}

    def verify_bg(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="windows_system_control",
            evidence={
                "ok": (out or {}).get("ok"),
                "blocked": (out or {}).get("blocked", False),
                "panel": (out or {}).get("panel", ""),
            },
        )

    registry.register(
        ToolSpec(
            name="evaluate_laptop_health",
            description=(
                "Evalúa en tiempo real la salud completa de la laptop: CPU, RAM, disco, GPU, barra de tareas/ventanas, "
                "aplicaciones en segundo plano, apps de inicio y cuellos de botella."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="real_system_health_audit",
            parameters_schema={"include_startup": "boolean", "top_limit": "integer"},
        ),
        evaluate_laptop_health,
        verify_eval,
    )
    registry.register(
        ToolSpec(
            name="manage_background_apps",
            description=(
                "Lista apps en segundo plano o de inicio, inspecciona la barra de tareas, abre paneles nativos de Windows "
                "(Administrador de tareas, Barra de tareas, Panel de control, Configuración, Monitor de recursos), "
                "cierra procesos no críticos o desactiva/activa apps de inicio de forma reversible."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["system_user_control"],
            reversible=True,
            verification_strategy="windows_system_control",
            parameters_schema={"action": "string", "target": "string", "dry_run": "boolean"},
        ),
        manage_background_apps,
        verify_bg,
    )
