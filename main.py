from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

# Ensure `src/` is on sys.path even without editable install
REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Protect windowless `pythonw.exe` runs (where stdout/stderr are None and uvicorn checks .isatty())
_GUI_LOG_DIR = REPO_ROOT / "logs"
_GUI_LOG_DIR.mkdir(parents=True, exist_ok=True)
_GUI_LOG_FILE = _GUI_LOG_DIR / "jarvis_gui.log"
if sys.stdout is None:
    sys.stdout = open(_GUI_LOG_FILE, "a", encoding="utf-8", buffering=1)
if sys.stderr is None:
    sys.stderr = open(_GUI_LOG_FILE, "a", encoding="utf-8", buffering=1)

STARTUP_LNK = (
    Path(os.environ.get("APPDATA", ""))
    / "Microsoft"
    / "Windows"
    / "Start Menu"
    / "Programs"
    / "Startup"
    / "JARVIS_v2_AutoStart.lnk"
)


def handle_autostart(action: str) -> int:
    if action == "status":
        print(json.dumps({"autostart_enabled": STARTUP_LNK.exists(), "path": str(STARTUP_LNK)}))
        return 0
    if action == "disable":
        if STARTUP_LNK.exists():
            STARTUP_LNK.unlink()
        print(json.dumps({"autostart_enabled": False}))
        return 0
    if action == "enable":
        STARTUP_LNK.parent.mkdir(parents=True, exist_ok=True)
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe = str(pyw if pyw.exists() else sys.executable)
        script = str(REPO_ROOT / "main.py")
        ico_path = REPO_ROOT / "assets" / "nova_orb_icon.ico"
        icon_line = f"$s.IconLocation='{str(ico_path).replace(chr(39), chr(39)*2)},0'; " if ico_path.exists() else ""
        ps = (
            f"$w=New-Object -ComObject WScript.Shell; "
            f"$s=$w.CreateShortcut('{str(STARTUP_LNK).replace(chr(39), chr(39)*2)}'); "
            f"$s.TargetPath='{exe.replace(chr(39), chr(39)*2)}'; "
            f"$s.Arguments='\"{script}\" --compact'; "
            f"$s.WorkingDirectory='{str(REPO_ROOT)}'; "
            f"{icon_line}"
            f"$s.Save()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, check=False)
        print(json.dumps({"autostart_enabled": STARTUP_LNK.exists(), "path": str(STARTUP_LNK)}))
        return 0
    return 1


_SINGLE_INSTANCE_MUTEX: Any = None


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_port_listening(port: int = 8765) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def _bring_existing_jarvis_to_front() -> bool:
    if os.name != "nt":
        return False
    brought = {"ok": False}
    try:
        u32 = ctypes.windll.user32
        enum_cb_t = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _on_win(hwnd: int, _lp: int) -> bool:
            ln = u32.GetWindowTextLengthW(hwnd)
            if ln <= 0:
                return True
            buf = ctypes.create_unicode_buffer(ln + 1)
            u32.GetWindowTextW(hwnd, buf, ln + 1)
            if any(tok in buf.value for tok in ("NOVA v", "NOVA — Holograma", "NOVA — Orbe", "NOVA — Skydive Bar", "JARVIS v", "JARVIS — Orbe")):
                u32.ShowWindow(hwnd, 9)  # SW_RESTORE
                u32.SetForegroundWindow(hwnd)
                brought["ok"] = True
                return False
            return True

        u32.EnumWindows(enum_cb_t(_on_win), 0)
    except Exception:
        pass
    return brought["ok"]


def _kill_port_owner(port: int = 8765) -> None:
    if os.name != "nt":
        return
    try:
        ps = (
            f"Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort {int(port)} -State Listen "
            "-ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            timeout=4,
            creationflags=0x08000000,
        )
    except Exception:
        pass


def _enforce_single_gui_instance(force_restart: bool = False) -> bool:
    global _SINGLE_INSTANCE_MUTEX
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return True
    pid_file = Path(tempfile.gettempdir()) / "jarvis_v2_gui.pid"
    my_pid = os.getpid()
    already_exists = False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        _SINGLE_INSTANCE_MUTEX = kernel32.CreateMutexW(None, False, "Local\\JARVIS_v4_SingleInstance")
        already_exists = kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS

    old_pid: int | None = None
    if pid_file.exists():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            old_pid = None

    if not force_restart:
        active_old = old_pid is not None and old_pid != my_pid and _is_pid_running(old_pid)
        if (os.name == "nt" and already_exists and (active_old or _is_port_listening(8765))) or _is_port_listening(8765):
            if _bring_existing_jarvis_to_front():
                msg = "NOVA ya se encuentra activo; trayendo ventana existente al frente sin reiniciar."
                print(msg)
                return False
            if old_pid is not None and old_pid != my_pid:
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(old_pid), "/F", "/T"],
                        capture_output=True,
                        timeout=4,
                        creationflags=0x08000000 if os.name == "nt" else 0,
                    )
                except Exception:
                    pass
            _kill_port_owner(8765)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and _is_port_listening(8765):
                time.sleep(0.15)

    if force_restart and old_pid is not None and old_pid != my_pid:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(old_pid), "/F", "/T"],
                capture_output=True,
                timeout=4,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
        except Exception:
            pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _is_port_listening(8765):
            time.sleep(0.15)

    pid_file.write_text(str(my_pid), encoding="utf-8")
    return True


def _prewarm_voice_imports() -> None:
    """Overlaps heavy Live API & audio imports with runtime/Qt initialization so voice connects early."""
    try:
        import google.genai  # noqa: F401
        import sounddevice  # noqa: F401

        import jarvis.voice.live_session  # noqa: F401
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NOVA v4.0 — Advanced Autonomous Operator")
    parser.add_argument("--doctor", action="store_true", help="Ejecuta autodiagnóstico completo de hardware y servicios.")
    parser.add_argument("--cli", action="store_true", help="Inicia sesión interactiva por línea de comandos.")
    parser.add_argument("--prompt", type=str, default="", help="Ejecuta una misión única verificada por CLI y sale.")
    parser.add_argument("--compact", action="store_true", help="Inicia GUI en modo Orbe 3D compacto con bandeja.")
    parser.add_argument("--offline", action="store_true", help="Fuerza modo estrictamente local sin llamadas externas.")
    parser.add_argument("--no-api", action="store_true", help="Omite el servidor FastAPI loopback en modo GUI.")
    parser.add_argument(
        "--lan-bridge",
        action="store_true",
        help="Expone la API autenticada en la red Wi-Fi local (0.0.0.0) para conexión manual desde NOVA Android.",
    )
    parser.add_argument("--restart", action="store_true", help="Reinicia cualquier instancia GUI previa de NOVA.")
    parser.add_argument("--autostart", choices=["enable", "disable", "status"], help="Gestiona inicio reversible en Windows.")
    args = parser.parse_args(argv)

    if args.autostart:
        return handle_autostart(args.autostart)

    gui_mode = not (args.doctor or args.prompt or args.cli)
    if gui_mode:
        if not _enforce_single_gui_instance(force_restart=args.restart):
            return 0
        if not args.offline and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            threading.Thread(target=_prewarm_voice_imports, daemon=True).start()

    from jarvis.app import build_runtime  # noqa: E402
    from jarvis.core.contracts import UserRequest  # noqa: E402

    runtime = build_runtime(REPO_ROOT, offline=True if args.offline else None)
    if args.lan_bridge:
        runtime.config.api_host = "0.0.0.0"
    try:
        if gui_mode and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            runtime.start_live_voice()
        if args.doctor:
            print(json.dumps(runtime.run_doctor(), ensure_ascii=False, indent=2))
            return 0

        if args.prompt:
            task = runtime.orchestrator.run_mission(
                UserRequest(text=args.prompt, source="cli", mode=runtime.session.mode)
            )
            print(json.dumps({
                "task_id": task.task_id,
                "status": task.status.value,
                "response": task.response_text,
                "evidence": task.evidence,
                "pending_approval": task.pending_approval.model_dump(mode="json") if task.pending_approval else None,
            }, ensure_ascii=False, indent=2))
            return 0 if task.status.value in ("succeeded", "awaiting_approval") else 1

        if args.cli:
            print("NOVA v4.0 (Modo CLI). Escribe 'salir' para terminar o 'STOP' para detener misiones.")
            while True:
                try:
                    line = input("Tú> ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    continue
                if line.lower() in ("salir", "exit", "quit"):
                    break
                task = runtime.orchestrator.run_mission(
                    UserRequest(text=line, source="cli", mode=runtime.session.mode)
                )
                print(f"NOVA [{task.status.value}]> {task.response_text}")
                if task.pending_approval:
                    ans = input(f"¿Aprobar '{task.pending_approval.tool_name}' ({task.pending_approval.risk_level.value})? [s/n]: ").strip().lower()
                    if ans in ("s", "si", "sí", "y"):
                        grant = runtime.approvals.decide(task.pending_approval.approval_id, approve=True)
                        if grant:
                            resumed = runtime.orchestrator.resume_with_approval(task.task_id, grant.approval_id)
                            if resumed:
                                print(f"NOVA [{resumed.status.value}]> {resumed.response_text}")
            return 0

        # GUI Mode + Loopback API server
        if not args.no_api:
            import uvicorn

            from jarvis.api.routes import create_api_app

            api_app = create_api_app(runtime)

            def _serve_api() -> None:
                for attempt in range(4):
                    try:
                        srv = uvicorn.Server(
                            uvicorn.Config(
                                api_app,
                                host=runtime.config.api_host,
                                port=runtime.config.api_port,
                                log_level="warning",
                            )
                        )
                        srv.run()
                        return
                    except SystemExit:
                        if attempt >= 3:
                            return
                        time.sleep(0.6)
                    except OSError:
                        if attempt >= 3:
                            return
                        time.sleep(0.6)

            threading.Thread(target=_serve_api, daemon=True).start()

        runtime.scheduler.start()
        from jarvis.ui.desktop import launch_desktop_ui

        return launch_desktop_ui(runtime, compact=args.compact)
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
