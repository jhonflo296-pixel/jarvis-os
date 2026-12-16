from __future__ import annotations

import os
import platform
import shutil
import subprocess
import threading
import time
from typing import Any

import psutil

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000

_STATIC_HW_LOCK = threading.Lock()
_STATIC_HW_CACHE: dict[str, Any] | None = None
_STATIC_HW_FALLBACK: dict[str, Any] | None = None
_STATIC_HW_RETRY_AFTER: float = 0.0
_STATIC_HW_FAIL_COOLDOWN_S: float = 30.0


def clear_hardware_cache() -> None:
    """Resets cached static hardware info and WMI retry cooldown (for isolated tests or refresh)."""
    global _STATIC_HW_CACHE, _STATIC_HW_FALLBACK, _STATIC_HW_RETRY_AFTER
    with _STATIC_HW_LOCK:
        _STATIC_HW_CACHE = None
        _STATIC_HW_FALLBACK = None
        _STATIC_HW_RETRY_AFTER = 0.0


def _system_drive_root() -> str:
    raw = (os.environ.get("SystemDrive") or "C:").strip().rstrip("\\/")
    return f"{raw}\\" if raw else "C:\\"


# Prime non-blocking CPU percent delta once at import so subsequent calls take <0.2 ms
try:
    psutil.cpu_percent(interval=None)
except Exception:
    pass


def _get_static_hw_info() -> dict[str, Any]:
    global _STATIC_HW_CACHE, _STATIC_HW_FALLBACK, _STATIC_HW_RETRY_AFTER
    with _STATIC_HW_LOCK:
        if _STATIC_HW_CACHE is not None:
            return dict(_STATIC_HW_CACHE)
        if _STATIC_HW_FALLBACK is not None and time.monotonic() < _STATIC_HW_RETRY_AFTER:
            return dict(_STATIC_HW_FALLBACK)

        cpu_name = platform.processor() or "Unknown CPU"
        gpu_names: list[str] = []
        wmi_ok = os.name != "nt"
        if os.name == "nt":
            try:
                r = subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                        "(Get-CimInstance Win32_Processor).Name; '---'; (Get-CimInstance Win32_VideoController).Name",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=3.5,
                    creationflags=CREATE_NO_WINDOW,
                )
                if r.returncode == 0:
                    wmi_ok = True
                    parts = (r.stdout or "").split("---")
                    if parts[0].strip():
                        cpu_name = parts[0].strip().splitlines()[0].strip()
                    if len(parts) > 1:
                        gpu_names = [ln.strip() for ln in parts[1].splitlines() if ln.strip()]
            except (subprocess.TimeoutExpired, OSError, Exception):
                wmi_ok = False

        info = {
            "os": f"{platform.system()} {platform.release()}",
            "cpu_name": cpu_name,
            "physical_cores": psutil.cpu_count(logical=False),
            "logical_cores": psutil.cpu_count(logical=True),
            "gpu_names": gpu_names,
            "wmi_ok": wmi_ok,
        }
        if wmi_ok:
            _STATIC_HW_CACHE = dict(info)
            _STATIC_HW_FALLBACK = None
            _STATIC_HW_RETRY_AFTER = 0.0
        else:
            _STATIC_HW_FALLBACK = dict(info)
            _STATIC_HW_RETRY_AFTER = time.monotonic() + _STATIC_HW_FAIL_COOLDOWN_S
        return info


def collect_fast_world_facts() -> dict[str, Any]:
    """Sub-millisecond real RAM & disk snapshot without spawning WMI/CIM subprocesses."""
    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(_system_drive_root())
    return {
        "ram_used_pct": vm.percent,
        "disk_free_gb": round(disk.free / (1024**3), 2),
    }


def collect_real_hardware_telemetry() -> dict[str, Any]:
    """
    Collects strictly real hardware telemetry via psutil, shutil, and cached Windows CIM/WMI.
    Marks sensors (like CPU temperature or GPU VRAM) as `available: false` when not exposed.
    """
    static_hw = _get_static_hw_info()
    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(_system_drive_root())

    temps: dict[str, Any] = {"available": False, "readings": []}
    if hasattr(psutil, "sensors_temperatures"):
        try:
            raw_t = psutil.sensors_temperatures()  # type: ignore[attr-defined]
            if raw_t:
                temps = {"available": True, "readings": {k: [x.current for x in v] for k, v in raw_t.items()}}
        except Exception:
            pass

    battery_info: dict[str, Any] = {"available": False}
    try:
        bat = psutil.sensors_battery()
        if bat is not None:
            battery_info = {
                "available": True,
                "percent": round(bat.percent, 1),
                "power_plugged": bool(bat.power_plugged),
            }
    except Exception:
        pass

    try:
        net = psutil.net_io_counters()
    except Exception:
        net = None
    return {
        "os": static_hw["os"],
        "cpu": {
            "name": static_hw["cpu_name"],
            "physical_cores": static_hw["physical_cores"],
            "logical_cores": static_hw["logical_cores"],
            "usage_percent": psutil.cpu_percent(interval=None),
        },
        "ram": {
            "total_gb": round(vm.total / (1024**3), 2),
            "available_gb": round(vm.available / (1024**3), 2),
            "used_percent": vm.percent,
        },
        "disk_c": {
            "total_gb": round(disk.total / (1024**3), 2),
            "free_gb": round(disk.free / (1024**3), 2),
            "used_percent": round((disk.used / disk.total) * 100.0, 1) if disk.total else 0.0,
        },
        "gpu": {
            "adapters": static_hw["gpu_names"],
            "cuda_vram_available": False,
        },
        "temperatures": temps,
        "battery": battery_info,
        "network_bytes": {
            "sent": int(net.bytes_sent) if net is not None else 0,
            "recv": int(net.bytes_recv) if net is not None else 0,
        },
    }


def register_hardware_tools(registry: InMemoryToolRegistry) -> None:
    def telemetry_handler(_args: dict[str, Any]) -> dict[str, Any]:
        return collect_real_hardware_telemetry()

    def telemetry_verifier(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "ram" in out and "disk_c" in out and "temperatures" in out
        return VerificationResult(
            verified=ok,
            strategy="psutil_real_sensors",
            evidence={
                "ram_used_pct": (out or {}).get("ram", {}).get("used_percent"),
                "disk_free_gb": (out or {}).get("disk_c", {}).get("free_gb"),
                "temp_sensor_available": (out or {}).get("temperatures", {}).get("available"),
            },
        )

    registry.register(
        ToolSpec(
            name="get_hardware_telemetry",
            description="Consulta métricas reales de CPU, RAM, disco, red, GPU y sensores térmicos disponibles.",
            risk_level=RiskLevel.R0,
            verification_strategy="psutil_real_sensors",
        ),
        telemetry_handler,
        telemetry_verifier,
    )
