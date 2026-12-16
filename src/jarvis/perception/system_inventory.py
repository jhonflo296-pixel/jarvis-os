from __future__ import annotations

import json
import os
import platform
import subprocess
import threading
import time
from collections import deque
from typing import Any

import psutil

from jarvis.perception.context_store import ContextStore
from jarvis.tools.hardware import collect_real_hardware_telemetry
from jarvis.vision.capture import ScreenCaptureService

CREATE_NO_WINDOW = 0x08000000


def _read_installed_software_winreg(*, limit: int = 300) -> list[dict[str, str]]:
    if os.name != "nt":
        return []
    import winreg

    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    seen: set[str] = set()
    items: list[dict[str, str]] = []
    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        with key:
            try:
                count = winreg.QueryInfoKey(key)[0]
            except OSError:
                continue
            for i in range(count):
                if len(items) >= limit:
                    return sorted(items, key=lambda x: x["name"].lower())
                try:
                    sk_name = winreg.EnumKey(key, i)
                    with winreg.OpenKey(key, sk_name) as sk:
                        name, _ = winreg.QueryValueEx(sk, "DisplayName")
                        clean = str(name or "").strip()
                        if not clean or clean in seen:
                            continue
                        seen.add(clean)
                        try:
                            ver, _ = winreg.QueryValueEx(sk, "DisplayVersion")
                        except OSError:
                            ver = ""
                        try:
                            pub, _ = winreg.QueryValueEx(sk, "Publisher")
                        except OSError:
                            pub = ""
                        items.append(
                            {
                                "name": clean,
                                "version": str(ver or "").strip(),
                                "publisher": str(pub or "").strip(),
                            }
                        )
                except OSError:
                    continue
    return sorted(items, key=lambda x: x["name"].lower())


def _read_windows_os_details() -> dict[str, str]:
    info = {
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "architecture": platform.machine(),
        "edition": "",
        "display_version": "",
    }
    if os.name != "nt":
        return info
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as k:
            for reg_k, dst_k in (("ProductName", "edition"), ("DisplayVersion", "display_version"), ("CurrentBuild", "build")):
                try:
                    v, _ = winreg.QueryValueEx(k, reg_k)
                    info[dst_k] = str(v or "")
                except OSError:
                    pass
    except Exception:
        pass
    return info


def _read_gpu_cim_details() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    ps = "Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, AdapterRAM, VideoProcessor | ConvertTo-Json -Compress"
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            creationflags=CREATE_NO_WINDOW,
        )
        raw = (p.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        rows = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
        out: list[dict[str, Any]] = []
        for r in rows:
            ram_bytes = int(r.get("AdapterRAM") or 0)
            vram_mb = round(ram_bytes / (1024**2), 1) if ram_bytes > 0 else None
            out.append(
                {
                    "name": str(r.get("Name") or ""),
                    "driver_version": str(r.get("DriverVersion") or ""),
                    "processor": str(r.get("VideoProcessor") or ""),
                    "vram_mb": vram_mb,
                    "vram_available": vram_mb is not None,
                }
            )
        return out
    except Exception:
        return []


class SystemTelemetryService:
    """
    Full Windows hardware, OS, storage, network adapters, displays & installed software inventory,
    plus low-overhead periodic monitoring (1.5s) without faking missing sensors.
    """

    def __init__(
        self,
        *,
        context_store: ContextStore,
        capture_service: ScreenCaptureService | None = None,
        sample_interval_s: float = 1.5,
    ) -> None:
        self.context_store = context_store
        self.capture_service = capture_service
        self.sample_interval_s = max(0.5, float(sample_interval_s))
        self._lock = threading.RLock()
        self._static_cache: dict[str, Any] | None = None
        self._running = False
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._latency_ms: deque[float] = deque(maxlen=200)

    def collect_static_inventory(self, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._static_cache is not None and not refresh:
                return dict(self._static_cache)

        os_info = _read_windows_os_details()
        gpu_details = _read_gpu_cim_details()
        try:
            software = _read_installed_software_winreg(limit=300)
        except Exception:
            software = []
        try:
            freq = psutil.cpu_freq()
        except Exception:
            freq = None
        net_adapters = []
        try:
            for name, st in psutil.net_if_stats().items():
                net_adapters.append({"name": name, "is_up": bool(st.isup), "speed_mbps": int(st.speed or 0)})
        except Exception:
            pass
        displays: list[dict[str, Any]] = []
        if self.capture_service is not None:
            try:
                raw_disp = self.capture_service.list_monitors()
                if isinstance(raw_disp, list):
                    displays = raw_disp
            except Exception:
                displays = []

        static = {
            "windows": os_info,
            "cpu_max_mhz": round(freq.max, 1) if freq and freq.max else None,
            "gpu_controllers": gpu_details,
            "displays": displays,
            "network_adapters": net_adapters,
            "installed_software_count": len(software),
            "installed_software": software,
        }
        with self._lock:
            self._static_cache = dict(static)
        return static

    def sample_live_telemetry(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            raw_base = collect_real_hardware_telemetry()
            base = dict(raw_base) if isinstance(raw_base, dict) else {}
        except Exception:
            base = {}
        base.setdefault("cpu", {})
        base.setdefault("ram", {})
        base.setdefault("gpu", {})
        base.setdefault("network_bytes", {})
        base.setdefault("battery", {})
        if not isinstance(base.get("temperatures"), dict):
            base["temperatures"] = {"available": False}
        disks: list[dict[str, Any]] = []
        try:
            for part in psutil.disk_partitions(all=False):
                try:
                    u = psutil.disk_usage(part.mountpoint)
                    disks.append(
                        {
                            "mount": part.mountpoint,
                            "fstype": part.fstype,
                            "total_gb": round(u.total / (1024**3), 2),
                            "free_gb": round(u.free / (1024**3), 2),
                            "used_percent": u.percent,
                        }
                    )
                except Exception:
                    continue
        except Exception:
            pass

        disk_io = {}
        try:
            dio = psutil.disk_io_counters()
            if dio:
                disk_io = {"read_mb": round(dio.read_bytes / (1024**2), 2), "write_mb": round(dio.write_bytes / (1024**2), 2)}
        except Exception:
            pass

        base["disks"] = disks
        base["disk_io"] = disk_io
        try:
            base["processes_count"] = len(psutil.pids())
        except Exception:
            base["processes_count"] = 0
        base["timestamp"] = time.time()
        if not base["temperatures"].get("available"):
            base["temperatures"]["reason"] = "Sensor térmico no expuesto por hardware/driver ACPI sin privilegios kernel."

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        base["sample_latency_ms"] = round(elapsed_ms, 2)
        with self._lock:
            self._latency_ms.append(round(elapsed_ms, 3))
        self.context_store.update_telemetry(base)
        return base

    def collect_full_inventory(self, *, include_software: bool = True, refresh_static: bool = False) -> dict[str, Any]:
        live = self.sample_live_telemetry()
        static = self.collect_static_inventory(refresh=refresh_static)
        procs: list[dict[str, Any]] = []
        try:
            for p in psutil.process_iter(["pid", "name", "memory_info"]):
                try:
                    mi = p.info.get("memory_info")
                    rss_mb = round(mi.rss / (1024**2), 1) if mi else 0.0
                    procs.append({"pid": p.info["pid"], "name": p.info["name"] or "", "ram_mb": rss_mb})
                except Exception:
                    continue
        except Exception:
            pass
        procs.sort(key=lambda x: x["ram_mb"], reverse=True)

        cpu_live = live.get("cpu") if isinstance(live.get("cpu"), dict) else {}
        out = {
            "ok": True,
            "windows": static.get("windows", {}),
            "cpu": {**cpu_live, "max_mhz": static.get("cpu_max_mhz")},
            "ram": live.get("ram", {}),
            "gpu_controllers": static.get("gpu_controllers", []),
            "gpu_summary": live.get("gpu", {}),
            "disks": live.get("disks", []),
            "disk_io": live.get("disk_io", {}),
            "displays": static.get("displays", []),
            "network_adapters": static.get("network_adapters", []),
            "network_bytes": live.get("network_bytes", {}),
            "battery": live.get("battery", {}),
            "temperatures": live.get("temperatures", {"available": False}),
            "processes_count": live.get("processes_count", 0),
            "top_processes_by_ram": procs[:15],
            "installed_software_count": static.get("installed_software_count", 0),
            "timestamp": live.get("timestamp", time.time()),
        }
        if include_software:
            out["installed_software"] = static.get("installed_software", [])
        return out

    def latency_stats(self) -> dict[str, float]:
        with self._lock:
            arr = sorted(self._latency_ms)
        if not arr:
            return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0}
        return {
            "count": len(arr),
            "p50_ms": round(arr[int(0.5 * (len(arr) - 1))], 2),
            "p95_ms": round(arr[int(0.95 * (len(arr) - 1))], 2),
        }

    def start(self) -> None:
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return
            self._running = True
            self._stop_evt.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="jarvis-telemetry-loop")
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_evt.set()
            th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=1.5)
        with self._lock:
            if not (self._thread and self._thread.is_alive()):
                self._thread = None

    def _loop(self) -> None:
        while self._running:
            try:
                if not self.context_store.paused:
                    self.sample_live_telemetry()
            except Exception:
                pass
            if self._stop_evt.wait(self.sample_interval_s):
                break
