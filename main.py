from __future__ import annotations

import argparse
import ctypes
import json
import multiprocessing
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Ensure `src/` is on sys.path even without editable install
REPO_ROOT = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from jarvis.core.instance import (  # noqa: E402
    instance_mutex_name,
    instance_pid_path,
    resolve_api_port,
    startup_shortcut_name,
)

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
    / startup_shortcut_name(REPO_ROOT)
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


def _is_port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def _release_instance_mutex() -> None:
    global _SINGLE_INSTANCE_MUTEX
    if _SINGLE_INSTANCE_MUTEX is not None and os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(_SINGLE_INSTANCE_MUTEX)
        _SINGLE_INSTANCE_MUTEX = None


def _enforce_single_gui_instance(force_restart: bool = False, *, port: int | None = None) -> bool:
    global _SINGLE_INSTANCE_MUTEX
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return True
    if os.name == "nt":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, instance_mutex_name(REPO_ROOT))
        already_exists = ctypes.get_last_error() == 183
        if not handle:
            raise OSError("No se pudo asegurar una instancia independiente de NOVA")
        _SINGLE_INSTANCE_MUTEX = handle
        if already_exists:
            _release_instance_mutex()
            print("Esta copia ya está activa. Ciérrala manualmente antes de reiniciarla.")
            return False
    # Never terminate a process based on its PID, caption or a port it owns.
    if port is not None and _is_port_listening(port):
        _release_instance_mutex()
        print(f"El puerto {port} está ocupado. NOVA no cerrará ningún proceso; elige otro puerto.")
        return False
    if force_restart:
        print("Reinicio seguro: no se cerrará ninguna otra instancia ni proceso.")
    try:
        instance_pid_path(REPO_ROOT).write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        _release_instance_mutex()
        raise
    return True


def _prewarm_voice_imports() -> None:
    """Overlaps heavy Live API & audio imports after the floating bar paints so UI stays snappy."""
    try:
        time.sleep(0.45)
        import google.genai  # noqa: F401
        import sounddevice  # noqa: F401

        import jarvis.voice.live_session  # noqa: F401
        from jarvis.voice.vad import _get_scipy_signal

        _get_scipy_signal()
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NOVA v4.0 — Advanced Autonomous Operator")
    parser.add_argument("--doctor", action="store_true", help="Ejecuta autodiagnóstico completo de hardware y servicios.")
    parser.add_argument("--cli", action="store_true", help="Inicia sesión interactiva por línea de comandos.")
    parser.add_argument("--prompt", type=str, default="", help="Ejecuta una misión única verificada por CLI y sale.")
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Inicia GUI en modo nube flotante ligera (Skydive) con acceso al Centro de Misión.",
    )
    parser.add_argument(
        "--full-panel",
        action="store_true",
        help="Abre directamente el Centro de Misión completo en lugar del modo nube flotante nativo.",
    )
    parser.add_argument("--offline", action="store_true", help="Fuerza modo estrictamente local sin llamadas externas.")
    parser.add_argument("--no-api", action="store_true", help="Omite el servidor FastAPI loopback en modo GUI.")
    parser.add_argument(
        "--lan-bridge",
        action="store_true",
        help="Expone la API autenticada en la red Wi-Fi local (0.0.0.0) para conexión manual desde NOVA Android.",
    )
    parser.add_argument("--restart", action="store_true", help="Arranca esta copia si no está activa; no termina otros procesos.")
    parser.add_argument("--autostart", choices=["enable", "disable", "status"], help="Gestiona inicio reversible en Windows.")
    args = parser.parse_args(argv)

    if args.autostart:
        return handle_autostart(args.autostart)

    gui_mode = not (args.doctor or args.prompt or args.cli)
    if gui_mode:
        if not _enforce_single_gui_instance(force_restart=args.restart, port=None if args.no_api else resolve_api_port(REPO_ROOT)):
            return 0

    from jarvis.app import build_runtime  # noqa: E402
    from jarvis.core.contracts import UserRequest  # noqa: E402

    runtime = build_runtime(REPO_ROOT, offline=True if args.offline else None)
    if args.lan_bridge:
        runtime.config.api_host = "0.0.0.0"
    try:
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

        # GUI Mode + Loopback API server (imported/built off the main thread for fast window paint)
        if not args.no_api:

            def _serve_api() -> None:
                try:
                    import uvicorn

                    from jarvis.api.routes import create_api_app

                    api_app = create_api_app(runtime)
                except Exception:
                    return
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

            threading.Thread(target=_serve_api, daemon=True, name="nova-api-server").start()

        runtime.scheduler.start()
        from jarvis.ui.desktop import launch_desktop_ui

        if gui_mode and not args.offline and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            threading.Thread(target=_prewarm_voice_imports, daemon=True).start()

        return launch_desktop_ui(runtime, compact=not args.full_panel)
    finally:
        runtime.shutdown()
        _release_instance_mutex()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
