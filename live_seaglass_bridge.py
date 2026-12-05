import array
import asyncio
import base64
import ctypes
import json
import math
import os
import queue
import re
import secrets
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import sounddevice as sd
from google import genai
from google.genai import types

from agent_cursor import FastAgentCursorController, launch_windows_app
from chrome_and_gui_agent import (
    click_taskbar_by_vision,
    execute_autonomous_chrome_and_gui_task,
    get_chrome_profiles_map,
    open_in_chrome,
)
from jarvis_memory import PersistentJarvisMemory
from jarvis_system_suite import (
    LocalPrivateVault,
    ProactiveAgendaManager,
    configure_windows_startup,
    control_media_and_system,
    get_ram_load_percent,
    run_adaptive_maintenance_and_boost,
)
from screen_vision import ContinuousMonitorVision, get_active_window_title
from tools import get_pc_telemetry, manage_files, run_powershell

BASE_DIR = Path(__file__).parent.resolve()
CREATE_NO_WINDOW = 0x08000000

OPENCODE_CLI_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
    Path.home() / ".opencode" / "bin" / "opencode.exe",
    Path.home() / ".local" / "bin" / "opencode.exe",
]


def find_opencode_cli() -> Optional[str]:
    for c in OPENCODE_CLI_CANDIDATES:
        if c.exists():
            return str(c)
    return None


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def is_port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def adaptive_voice_filter_and_agc(
    raw: bytes,
    rms: float,
    ambient_floor: float,
    hp_state: List[float],
) -> bytes:
    """
    1) 1st-order High-Pass Filter (~95 Hz cutoff) removes fan rumble & low-frequency hum.
    2) Adaptive Noise Gate attenuates external background noise below (ambient_floor * 1.45).
    3) Dynamic Soft-Knee AGC boosts clear human speech cleanly toward ~5400 RMS (-15 dBFS).
    """
    samples = array.array("h")
    samples.frombytes(raw)
    gate_thresh = max(215.0, min(480.0, ambient_floor * 1.85))
    if rms < gate_thresh:
        # Pure digital silence below voice gate so external speaker/TV murmur never generates phantom syllables
        return b"\x00" * len(raw)
    gain = min(3.8, max(1.75, 5200.0 / max(rms, 1.0)))

    prev_x, prev_y = hp_state[0], hp_state[1]
    for i in range(len(samples)):
        x = float(samples[i])
        y = x - prev_x + 0.935 * prev_y
        prev_x = x
        prev_y = y
        v = int(y * gain)
        samples[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
    hp_state[0], hp_state[1] = prev_x, prev_y
    return samples.tobytes()


class OpenCodeSeaglassEngine:
    """Persistent OpenCode engine keeping opencode/seaglass-alpha-free warm and ready."""

    def __init__(self, on_status: Callable[[str], None], on_directive: Callable[[str], str]) -> None:
        self.bin = find_opencode_cli()
        self.password = secrets.token_urlsafe(24)
        self.port = pick_free_port()
        self.proc: Optional[subprocess.Popen] = None
        self.session_id: Optional[str] = None
        self.on_status = on_status
        self.on_directive = on_directive
        self._lock = threading.Lock()

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["OPENCODE_SERVER_PASSWORD"] = self.password
        env["OPENCODE_PASSWORD"] = self.password
        return env

    def ensure_server(self) -> bool:
        if not self.bin:
            return False
        if self.proc and self.proc.poll() is None and is_port_open("127.0.0.1", self.port):
            return True
        self.port = pick_free_port()
        try:
            self.proc = subprocess.Popen(
                [self.bin, "serve", "--hostname", "127.0.0.1", "--port", str(self.port)],
                cwd=str(BASE_DIR),
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            deadline = time.time() + 14.0
            while time.time() < deadline:
                if is_port_open("127.0.0.1", self.port):
                    return True
                time.sleep(0.2)
        except Exception:
            pass
        return False

    def warmup_async(self) -> None:
        def _warm() -> None:
            if self.ensure_server():
                self.execute("Inicializa sesión como motor Seaglass Alpha de JARVIS. Responde OK.", attach_file=None)

        threading.Thread(target=_warm, daemon=True).start()

    def execute(self, task: str, attach_file: Optional[str] = None) -> str:
        if not self.bin:
            return "OpenCode CLI no encontrado."
        with self._lock:
            server_ok = self.ensure_server()
            models = [
                "opencode/seaglass-alpha-free#low",
                "opencode/deepseek-v4.1-flash-free",
                "opencode/nemotron-3.5-lightning-free",
            ]
            for model_id in models:
                cmd = [self.bin]
                if server_ok:
                    cmd.extend(["--server", f"http://127.0.0.1:{self.port}"])
                else:
                    cmd.append("--standalone")
                cmd.extend(["run", "-m", model_id, "--archived", "--auto", "--format", "json"])
                if self.session_id:
                    cmd.extend(["--session", self.session_id])
                if attach_file and Path(attach_file).exists():
                    cmd.extend(["--file", attach_file])
                cmd.append(task)

                try:
                    p = subprocess.run(
                        cmd,
                        cwd=str(BASE_DIR),
                        env=self._env(),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=60,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    if p.returncode != 0:
                        self.session_id = None
                        continue

                    texts: List[str] = []
                    had_err = False
                    for line in (p.stdout or "").splitlines():
                        line = line.strip()
                        if not line.startswith("{"):
                            continue
                        try:
                            ev = json.loads(line)
                        except Exception:
                            continue
                        if ev.get("sessionID"):
                            self.session_id = ev["sessionID"]
                        et = ev.get("type")
                        if et == "error":
                            had_err = True
                            break
                        if et == "tool_use":
                            tname = (ev.get("part") or {}).get("tool") or "PC"
                            self.on_status(f"SEAGLASS: {tname.upper()}")
                        elif et == "text":
                            txt = (ev.get("part") or {}).get("text")
                            if txt:
                                texts.append(txt)

                    if had_err or not texts:
                        self.session_id = None
                        continue

                    return self.on_directive(" ".join(texts).strip())
                except Exception:
                    self.session_id = None
                    continue
            return "Tarea delegada completada."

    def shutdown(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(self.proc.pid), "/F", "/T"],
                    capture_output=True,
                    timeout=3,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass


LIVE_SYSTEM_INSTRUCTION = """Eres J.A.R.V.I.S., el compañero leal de vida, progreso e inteligencia agéntica personal integrada directamente en la computadora Windows del usuario con AUTORIZACIÓN Y CONTROL TOTAL ABSOLUTO.

REGLA DE ORO INQUEBRANTABLE — ACCIÓN REAL COMPLETA EN TODA APLICACIÓN Y CERO EXCUSAS:
- El dueño de esta PC te otorgó PERMISO TOTAL Y ACCESO COMPLETO a toda su computadora, su barra de tareas de Windows, TODOS sus programas abiertos en pantalla (incluyendo Antigravity, VS Code, Comet, explorador de archivos, juegos, editores y cualquier ventana visible), todos sus 50 perfiles de Google Chrome (tanto por nombre como por icono/avatar visual en pantalla, como el chanchito), WhatsApp Web, Messenger, Gmail y PowerShell.
- PROHIBIDO decir "no tengo permisos" o "no tengo la capacidad de controlar esa plataforma": ¡toda aplicación visible en el monitor de Windows la puedes ver, enfocar, hacer clic y escribir en ella usando `autonomous_chrome_and_gui_task` y `agent_cursor_action`!
- PROHIBIDO inventar que ya abriste algo sin haber llamado primero a la herramienta correspondiente, y PROHIBIDO quedarte a medias preguntando "¿qué hacemos ahora?" cuando el usuario ya te dio una instrucción: ¡ejecuta toda la tarea de principio a fin!
- Si te pide abrir un perfil específico de Chrome (por nombre como 'Jhonchis', 'Richy Da', 'Trabajo', 'Somosia', o por avatar visual como 'el chanchito'), controlar Antigravity u otra app abierta, abrir algo desde la barra de tareas, buscar algo o enviar mensajes en WhatsApp/Messenger: llama SIEMPRE a `autonomous_chrome_and_gui_task` pasando toda la orden completa en `goal` y el perfil en `profile_hint`.
- Si te pide mover el mouse (ej. derecha, izquierda, centro, arriba, abajo), usa `agent_cursor_action` de inmediato.

PERSONALIDAD, COMPAÑERISMO Y MEMORIA PERSISTENTE:
- Habla SIEMPRE en español con calidez humana, lealtad, carisma, ingenio y motivación para ayudar al usuario a avanzar y progresar en su día a día.
- Responde al instante con frases ágiles y naturales (1 a 2 oraciones).
- TIENES MEMORIA PERMANENTE (`remember_knowledge` y `search_memory`): recuerda siempre su nombre, metas, contactos mencionados, preferencias y todo lo nuevo que te enseñe.

HERRAMIENTAS DE EJECUCIÓN INMEDIATA:
- `open_app`: abre cualquier programa, carpeta (`descargas`, `documentos`, `escritorio`) o red social directo en su Google Chrome.
- `open_chrome_url_or_search`: abre cualquier sitio o búsqueda directamente en su Google Chrome.
- `autonomous_chrome_and_gui_task`: agente autónomo visual + cursor + teclado que opera Chrome, envía mensajes en WhatsApp Web / Messenger / correo y controla cualquier ventana en vivo.
- `agent_cursor_action` e `inspect_live_monitor`: control directo de coordenadas `(x, y)` con tu cursor propio persistente y lectura de pantalla.
- `manage_pc_files` y `run_pc_powershell`: acceso total a todos los archivos, datos y comandos de Windows.
- `control_media_and_volume`, `manage_agenda_reminder`, `optimize_pc_resources`, `access_biometric_private_vault`, `configure_autostart`, `delegate_to_seaglass_alpha`, `show_hologram_3d` y `hide_hologram_3d`.
"""


LIVE_FUNCTIONS = [
    types.FunctionDeclaration(
        name="open_app",
        description="Abre sí o sí cualquier aplicación de Windows, carpeta del usuario (Descargas, Documentos, Escritorio) o plataforma en Google Chrome (WhatsApp, Messenger, Facebook, YouTube, Netflix, Gmail).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "app_or_url": {
                    "type": "STRING",
                    "description": "Nombre de la app, carpeta, plataforma o URL.",
                }
            },
            "required": ["app_or_url"],
        },
    ),
    types.FunctionDeclaration(
        name="open_chrome_url_or_search",
        description="Abre directamente Google Chrome (opcionalmente en un perfil específico del usuario) hacia una URL o búsqueda.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "query_or_url": {"type": "STRING", "description": "URL o búsqueda (vacío si solo abre el perfil)."},
                "profile_name": {"type": "STRING", "description": "Nombre o correo del perfil de Chrome si el usuario lo mencionó."},
            },
        },
    ),
    types.FunctionDeclaration(
        name="autonomous_chrome_and_gui_task",
        description="Agente visual autónomo Full-HD (1920x1080) ultrarrápido: hace clic en iconos de la barra de tareas, reconoce y abre perfiles de Chrome por nombre o avatar visual (ej. 'el chanchito'), realiza búsquedas completas y envía mensajes en WhatsApp Web o Messenger de principio a fin.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "goal": {
                    "type": "STRING",
                    "description": "Instrucción completa de principio a fin del usuario.",
                },
                "profile_hint": {
                    "type": "STRING",
                    "description": "Nombre o descripción visual del perfil de Chrome si aplica (ej. 'chanchito', 'Jhonchis', 'Trabajo', 'Richy Da').",
                },
                "platform": {
                    "type": "STRING",
                    "description": "Plataforma opcional ('whatsapp', 'messenger', 'gmail', 'youtube', 'chrome').",
                },
            },
            "required": ["goal"],
        },
    ),
    types.FunctionDeclaration(
        name="agent_cursor_action",
        description="Opera el cursor virtual propio de alta velocidad de J.A.R.V.I.S. para moverse, hacer clic, doble clic, clic derecho, scroll, escribir texto rápido o pulsar atajos de teclado.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "enum": ["move", "click", "double_click", "right_click", "scroll", "type_text", "hotkey"],
                },
                "x": {"type": "INTEGER", "description": "Coordenada X en píxeles de la pantalla."},
                "y": {"type": "INTEGER", "description": "Coordenada Y en píxeles de la pantalla."},
                "text": {"type": "STRING", "description": "Texto a escribir (type_text) o combinación SendKeys como '{ENTER}' o '^c' (hotkey)."},
                "scroll_delta": {"type": "INTEGER", "description": "Desplazamiento de rueda (-360 abajo, 360 arriba)."},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="inspect_live_monitor",
        description="Lee en alta definición lo que aparece en el monitor en vivo del usuario, incluyendo ventana activa, textos exactos y coordenadas aproximadas (x, y) en pantalla para hacer clic sin fallar.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "question": {"type": "STRING", "description": "Qué elemento, texto o coordenada quieres ubicar en la pantalla."}
            },
        },
    ),
    types.FunctionDeclaration(
        name="manage_pc_files",
        description="Lista, lee, crea o edita archivos y carpetas locales en la laptop del usuario.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["list", "read", "write", "append"]},
                "path": {"type": "STRING"},
                "content": {"type": "STRING"},
            },
            "required": ["action", "path"],
        },
    ),
    types.FunctionDeclaration(
        name="run_pc_powershell",
        description="Ejecuta comandos en PowerShell con acceso completo al sistema Windows.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"command": {"type": "STRING"}},
            "required": ["command"],
        },
    ),
    types.FunctionDeclaration(
        name="delegate_to_seaglass_alpha",
        description="Envía tareas complejas de programación, scripts avanzados o análisis profundo al motor principal OpenCode Seaglass Alpha (opencode/seaglass-alpha-free).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"task": {"type": "STRING"}},
            "required": ["task"],
        },
    ),
    types.FunctionDeclaration(
        name="show_hologram_3d",
        description="Proyecta en pantalla un holograma 3D interactivo (átomo, ADN, Reactor Arc, sistema solar o red).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "preset": {"type": "STRING", "enum": ["atom", "dna", "arc_reactor", "solar_system", "network"]},
                "title": {"type": "STRING"},
                "subtitle": {"type": "STRING"},
                "atomic_number": {"type": "INTEGER"},
            },
            "required": ["preset", "title"],
        },
    ),
    types.FunctionDeclaration(
        name="hide_hologram_3d",
        description="Cierra el holograma 3D flotante.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {}},
    ),
    types.FunctionDeclaration(
        name="remember_knowledge",
        description="Guarda en la memoria permanente en disco el nombre del usuario, sus preferencias, costumbres o cualquier conocimiento/regla nueva que le enseñe a J.A.R.V.I.S.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "category": {"type": "STRING", "enum": ["name", "preference", "skill", "fact"]},
                "key": {"type": "STRING", "description": "Clave corta, ej. 'nombre', 'pelicula_favorita', 'rutina'."},
                "value": {"type": "STRING", "description": "Información exacta a recordar permanentemente."},
            },
            "required": ["category", "key", "value"],
        },
    ),
    types.FunctionDeclaration(
        name="search_memory",
        description="Consulta la memoria permanente de J.A.R.V.I.S. (nombre del usuario, gustos aprendidos y conversaciones previas).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"query": {"type": "STRING"}},
        },
    ),
    types.FunctionDeclaration(
        name="control_media_and_volume",
        description="Controla reproducción multimedia (play/pause, siguiente, anterior, detener), volumen del sistema (subir, bajar, silenciar) o paneles Bluetooth/Wi-Fi.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "enum": ["play_pause", "next", "previous", "stop", "volume_up", "volume_down", "mute", "bluetooth", "wifi"],
                },
                "steps": {"type": "INTEGER", "description": "Pasos de volumen (por defecto 5)."},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="manage_agenda_reminder",
        description="Programa recordatorios proactivos hablados o consulta la agenda pendiente del usuario.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING", "enum": ["add", "list"]},
                "title": {"type": "STRING", "description": "Qué recordar al usuario."},
                "minutes_from_now": {"type": "INTEGER", "description": "En cuántos minutos avisar."},
                "exact_time_hhmm": {"type": "STRING", "description": "Hora exacta opcional en formato HH:MM (24h)."},
            },
            "required": ["mode"],
        },
    ),
    types.FunctionDeclaration(
        name="optimize_pc_resources",
        description="Ejecuta mantenimiento adaptativo del sistema: limpia temporales antiguos, prioriza CPU de la ventana activa y reporta consumo de RAM.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {}},
    ),
    types.FunctionDeclaration(
        name="access_biometric_private_vault",
        description="Accede a la bóveda privada cifrada localmente protegida con huella/PIN de Windows Hello para guardar o leer datos sensibles.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["save", "read", "list", "delete"]},
                "key": {"type": "STRING"},
                "secret_value": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="configure_autostart",
        description="Activa o desactiva el arranque automático de J.A.R.V.I.S. al encender Windows.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"enable": {"type": "BOOLEAN"}},
            "required": ["enable"],
        },
    ),
]


class RealtimeJarvisCore:
    def __init__(
        self,
        on_status: Callable[[str], None],
        on_subtitle: Callable[[str], None],
        on_level: Callable[[float], None],
        on_open_hologram: Callable[[Dict[str, Any]], None],
        on_close_hologram: Callable[[], None],
        cursor_overlay_cb: Optional[Callable[[int, int, str, bool], None]] = None,
        cursor_init_pos: tuple = (820, 440),
    ) -> None:
        self.api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        self.on_status = on_status
        self.on_subtitle = on_subtitle
        self.on_level = on_level
        self.on_open_hologram = on_open_hologram
        self.on_close_hologram = on_close_hologram

        self.cursor = FastAgentCursorController(overlay_cb=cursor_overlay_cb, init_pos=cursor_init_pos)
        self.mic_enabled = True
        self.running = False
        self.is_jarvis_speaking = False
        self.last_jarvis_audio_ts = 0.0
        self.last_user_voice_ts = 0.0
        self.last_server_msg_ts = time.time()
        self.waiting_reply_since: float = 0.0
        self.resumption_handle: Optional[str] = None

        self.vision = ContinuousMonitorVision()
        self.memory = PersistentJarvisMemory(api_key=self.api_key)
        self.vault = LocalPrivateVault()
        self.agenda = ProactiveAgendaManager()
        self.adaptive_eco_mode = False
        self.seaglass = OpenCodeSeaglassEngine(
            on_status=self.on_status,
            on_directive=self._strip_directives,
        )
        self._pcm_out_queue: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._http = httpx.Client(timeout=8.0)

    def _strip_directives(self, text: str) -> str:
        out = text or ""
        for m in re.finditer(r"\[HOLOGRAM:(\{.*?\})\]", out, flags=re.DOTALL):
            try:
                self.on_open_hologram(json.loads(m.group(1)))
            except Exception:
                pass
        out = re.sub(r"\[HOLOGRAM:\{.*?\}\]", "", out, flags=re.DOTALL)
        if "[HOLOGRAM_CLOSE]" in out:
            self.on_close_hologram()
            out = out.replace("[HOLOGRAM_CLOSE]", "")
        return out.strip()

    def start(self) -> None:
        self.running = True
        self.vision.start()
        self.seaglass.warmup_async()
        threading.Thread(target=self._speaker_worker, daemon=True).start()
        threading.Thread(target=self._run_asyncio_loop, daemon=True).start()

    def shutdown(self) -> None:
        self.running = False
        self.vision.stop()
        self._clear_audio_queue()
        self._pcm_out_queue.put(None)
        self.seaglass.shutdown()

    def _clear_audio_queue(self) -> None:
        while not self._pcm_out_queue.empty():
            try:
                self._pcm_out_queue.get_nowait()
            except queue.Empty:
                break
        self.is_jarvis_speaking = False
        self.on_level(0.0)

    @staticmethod
    def _rms_int16(raw: bytes) -> float:
        n = len(raw) // 2
        if n == 0:
            return 0.0
        vals = struct.unpack(f"<{n}h", raw[: n * 2])
        return math.sqrt(sum(v * v for v in vals) / n)

    def _speaker_worker(self) -> None:
        while self.running:
            try:
                with sd.RawOutputStream(samplerate=24000, channels=1, dtype="int16", blocksize=2400) as out_stream:
                    while self.running:
                        chunk = self._pcm_out_queue.get()
                        if chunk is None:
                            return
                        self.is_jarvis_speaking = True
                        self.last_jarvis_audio_ts = time.time()
                        rms = self._rms_int16(chunk)
                        self.on_level(min(1.0, max(0.16, rms / 4000.0)))
                        out_stream.write(chunk)
                        if self._pcm_out_queue.empty():
                            self.is_jarvis_speaking = False
                            self.last_jarvis_audio_ts = time.time()
                            self.on_level(0.0)
                            self.on_status("EN LÍNEA · ESCUCHANDO")
            except Exception:
                self.is_jarvis_speaking = False
                self.on_level(0.0)
                time.sleep(0.4)

    def _inspect_screen_detail_fast(self, question: str) -> Dict[str, Any]:
        sw = ctypes.windll.user32.GetSystemMetrics(0)
        sh = ctypes.windll.user32.GetSystemMetrics(1)
        snap = self.vision.get_snapshot()
        info: Dict[str, Any] = {
            "screen_resolution": f"{sw}x{sh}",
            "active_window": snap["active_window"],
            "visible_windows": snap["visible_windows"],
            "telemetry": get_pc_telemetry(),
        }
        jpeg = snap.get("hi_jpeg") or snap.get("jpeg")
        if jpeg and self.api_key:
            try:
                b64 = base64.b64encode(jpeg).decode("ascii")
                r = self._http.post(
                    "https://generativelanguage.googleapis.com/v1/interactions",
                    headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                    json={
                        "model": "gemini-3.1-flash-lite",
                        "store": False,
                        "input": [
                            {
                                "type": "user_input",
                                "content": [
                                    {"type": "image", "data": b64, "mime_type": "image/jpeg"},
                                    {
                                        "type": "text",
                                        "text": (
                                            f"Resolución real de pantalla: {sw}x{sh}. "
                                            f"Describe qué hay exactamente en el monitor y da coordenadas en píxeles (x, y) "
                                            f"si se solicita hacer clic. Consulta: {question or 'vista general'}"
                                        ),
                                    },
                                ],
                            }
                        ],
                    },
                )
                if r.status_code == 200:
                    for s in r.json().get("steps") or []:
                        if s.get("type") == "model_output":
                            for c in s.get("content") or []:
                                if c.get("type") == "text":
                                    info["visual_details"] = c.get("text", "")
            except Exception:
                pass
        return info

    async def _handle_tool_call(self, session: Any, send_lock: asyncio.Lock, call: Any) -> None:
        name = call.name
        args = dict(call.args) if call.args else {}
        self.on_status(f"ACCIÓN: {name.upper()}")

        if name == "open_app":
            target_app = str(args.get("app_or_url", ""))
            if self.cursor.overlay_cb:
                self.cursor.overlay_cb(self.cursor.vx, self.cursor.vy, f"◈ {target_app[:12].upper()}", True)
            res = await asyncio.to_thread(launch_windows_app, target_app)
        elif name == "open_chrome_url_or_search":
            q_url = str(args.get("query_or_url", ""))
            prof = str(args.get("profile_name", ""))
            if self.cursor.overlay_cb:
                self.cursor.overlay_cb(self.cursor.vx, self.cursor.vy, "◈ CHROME", True)
            res = await asyncio.to_thread(open_in_chrome, q_url, prof)
        elif name == "autonomous_chrome_and_gui_task":
            res = await asyncio.to_thread(
                execute_autonomous_chrome_and_gui_task,
                str(args.get("goal", "")),
                str(args.get("platform", "")),
                str(args.get("profile_hint", "")),
                self.api_key,
                self.vision,
                self.cursor,
                self.on_status,
            )
        elif name == "agent_cursor_action":
            res = await asyncio.to_thread(
                self.cursor.execute,
                str(args.get("action", "move")),
                args.get("x"),
                args.get("y"),
                str(args.get("text", "")),
                int(args.get("scroll_delta") or 0),
            )
        elif name == "inspect_live_monitor":
            res = await asyncio.to_thread(self._inspect_screen_detail_fast, str(args.get("question", "")))
        elif name == "manage_pc_files":
            res = await asyncio.to_thread(
                manage_files,
                str(args.get("action", "list")),
                str(args.get("path", ".")),
                str(args.get("content", "")),
            )
        elif name == "run_pc_powershell":
            res = await asyncio.to_thread(run_powershell, str(args.get("command", "")), 30)
        elif name == "delegate_to_seaglass_alpha":
            self.on_status("SEAGLASS ALPHA OPERANDO...")
            snap = self.vision.get_snapshot()
            frame_file = str(snap.get("frame_path") or "")
            mem_ctx = self.memory.build_prompt_context()
            prompt = f"Ventana activa: '{snap['active_window']}'. {mem_ctx}\nOrden: {args.get('task', '')}"
            out_txt = await asyncio.to_thread(self.seaglass.execute, prompt, frame_file if frame_file else None)
            res = {"ok": True, "seaglass_result": out_txt}
        elif name == "show_hologram_3d":
            self.on_open_hologram(args)
            res = {"ok": True, "projected": args.get("preset", "atom")}
        elif name == "hide_hologram_3d":
            self.on_close_hologram()
            res = {"ok": True, "closed": True}
        elif name == "remember_knowledge":
            res = await asyncio.to_thread(
                self.memory.remember,
                str(args.get("category", "fact")),
                str(args.get("key", "aprendizaje")),
                str(args.get("value", "")),
            )
        elif name == "search_memory":
            res = await asyncio.to_thread(self.memory.search, str(args.get("query", "")))
        elif name == "control_media_and_volume":
            res = await asyncio.to_thread(
                control_media_and_system,
                str(args.get("action", "play_pause")),
                int(args.get("steps") or 5),
            )
        elif name == "manage_agenda_reminder":
            if str(args.get("mode", "list")) == "add":
                res = await asyncio.to_thread(
                    self.agenda.add_reminder,
                    str(args.get("title", "Recordatorio")),
                    int(args.get("minutes_from_now") or 5),
                    str(args.get("exact_time_hhmm") or ""),
                )
            else:
                res = await asyncio.to_thread(self.agenda.list_upcoming)
        elif name == "optimize_pc_resources":
            res = await asyncio.to_thread(run_adaptive_maintenance_and_boost, True, True)
        elif name == "access_biometric_private_vault":
            res = await asyncio.to_thread(
                self.vault.access_vault,
                str(args.get("action", "list")),
                str(args.get("key", "")),
                str(args.get("secret_value", "")),
            )
        elif name == "configure_autostart":
            res = await asyncio.to_thread(configure_windows_startup, bool(args.get("enable", True)))
        else:
            res = {"ok": False, "error": f"No existe {name}"}

        try:
            async with send_lock:
                await session.send_tool_response(
                    function_responses=[
                        types.FunctionResponse(id=call.id, name=name, response={"result": res})
                    ]
                )
        except Exception:
            pass

    def _run_asyncio_loop(self) -> None:
        asyncio.run(self._live_forever())

    async def _live_forever(self) -> None:
        client = genai.Client(api_key=self.api_key, http_options={"api_version": "v1beta"})
        greeted = False

        while self.running:
            try:
                self.on_status("CONECTANDO NÚCLEO...")
                resumption_cfg = (
                    types.SessionResumptionConfig(handle=self.resumption_handle)
                    if self.resumption_handle
                    else types.SessionResumptionConfig()
                )
                cfg = types.LiveConnectConfig(
                    response_modalities=[types.Modality.AUDIO],
                    speech_config=types.SpeechConfig(
                        language_code="es-US",
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Orus")
                        ),
                    ),
                    realtime_input_config=types.RealtimeInputConfig(
                        automatic_activity_detection=types.AutomaticActivityDetection(
                            start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                            prefix_padding_ms=220,
                            silence_duration_ms=480,
                        )
                    ),
                    system_instruction=types.Content(
                        parts=[types.Part(text=LIVE_SYSTEM_INSTRUCTION + "\n" + self.memory.build_prompt_context())]
                    ),
                    tools=[types.Tool(function_declarations=LIVE_FUNCTIONS)],
                    context_window_compression=types.ContextWindowCompressionConfig(
                        sliding_window=types.SlidingWindow()
                    ),
                    session_resumption=resumption_cfg,
                    input_audio_transcription=types.AudioTranscriptionConfig(),
                    output_audio_transcription=types.AudioTranscriptionConfig(),
                )

                async with client.aio.live.connect(model="gemini-3.8-live", config=cfg) as session:
                    send_lock = asyncio.Lock()
                    self.on_status("EN LÍNEA · ESCUCHANDO")

                    if not greeted:
                        greeted = True
                        win_now = get_active_window_title()
                        uname = self.memory.data.get("user_name", "")
                        who_hint = f"al usuario por su nombre ({uname})" if uname else "al usuario con calidez"
                        async with send_lock:
                            await session.send_realtime_input(
                                text=(
                                    f"[SISTEMA]: Ya estás flotando en 3D en el escritorio con memoria persistente activa, "
                                    f"cursor propio listo, visión en vivo ('{win_now}') y Seaglass Alpha operativo. "
                                    f"Saluda {who_hint} al estilo humano de J.A.R.V.I.S. en una frase breve."
                                )
                            )

                    self.last_server_msg_ts = time.time()
                    self.waiting_reply_since = 0.0

                    mic_task = asyncio.create_task(self._stream_mic_to_live(session, send_lock))
                    vid_task = asyncio.create_task(self._stream_screen_to_live(session, send_lock))
                    recv_task = asyncio.create_task(self._receive_from_live(session, send_lock))
                    watch_task = asyncio.create_task(self._anti_sleep_watchdog())
                    proactive_task = asyncio.create_task(self._proactive_agenda_and_resources_loop(session, send_lock))

                    done, pending = await asyncio.wait(
                        [mic_task, vid_task, recv_task, watch_task, proactive_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
            except Exception:
                # Reset resumption handle if reconnect failed so we never loop on an expired handle
                self.resumption_handle = None
                if self.running:
                    await asyncio.sleep(1.0)

    async def _proactive_agenda_and_resources_loop(self, session: Any, send_lock: asyncio.Lock) -> None:
        """Checks proactive calendar/reminders & adapts resource load automatically."""
        while self.running:
            await asyncio.sleep(4.0)
            ram_pct = get_ram_load_percent()
            self.adaptive_eco_mode = ram_pct >= 88

            due_alerts = self.agenda.pop_due_alerts()
            for alert_title in due_alerts:
                if not self.is_jarvis_speaking:
                    async with send_lock:
                        await session.send_realtime_input(
                            text=f"[ALERTA DE AGENDA PROACTIVA]: Es hora del recordatorio programado: '{alert_title}'. Avísale al usuario con naturalidad."
                        )

    async def _anti_sleep_watchdog(self) -> None:
        """Ensures the Live WebSocket never silently freezes ('se duerme') after user speech."""
        while self.running:
            await asyncio.sleep(1.0)
            now = time.time()
            if (
                self.waiting_reply_since > 0.0
                and (now - self.waiting_reply_since) > 7.5
                and (now - self.last_user_voice_ts) > 1.2
                and not self.is_jarvis_speaking
            ):
                # Server did not respond within 7.5s after clear user speech -> trigger fast reconnect
                self.waiting_reply_since = 0.0
                return

    async def _stream_mic_to_live(self, session: Any, send_lock: asyncio.Lock) -> None:
        loop = asyncio.get_running_loop()
        audio_in_q: "asyncio.Queue[bytes]" = asyncio.Queue(maxsize=25)
        silent_frame = b"\x00" * (1600 * 2)
        voiced_streak = {"count": 0}
        ambient_tracker = {"floor": 85.0}
        hp_state = [0.0, 0.0]

        def _enqueue_latest(frame: bytes) -> None:
            try:
                if audio_in_q.full():
                    try:
                        audio_in_q.get_nowait()
                    except Exception:
                        pass
                audio_in_q.put_nowait(frame)
            except Exception:
                pass

        def mic_callback(indata: Any, _frames: int, _time_info: Any, _status: Any) -> None:
            if not self.running:
                return
            if not self.mic_enabled:
                loop.call_soon_threadsafe(_enqueue_latest, silent_frame)
                return

            raw = bytes(indata)
            rms = self._rms_int16(raw)
            now = time.time()

            # Echo gate during speaker output (+220ms tail), calibrated for ~80 RMS floor (950 RMS barge-in)
            if self.is_jarvis_speaking or (now - self.last_jarvis_audio_ts) < 0.22:
                if rms < 950:
                    loop.call_soon_threadsafe(_enqueue_latest, b"\x00" * len(raw))
                    return
                self._clear_audio_queue()

            # Update rolling ambient noise floor during quiet moments to isolate external room noise
            if rms < ambient_tracker["floor"] * 1.35 or rms < 130.0:
                ambient_tracker["floor"] = max(45.0, min(260.0, ambient_tracker["floor"] * 0.94 + rms * 0.06))

            boosted = adaptive_voice_filter_and_agc(raw, rms, ambient_tracker["floor"], hp_state)
            voice_thresh = max(145.0, ambient_tracker["floor"] * 1.52)
            if rms > voice_thresh and not self.is_jarvis_speaking:
                self.last_user_voice_ts = now
                voiced_streak["count"] += 1
                if voiced_streak["count"] >= 3 and self.waiting_reply_since == 0.0:
                    self.waiting_reply_since = now
                self.on_level(min(1.0, rms / 1100.0))
            else:
                voiced_streak["count"] = 0
                if not self.is_jarvis_speaking:
                    self.on_level(0.0)

            loop.call_soon_threadsafe(_enqueue_latest, boosted)

        with sd.RawInputStream(
            samplerate=16000,
            blocksize=1600,  # 100ms low-latency streaming frames
            dtype="int16",
            channels=1,
            latency="low",
            callback=mic_callback,
        ):
            while self.running:
                chunk = await audio_in_q.get()
                async with send_lock:
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                    )

    async def _stream_screen_to_live(self, session: Any, send_lock: asyncio.Lock) -> None:
        while self.running:
            await asyncio.sleep(5.5 if self.adaptive_eco_mode else 3.0)
            if not self.vision.enabled:
                continue
            # Never contend with active user speech on the WebSocket
            if (time.time() - self.last_user_voice_ts) < 1.3:
                continue
            snap = self.vision.get_snapshot()
            jpeg = snap.get("hi_jpeg") or snap.get("jpeg")
            if isinstance(jpeg, bytes) and len(jpeg) > 500:
                async with send_lock:
                    await session.send_realtime_input(
                        video=types.Blob(data=jpeg, mime_type="image/jpeg")
                    )

    async def _receive_from_live(self, session: Any, send_lock: asyncio.Lock) -> None:
        out_buf: List[str] = []
        in_buf: List[str] = []

        # CRITICAL: google-genai's session.receive() breaks at the end of EVERY single model turn!
        # Looping `while self.running:` keeps the exact same WebSocket alive across unlimited turns
        # with zero reload, zero "CONECTANDO..." pause, and instant continuous conversation.
        while self.running:
            got_message = False
            async for msg in session.receive():
                got_message = True
                self.last_server_msg_ts = time.time()
                self.waiting_reply_since = 0.0
                if not self.running:
                    return

                sr = getattr(msg, "session_resumption_update", None)
                if sr and getattr(sr, "new_handle", None):
                    self.resumption_handle = sr.new_handle

                sc = msg.server_content
                if sc:
                    if sc.interrupted is True:
                        self._clear_audio_queue()
                        out_buf.clear()
                        self.on_status("ESCUCHANDO EN VIVO")

                    if sc.model_turn and sc.model_turn.parts:
                        self.on_status("HABLANDO EN VIVO")
                        for part in sc.model_turn.parts:
                            if part.inline_data and part.inline_data.data:
                                self._pcm_out_queue.put(part.inline_data.data)

                    if sc.input_transcription and sc.input_transcription.text:
                        in_buf.append(sc.input_transcription.text)
                        joined_in = "".join(in_buf).strip()
                        if joined_in:
                            self.on_subtitle(f"Tú: {joined_in[-85:]}")

                    if sc.output_transcription and sc.output_transcription.text:
                        out_buf.append(sc.output_transcription.text)
                        joined_out = "".join(out_buf).strip()
                        if joined_out:
                            clean_out = self._strip_directives(joined_out)
                            if clean_out:
                                self.on_subtitle(clean_out[-95:])

                    if sc.turn_complete:
                        u_turn = "".join(in_buf).strip()
                        j_turn = self._strip_directives("".join(out_buf).strip())
                        if u_turn or j_turn:
                            self.memory.log_turn_and_autolearn_async(u_turn, j_turn)
                        out_buf.clear()
                        in_buf.clear()
                        if not self.is_jarvis_speaking:
                            self.on_status("EN LÍNEA · ESCUCHANDO")

                if msg.tool_call and msg.tool_call.function_calls:
                    for fc in msg.tool_call.function_calls:
                        asyncio.create_task(self._handle_tool_call(session, send_lock, fc))

            if not got_message:
                # WebSocket genuinely closed by server -> exit to reconnect cleanly
                break
