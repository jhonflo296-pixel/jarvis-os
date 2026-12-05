from __future__ import annotations

import os
import platform
import shutil
import subprocess
from typing import Any

import psutil

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

CREATE_NO_WINDOW = 0x08000000


def collect_real_hardware_telemetry() -> dict[str, Any]:
    """
    Collects strictly real hardware telemetry via psutil, shutil, and Windows CIM/WMI.
    Marks sensors (like CPU temperature or GPU VRAM) as `available: false` when not exposed.
    """
    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")

    cpu_name = platform.processor() or "Unknown CPU"
    gpu_names: list[str] = []
    if os.name == "nt":
        try:
            r = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Processor).Name; '---'; (Get-CimInstance Win32_VideoController).Name",
                ],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            parts = (r.stdout or "").split("---")
            if parts[0].strip():
                cpu_name = parts[0].strip().splitlines()[0].strip()
            if len(parts) > 1:
                gpu_names = [ln.strip() for ln in parts[1].splitlines() if ln.strip()]
        except Exception:
            pass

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

    net = psutil.net_io_counters()
    return {
        "os": f"{platform.system()} {platform.release()}",
        "cpu": {
            "name": cpu_name,
            "physical_cores": psutil.cpu_count(logical=False),
            "logical_cores": psutil.cpu_count(logical=True),
            "usage_percent": psutil.cpu_percent(interval=0.1),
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
            "adapters": gpu_names,
            "cuda_vram_available": False,
        },
        "temperatures": temps,
        "battery": battery_info,
        "network_bytes": {"sent": int(net.bytes_sent), "recv": int(net.bytes_recv)},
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
