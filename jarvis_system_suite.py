import base64
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

BASE_DIR = Path(__file__).parent.resolve()
CREATE_NO_WINDOW = 0x08000000
VAULT_FILE = BASE_DIR / "jarvis_private_vault.bin"
AGENDA_FILE = BASE_DIR / "jarvis_agenda.json"
STARTUP_DIR = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
STARTUP_LNK = STARTUP_DIR / "J.A.R.V.I.S. Mark-VII AutoStart.lnk"

# Win32 Virtual-Key Codes for Instant Hardware Media & Volume Control
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x0002


def _tap_vk(vk: int, times: int = 1) -> None:
    user32 = ctypes.windll.user32
    for _ in range(max(1, times)):
        user32.keybd_event(vk, 0, 0, 0)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        if times > 1:
            time.sleep(0.02)


def control_media_and_system(action: str, steps: int = 5) -> Dict[str, Any]:
    """Instant local hardware control for media playback, volume, brightness, and smart connectivity."""
    act = (action or "").strip().lower()
    try:
        if act in ("play", "pause", "play_pause", "reproducir", "pausar"):
            _tap_vk(VK_MEDIA_PLAY_PAUSE)
        elif act in ("next", "siguiente"):
            _tap_vk(VK_MEDIA_NEXT_TRACK)
        elif act in ("prev", "previous", "anterior"):
            _tap_vk(VK_MEDIA_PREV_TRACK)
        elif act in ("stop", "detener"):
            _tap_vk(VK_MEDIA_STOP)
        elif act in ("volume_up", "subir_volumen"):
            _tap_vk(VK_VOLUME_UP, max(1, min(25, steps)))
        elif act in ("volume_down", "bajar_volumen"):
            _tap_vk(VK_VOLUME_DOWN, max(1, min(25, steps)))
        elif act in ("mute", "silenciar"):
            _tap_vk(VK_VOLUME_MUTE)
        elif act in ("bluetooth", "wifi", "red", "smart_devices"):
            uri = "ms-settings:bluetooth" if "blue" in act or "smart" in act else "ms-settings:network-wifi"
            os.startfile(uri)
        else:
            return {"ok": False, "error": f"Acción multimedia no reconocida: {act}"}
        return {"ok": True, "executed": act}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def configure_windows_startup(enable: bool = True) -> Dict[str, Any]:
    """Creates or removes the Windows Startup shortcut so J.A.R.V.I.S. boots automatically with the PC."""
    try:
        if not enable:
            if STARTUP_LNK.exists():
                STARTUP_LNK.unlink()
            return {"ok": True, "autostart_enabled": False}

        STARTUP_DIR.mkdir(parents=True, exist_ok=True)
        pyw = Path(os.sys.executable).with_name("pythonw.exe")
        target = str(pyw if pyw.exists() else os.sys.executable)
        daemon_script = str(BASE_DIR / "jarvis_daemon.py")
        ps_cmd = (
            f"$ws = New-Object -ComObject WScript.Shell; "
            f"$s = $ws.CreateShortcut('{str(STARTUP_LNK).replace(chr(39), chr(39)*2)}'); "
            f"$s.TargetPath = '{target.replace(chr(39), chr(39)*2)}'; "
            f"$s.Arguments = '\"{daemon_script}\"'; "
            f"$s.WorkingDirectory = '{str(BASE_DIR).replace(chr(39), chr(39)*2)}'; "
            f"$s.Description = 'J.A.R.V.I.S. Mark-VII Inicio Automático'; "
            f"$s.Save()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        return {"ok": True, "autostart_enabled": STARTUP_LNK.exists(), "shortcut": str(STARTUP_LNK)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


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


def get_ram_load_percent() -> int:
    try:
        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        return int(stat.dwMemoryLoad)
    except Exception:
        return 50


def run_adaptive_maintenance_and_boost(clean_temp: bool = True, boost_active_app: bool = True) -> Dict[str, Any]:
    """
    Adaptive resource manager & maintenance routine:
    1) Cleans stale %TEMP% files safely without touching locked files.
    2) Boosts CPU priority of the user's active foreground window (AboveNormal).
    3) Reports RAM load and top memory-consuming processes.
    """
    ram_before = get_ram_load_percent()
    removed_files = 0
    if clean_temp:
        tmp_dir = Path(tempfile.gettempdir())
        cutoff = time.time() - 86400  # older than 24h so active session files stay safe
        try:
            for item in tmp_dir.iterdir():
                if "jarvis" in item.name.lower():
                    continue
                try:
                    if item.stat().st_mtime < cutoff:
                        if item.is_file():
                            item.unlink()
                            removed_files += 1
                        elif item.is_dir():
                            shutil.rmtree(item, ignore_errors=True)
                            removed_files += 1
                except Exception:
                    pass
        except Exception:
            pass

    boosted_proc = ""
    if boost_active_app:
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            pid = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and pid.value != os.getpid():
                ps = (
                    f"$p = Get-Process -Id {pid.value} -ErrorAction SilentlyContinue; "
                    f"if ($p -and $p.ProcessName -ne 'explorer') {{ $p.PriorityClass = 'AboveNormal'; $p.ProcessName }}"
                )
                r = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=CREATE_NO_WINDOW,
                )
                boosted_proc = (r.stdout or "").strip()
        except Exception:
            pass

    top_procs: List[str] = []
    try:
        ps_top = (
            "Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 4 "
            "| ForEach-Object { \"$($_.ProcessName) ($([math]::Round($_.WorkingSet64/1MB)) MB)\" }"
        )
        r2 = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_top],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        top_procs = [ln.strip() for ln in (r2.stdout or "").splitlines() if ln.strip()]
    except Exception:
        pass

    return {
        "ok": True,
        "ram_load_percent_before": ram_before,
        "ram_load_percent_now": get_ram_load_percent(),
        "cleaned_temp_items": removed_files,
        "boosted_foreground_app": boosted_proc or "sistema equilibrado",
        "top_memory_processes": top_procs,
    }


def verify_windows_hello_biometrics(reason: str = "Acceso exclusivo a la Bóveda Privada de J.A.R.V.I.S.") -> bool:
    """Invokes native Windows Hello (Fingerprint / Face / PIN) UserConsentVerifier locally."""
    safe_reason = reason.replace("'", "''")
    ps_script = f"""
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Security.Credentials.UI.UserConsentVerifier, Windows.Security.Credentials.UI, ContentType=WindowsRuntime]
$op = [Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync('{safe_reason}')
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.IsGenericMethod }})[0]
$netTask = $asTask.MakeGenericMethod([Windows.Security.Credentials.UI.UserConsentVerificationResult]).Invoke($null, @($op))
$res = $netTask.GetAwaiter().GetResult()
Write-Output $res
"""
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=45,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (p.stdout or "").strip()
        return "Verified" in out
    except Exception:
        return False


class LocalPrivateVault:
    """
    100% Local encrypted-at-rest privacy module (never uploaded to LLM prompts unless explicitly unlocked
    via Windows Hello biometric verification). Uses machine-bound SHA-256 stream cipher locally.
    """

    def __init__(self) -> None:
        seed = f"{os.environ.get('COMPUTERNAME', 'PC')}::{os.environ.get('USERNAME', 'USER')}::JARVIS_LOCAL_VAULT_V7"
        self._key = hashlib.sha256(seed.encode("utf-8")).digest()
        self.unlocked_until = 0.0

    def _xor_crypt(self, raw: bytes) -> bytes:
        out = bytearray(len(raw))
        klen = len(self._key)
        for i, b in enumerate(raw):
            ks = hashlib.sha256(self._key + i.to_bytes(4, "little")).digest()[0]
            out[i] = b ^ ks
        return bytes(out)

    def _read_store(self) -> Dict[str, str]:
        if not VAULT_FILE.exists():
            return {}
        try:
            enc = base64.b64decode(VAULT_FILE.read_bytes())
            dec = self._xor_crypt(enc).decode("utf-8")
            return json.loads(dec)
        except Exception:
            return {}

    def _write_store(self, store: Dict[str, str]) -> None:
        raw = json.dumps(store, ensure_ascii=False).encode("utf-8")
        enc = base64.b64encode(self._xor_crypt(raw))
        VAULT_FILE.write_bytes(enc)

    def access_vault(self, action: str, key: str = "", secret_value: str = "") -> Dict[str, Any]:
        act = (action or "list").strip().lower()
        if time.time() > self.unlocked_until:
            verified = verify_windows_hello_biometrics()
            if not verified:
                return {"ok": False, "error": "Autenticación biométrica Windows Hello cancelada o denegada."}
            self.unlocked_until = time.time() + 300.0  # unlocked for 5 minutes

        store = self._read_store()
        if act == "save":
            store[key or "nota_privada"] = secret_value
            self._write_store(store)
            return {"ok": True, "saved_private_key": key or "nota_privada"}
        elif act == "read":
            if key in store:
                return {"ok": True, "key": key, "secret": store[key]}
            return {"ok": False, "error": f"No existe '{key}' en la bóveda privada."}
        elif act == "delete":
            store.pop(key, None)
            self._write_store(store)
            return {"ok": True, "deleted": key}
        return {"ok": True, "private_keys": list(store.keys())}


class ProactiveAgendaManager:
    """Manages local calendar events & timed voice reminders, triggering proactive notifications."""

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = self._load()

    def _load(self) -> List[Dict[str, Any]]:
        if AGENDA_FILE.exists():
            try:
                return json.loads(AGENDA_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass
        return []

    def _save(self) -> None:
        try:
            AGENDA_FILE.write_text(json.dumps(self.items, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def add_reminder(self, title: str, minutes_from_now: int = 0, exact_time_hhmm: str = "") -> Dict[str, Any]:
        now = datetime.now()
        if exact_time_hhmm and ":" in exact_time_hhmm:
            try:
                hh, mm = [int(x) for x in exact_time_hhmm.strip().split(":")[:2]]
                due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if due <= now:
                    due += timedelta(days=1)
            except Exception:
                due = now + timedelta(minutes=max(1, minutes_from_now or 5))
        else:
            due = now + timedelta(minutes=max(1, minutes_from_now or 5))

        entry = {
            "title": title,
            "due_ts": due.timestamp(),
            "due_human": due.strftime("%Y-%m-%d %H:%M"),
            "notified": False,
        }
        self.items.append(entry)
        self._save()
        return {"ok": True, "scheduled": entry}

    def list_upcoming(self) -> Dict[str, Any]:
        pending = [x for x in self.items if not x.get("notified")]
        return {"ok": True, "upcoming_agenda": pending}

    def pop_due_alerts(self) -> List[str]:
        now_ts = time.time()
        alerts: List[str] = []
        changed = False
        for it in self.items:
            if not it.get("notified") and now_ts >= float(it.get("due_ts", 0)):
                it["notified"] = True
                alerts.append(str(it.get("title", "Recordatorio")))
                changed = True
        if changed:
            self._save()
        return alerts
