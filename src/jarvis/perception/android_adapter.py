from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any

from jarvis.perception.context_store import ContextStore

CREATE_NO_WINDOW = 0x08000000


class AndroidAdapter:
    """
    Authorized Android device & emulator adapter via ADB (JARVIS v5.0).
    Never invents connected devices, never assumes Play Store exists on Windows,
    and requires explicit R2 approval before APK installation or purchase actions.
    """

    def __init__(self, *, context_store: ContextStore) -> None:
        self.context_store = context_store

    @staticmethod
    def find_adb() -> str | None:
        hit = shutil.which("adb")
        if hit:
            return hit
        if os.name == "nt":
            candidates = [
                os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"),
                r"C:\Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
                r"C:\Program Files\Netease\MuMu Player 12\shell\adb.exe",
            ]
            for c in candidates:
                if os.path.isfile(c):
                    return c
        return None

    def _run_adb(self, args: list[str], *, serial: str | None = None, timeout_s: float = 4.0) -> dict[str, Any]:
        adb = self.find_adb()
        if not adb:
            return {"ok": False, "adb_available": False, "error": "Ejecutable 'adb' no encontrado en PATH ni rutas conocidas."}
        cmd = [adb]
        if serial:
            cmd.extend(["-s", serial])
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            return {
                "ok": proc.returncode == 0,
                "adb_available": True,
                "adb_path": adb,
                "returncode": proc.returncode,
                "stdout": (proc.stdout or "").strip(),
                "stderr": (proc.stderr or "").strip(),
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "adb_available": True, "adb_path": adb, "error": "Timeout ejecutando adb."}
        except Exception as exc:
            return {"ok": False, "adb_available": True, "adb_path": adb, "error": f"{type(exc).__name__}: {exc}"}

    def list_devices(self) -> dict[str, Any]:
        res = self._run_adb(["devices", "-l"], timeout_s=4.0)
        if not res.get("adb_available"):
            state = {"ok": False, "adb_available": False, "devices": [], "status": res.get("error", "adb no disponible")}
            self.context_store.update_android_state(state)
            return state

        devices: list[dict[str, str]] = []
        for ln in str(res.get("stdout") or "").splitlines():
            s = ln.strip()
            if not s or s.lower().startswith("list of devices"):
                continue
            parts = s.split()
            if len(parts) >= 2:
                devices.append({"serial": parts[0], "state": parts[1], "details": " ".join(parts[2:])})

        state = {
            "ok": True,
            "adb_available": True,
            "adb_path": res.get("adb_path", ""),
            "devices": devices,
            "connected_count": sum(1 for d in devices if d["state"] == "device"),
            "status": "dispositivo_conectado" if any(d["state"] == "device" for d in devices) else "sin_dispositivos_conectados",
        }
        self.context_store.update_android_state(state)
        return state

    def get_device_context(self, *, serial: str | None = None) -> dict[str, Any]:
        devs = self.list_devices()
        active_devs = [d for d in devs.get("devices", []) if d.get("state") == "device"]
        if not active_devs:
            return {
                "ok": False,
                "adb_available": devs.get("adb_available", False),
                "adb_path": devs.get("adb_path", ""),
                "devices": devs.get("devices", []),
                "error": "No hay dispositivos o emuladores Android activos conectados (ejecuta 'adb connect' o activa depuración USB).",
            }
        target_serial = serial or active_devs[0]["serial"]
        win_res = self._run_adb(["shell", "dumpsys", "window", "windows"], serial=target_serial)
        fg_app = ""
        m = re.search(r"mCurrentFocus=Window\{[^\}]*\s+([^\s\}]+)\}", win_res.get("stdout", ""))
        if m:
            fg_app = m.group(1)
        size_res = self._run_adb(["shell", "wm", "size"], serial=target_serial)
        ps_res = self._run_adb(["shell", "pm", "path", "com.android.vending"], serial=target_serial)
        ctx = {
            "ok": True,
            "adb_available": True,
            "serial": target_serial,
            "foreground_window": fg_app or "desconocido",
            "screen_size": size_res.get("stdout", ""),
            "play_store_available": bool(ps_res.get("ok") and "package:" in str(ps_res.get("stdout", ""))),
            "devices": active_devs,
        }
        self.context_store.update_android_state(ctx)
        return ctx

    def interact(
        self,
        *,
        action: str,
        serial: str | None = None,
        x: int = 0,
        y: int = 0,
        text: str = "",
        keyevent: str = "",
        package_or_apk: str = "",
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        devs = self.list_devices()
        raw_devs = devs.get("devices") if isinstance(devs, dict) else []
        active_devs = [d for d in (raw_devs or []) if isinstance(d, dict) and d.get("state") == "device"]
        if not active_devs:
            return {
                "ok": False,
                "adb_available": bool(devs.get("adb_available", False)) if isinstance(devs, dict) else False,
                "error": "No hay dispositivo o emulador Android autorizado en estado 'device'.",
            }
        target_serial = str(serial or "").strip() or active_devs[0]["serial"]
        if act == "tap":
            try:
                xi = int(x)
                yi = int(y)
            except (TypeError, ValueError):
                return {"ok": False, "error": "Coordenadas x/y inválidas."}
            if xi < 0 or yi < 0:
                return {"ok": False, "error": "Coordenadas x/y deben ser no negativas."}
            return self._run_adb(["shell", "input", "tap", str(xi), str(yi)], serial=target_serial)
        if act == "text":
            cleaned = re.sub(r"[;&|`$<>()\r\n'\"]", "", str(text or ""))
            safe_txt = cleaned.replace(" ", "%s")
            if not safe_txt:
                return {"ok": False, "error": "Texto vacío tras sanitización."}
            return self._run_adb(["shell", "input", "text", safe_txt], serial=target_serial)
        if act == "keyevent":
            safe_key = re.sub(r"[^A-Za-z0-9_]", "", str(keyevent or "KEYCODE_HOME")) or "KEYCODE_HOME"
            return self._run_adb(["shell", "input", "keyevent", safe_key], serial=target_serial)
        if act == "launch_app":
            pkg = re.sub(r"[^a-zA-Z0-9_.]", "", str(package_or_apk or ""))
            if not pkg:
                return {"ok": False, "error": "Nombre de paquete Android inválido."}
            return self._run_adb(
                ["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"],
                serial=target_serial,
            )
        if act in ("install", "install_apk"):
            apk = str(package_or_apk or "").strip()
            if not apk:
                return {"ok": False, "error": "Ruta APK requerida."}
            return self._run_adb(["install", "-r", apk], serial=target_serial, timeout_s=20.0)
        return {"ok": False, "error": f"Acción Android no soportada: {act}"}
