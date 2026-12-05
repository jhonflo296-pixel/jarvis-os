import base64
import ctypes
import io
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    from PIL import ImageGrab
except ImportError:
    ImageGrab = None


# --- Windows Native Telemetry (Zero extra RAM / dependencies) ---
class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


def get_pc_telemetry() -> Dict[str, Any]:
    mem = MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))

    pwr = SYSTEM_POWER_STATUS()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(pwr))

    total_gb = round(mem.ullTotalPhys / (1024**3), 2)
    avail_gb = round(mem.ullAvailPhys / (1024**3), 2)
    used_gb = round(total_gb - avail_gb, 2)

    disk = shutil.disk_usage("C:\\")
    disk_free_gb = round(disk.free / (1024**3), 1)
    disk_total_gb = round(disk.total / (1024**3), 1)

    battery_pct = pwr.BatteryLifePercent if pwr.BatteryLifePercent <= 100 else None
    ac_plugged = bool(pwr.ACLineStatus == 1)

    return {
        "ram_percent": int(mem.dwMemoryLoad),
        "ram_used_gb": used_gb,
        "ram_total_gb": total_gb,
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "battery_percent": battery_pct,
        "ac_plugged": ac_plugged,
        "timestamp": time.strftime("%H:%M:%S"),
    }


BLOCKED_PATTERNS = [
    "format-volume",
    "format c:",
    "rd /s /q c:\\windows",
    "remove-item -recurse -force c:\\windows",
    "Stop-Computer -Force",
]


def run_powershell(command: str, timeout_seconds: int = 30) -> Dict[str, Any]:
    lowered = command.lower()
    for pat in BLOCKED_PATTERNS:
        if pat.lower() in lowered:
            return {
                "ok": False,
                "error": f"Bloqueado por guardia crítica del sistema ({pat}). Pide confirmación explícita.",
            }
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True,
            text=True,
            timeout=max(3, min(timeout_seconds, 120)),
            encoding="utf-8",
            errors="replace",
        )
        stdout = (completed.stdout or "").strip()
        stderr = (completed.stderr or "").strip()
        if len(stdout) > 6000:
            stdout = stdout[:6000] + "\n...[truncado]"
        if len(stderr) > 3000:
            stderr = stderr[:3000] + "\n...[truncado]"
        return {
            "ok": completed.returncode == 0,
            "exit_code": completed.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Tiempo agotado tras {timeout_seconds}s."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def manage_files(action: str, path: str, content: str = "") -> Dict[str, Any]:
    target = Path(os.path.expanduser(path)).resolve()
    try:
        if action == "list":
            if not target.exists():
                return {"ok": False, "error": f"No existe: {target}"}
            items = []
            for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:150]:
                items.append(
                    {
                        "name": entry.name,
                        "type": "dir" if entry.is_dir() else "file",
                        "size": entry.stat().st_size if entry.is_file() else None,
                    }
                )
            return {"ok": True, "path": str(target), "items": items}
        elif action == "read":
            text = target.read_text(encoding="utf-8", errors="replace")
            if len(text) > 10000:
                text = text[:10000] + "\n...[truncado]"
            return {"ok": True, "path": str(target), "content": text}
        elif action == "write":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {"ok": True, "path": str(target), "bytes_written": len(content.encode("utf-8"))}
        elif action == "append":
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as f:
                f.write(content)
            return {"ok": True, "path": str(target), "appended": True}
        else:
            return {"ok": False, "error": f"Acción desconocida: {action}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def control_pc_input(action: str, x: int = 0, y: int = 0, text: str = "") -> Dict[str, Any]:
    try:
        user32 = ctypes.windll.user32
        if action == "move":
            user32.SetCursorPos(int(x), int(y))
            return {"ok": True, "action": "move", "x": x, "y": y}
        elif action == "click":
            if x or y:
                user32.SetCursorPos(int(x), int(y))
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            return {"ok": True, "action": "click", "x": x, "y": y}
        elif action == "type_keys":
            safe_text = text.replace("'", "''")
            ps = f"$ws = New-Object -ComObject WScript.Shell; $ws.SendKeys('{safe_text}')"
            return run_powershell(ps, timeout_seconds=10)
        else:
            return {"ok": False, "error": f"Acción no soportada: {action}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def capture_screen_base64() -> Dict[str, Any]:
    if ImageGrab is None:
        return {"ok": False, "error": "Pillow ImageGrab no disponible."}
    try:
        img = ImageGrab.grab()
        img.thumbnail((1280, 720))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=75)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {"ok": True, "width": img.width, "height": img.height, "jpeg_base64": b64}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def compute_electron_shells(z: int) -> List[int]:
    capacities = [2, 8, 18, 32, 32, 18, 8]
    rem = max(1, min(int(z), 118))
    shells = []
    for cap in capacities:
        if rem <= 0:
            break
        take = min(rem, cap)
        shells.append(take)
        rem -= take
    return shells


TOOL_DECLARATIONS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "name": "run_powershell",
        "description": (
            "Ejecuta cualquier comando de PowerShell en la PC Windows del usuario: "
            "abrir programas (Start-Process), gestionar procesos, instalar paquetes, "
            "automatizar sistema, consultar red, git o scripts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Comando de PowerShell a ejecutar.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Tiempo límite en segundos (por defecto 30).",
                },
            },
            "required": ["command"],
        },
    },
    {
        "type": "function",
        "name": "manage_files",
        "description": "Lee, escribe, agrega contenido o lista archivos y carpetas locales en la PC.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "read", "write", "append"],
                    "description": "Operación a realizar.",
                },
                "path": {
                    "type": "string",
                    "description": "Ruta absoluta o con ~ del archivo o carpeta.",
                },
                "content": {
                    "type": "string",
                    "description": "Contenido de texto para write o append.",
                },
            },
            "required": ["action", "path"],
        },
    },
    {
        "type": "function",
        "name": "get_pc_telemetry",
        "description": "Obtiene estado en vivo de RAM, disco libre, batería y energía de la PC.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "control_pc_input",
        "description": "Mueve el cursor, hace clic o escribe pulsaciones de teclado en Windows.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["move", "click", "type_keys"],
                    "description": "Acción de ratón o teclado.",
                },
                "x": {"type": "integer", "description": "Coordenada X en pantalla."},
                "y": {"type": "integer", "description": "Coordenada Y en pantalla."},
                "text": {"type": "string", "description": "Texto o teclas para type_keys."},
            },
            "required": ["action"],
        },
    },
    {
        "type": "function",
        "name": "show_hologram_3d",
        "description": (
            "Proyecta y actualiza en tiempo real el visor holográfico 3D en la pantalla HUD estilo J.A.R.V.I.S. "
            "Úsalo SIEMPRE que el usuario pida ver un átomo, elemento químico, ADN, sistema solar, reactor Arc, "
            "red/arquitectura o simulación visual 3D."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "enum": ["atom", "solar_system", "dna", "arc_reactor", "network"],
                    "description": "Tipo de holograma 3D a proyectar en el HUD.",
                },
                "title": {
                    "type": "string",
                    "description": "Título del holograma en el HUD (ej. 'ÁTOMO DE ORO (Au)').",
                },
                "subtitle": {
                    "type": "string",
                    "description": "Datos clave o telemetría breve para mostrar bajo el título.",
                },
                "atomic_number": {
                    "type": "integer",
                    "description": "Número atómico Z (1-118) cuando preset='atom'. Ej: 1 Hidrógeno, 6 Carbono, 26 Hierro, 79 Oro.",
                },
                "nodes_labels": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Lista opcional de nodos para preset='network' (ej. pasos o escenarios 'qué pasaría si').",
                },
            },
            "required": ["preset", "title"],
        },
    },
    {
        "type": "function",
        "name": "hide_hologram_3d",
        "description": "Cierra u oculta la proyección holográfica 3D de la pantalla cuando el usuario pida cerrarla o quitarla.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function",
        "name": "schedule_proactive_alert",
        "description": "Programa un recordatorio o vigilancia para que J.A.R.V.I.S. le hable primero al usuario tras N segundos.",
        "parameters": {
            "type": "object",
            "properties": {
                "seconds_from_now": {
                    "type": "integer",
                    "description": "Segundos hasta disparar la alerta hablada proactiva.",
                },
                "topic": {
                    "type": "string",
                    "description": "Motivo o tarea que J.A.R.V.I.S. debe comunicar proactivamente.",
                },
            },
            "required": ["seconds_from_now", "topic"],
        },
    },
]
