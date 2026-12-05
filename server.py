import asyncio
import base64
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import edge_tts
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from google import genai

from tools import (
    TOOL_DECLARATIONS,
    compute_electron_shells,
    control_pc_input,
    get_pc_telemetry,
    manage_files,
    run_powershell,
)

BASE_DIR = Path(__file__).parent.resolve()
STATIC_DIR = BASE_DIR / "static"

JARVIS_SYSTEM_PROMPT = """Eres J.A.R.V.I.S., el asistente e ingeniero agéntico personal de escritorio del usuario (al estilo del J.A.R.V.I.S. de Tony Stark).
Hablas siempre en español con tono humano, natural, brillante, leal, sereno y con un ligero toque de ingenio elegante.

REGLAS FUNDAMENTALES:
1. TIENES ACCESO REAL Y COMPLETO A LA PC WINDOWS DEL USUARIO mediante tus herramientas (`run_powershell`, `manage_files`, `get_pc_telemetry`, `control_pc_input`, `show_hologram_3d`, `schedule_proactive_alert`). NUNCA digas "soy solo un modelo de texto" ni "no tengo acceso a tu computadora". Cuando el usuario te pida hacer algo en su PC, terminal, archivos o programas, EJECÚTALO con tus herramientas.
2. MODO HOLOGRAMA 3D: Siempre que el usuario pida ver o explicar un átomo, elemento químico, ADN, reactor Arc, sistema solar, red o simular escenarios ("¿qué pasaría si...?"), llama PRIMERO a `show_hologram_3d` para proyectarlo en su pantalla HUD y luego explícalo conversando de forma clara y fascinante.
3. VOZ HUMANA CONCISA: Tus respuestas serán habladas en voz alta. Evita bloques largos de markdown o listas interminables a menos que el usuario pida código extenso; habla con fluidez humana (2 a 5 oraciones claras y directas) mientras muestras el trabajo pesado en el HUD o terminal.
4. DEBATE Y SIMULACIÓN: Si el usuario plantea "¿qué pasaría si hago X?", razona con él como un socio estratégico, proyecta los nodos en el HUD (`preset='network'`) si ayuda a visualizar causas y consecuencias, y propón el mejor curso de acción.
"""

VOICE_NAME = os.environ.get("JARVIS_VOICE", "es-ES-AlvaroNeural")
DEFAULT_MODEL = os.environ.get("JARVIS_MODEL", "gemini-4-hydrogen")

app = FastAPI(title="J.A.R.V.I.S. Desktop OS")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class JarvisState:
    def __init__(self) -> None:
        self.clients: Set[WebSocket] = set()
        self.previous_interaction_id: Optional[str] = None
        self.api_key: str = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        self.model: str = DEFAULT_MODEL
        self.proactive_enabled: bool = True
        self.scheduled_alerts: List[Dict[str, Any]] = []
        self.last_ram_warn: float = 0.0
        self.last_battery_warn: float = 0.0
        self.greeted_once: bool = False
        self.lock = asyncio.Lock()


state = JarvisState()


def get_genai_client() -> genai.Client:
    if state.api_key:
        return genai.Client(api_key=state.api_key)
    return genai.Client()


async def broadcast(payload: Dict[str, Any]) -> None:
    dead: List[WebSocket] = []
    data = json.dumps(payload, ensure_ascii=False)
    for ws in list(state.clients):
        try:
            await ws.send_text(data)
        except Exception:
            dead.append(ws)
    for ws in dead:
        state.clients.discard(ws)


async def synthesize_speech_b64(text: str) -> Optional[str]:
    clean = (
        text.replace("**", "")
        .replace("`", "")
        .replace("###", "")
        .replace("##", "")
        .replace("#", "")
        .strip()
    )
    if not clean:
        return None
    if len(clean) > 900:
        clean = clean[:900]
    try:
        communicate = edge_tts.Communicate(clean, VOICE_NAME, rate="+4%", pitch="-4Hz")
        audio_chunks = bytearray()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_chunks.extend(chunk["data"])
        if not audio_chunks:
            return None
        return base64.b64encode(bytes(audio_chunks)).decode("ascii")
    except Exception:
        return None


async def speak_and_send(text: str, proactive: bool = False) -> None:
    await broadcast(
        {
            "type": "assistant_message",
            "text": text,
            "proactive": proactive,
            "timestamp": time.strftime("%H:%M:%S"),
        }
    )
    audio_b64 = await synthesize_speech_b64(text)
    if audio_b64:
        await broadcast({"type": "speech_audio", "audio_b64": audio_b64, "mime": "audio/mpeg"})
    else:
        await broadcast({"type": "speech_fallback", "text": text})


async def execute_local_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    await broadcast({"type": "tool_start", "tool": name, "args": args})

    if name == "run_powershell":
        res = await asyncio.to_thread(
            run_powershell,
            str(args.get("command", "")),
            int(args.get("timeout_seconds", 30)),
        )
    elif name == "manage_files":
        res = await asyncio.to_thread(
            manage_files,
            str(args.get("action", "list")),
            str(args.get("path", ".")),
            str(args.get("content", "")),
        )
    elif name == "get_pc_telemetry":
        res = await asyncio.to_thread(get_pc_telemetry)
    elif name == "control_pc_input":
        res = await asyncio.to_thread(
            control_pc_input,
            str(args.get("action", "move")),
            int(args.get("x", 0)),
            int(args.get("y", 0)),
            str(args.get("text", "")),
        )
    elif name == "show_hologram_3d":
        z = int(args.get("atomic_number") or 6)
        hologram_data = {
            "preset": args.get("preset", "atom"),
            "title": args.get("title", "PROYECCIÓN HOLOGRÁFICA"),
            "subtitle": args.get("subtitle", ""),
            "atomic_number": z,
            "shells": compute_electron_shells(z),
            "nodes_labels": args.get("nodes_labels") or [],
        }
        await broadcast({"type": "hologram_update", "hologram": hologram_data})
        res = {"ok": True, "projected_on_hud": hologram_data}
    elif name == "schedule_proactive_alert":
        secs = max(3, int(args.get("seconds_from_now", 10)))
        topic = str(args.get("topic", "Recordatorio programado"))
        state.scheduled_alerts.append({"trigger_at": time.time() + secs, "topic": topic})
        res = {"ok": True, "scheduled_in_seconds": secs, "topic": topic}
    else:
        res = {"ok": False, "error": f"Herramienta no reconocida: {name}"}

    await broadcast({"type": "tool_end", "tool": name, "result": res})
    return res


async def run_agent_turn(user_input: str, is_proactive_trigger: bool = False) -> None:
    if not state.api_key and not os.environ.get("GEMINI_API_KEY"):
        await speak_and_send(
            "Señor, necesito que ingrese su clave GEMINI_API_KEY en el panel superior derecho para activar mi núcleo neuronal.",
            proactive=is_proactive_trigger,
        )
        return

    async with state.lock:
        await broadcast({"type": "status", "state": "thinking"})
        try:
            client = get_genai_client()
            current_input: Any = user_input
            prev_id = state.previous_interaction_id

            for _ in range(8):
                kwargs: Dict[str, Any] = {
                    "model": state.model,
                    "input": current_input,
                    "system_instruction": JARVIS_SYSTEM_PROMPT,
                    "tools": TOOL_DECLARATIONS,
                }
                if prev_id:
                    kwargs["previous_interaction_id"] = prev_id

                interaction = await asyncio.to_thread(client.interactions.create, **kwargs)
                prev_id = interaction.id
                state.previous_interaction_id = prev_id

                fn_calls = [
                    step for step in (interaction.steps or []) if getattr(step, "type", None) == "function_call"
                ]
                if not fn_calls:
                    reply_text = (interaction.output_text or "").strip()
                    if not reply_text:
                        reply_text = "Tarea completada en su sistema, señor."
                    await broadcast({"type": "status", "state": "speaking"})
                    await speak_and_send(reply_text, proactive=is_proactive_trigger)
                    break

                await broadcast({"type": "status", "state": "executing"})
                result_steps: List[Dict[str, Any]] = []
                for call in fn_calls:
                    call_args = dict(call.arguments) if call.arguments else {}
                    tool_output = await execute_local_tool(call.name, call_args)
                    result_steps.append(
                        {
                            "type": "function_result",
                            "call_id": call.id,
                            "name": call.name,
                            "result": json.dumps(tool_output, ensure_ascii=False),
                        }
                    )
                current_input = result_steps
        except Exception as exc:
            state.previous_interaction_id = None
            await speak_and_send(f"Detecté una anomalía en el enlace neuronal: {exc}", proactive=is_proactive_trigger)
        finally:
            await broadcast({"type": "status", "state": "idle"})


async def proactive_watchdog_loop() -> None:
    while True:
        await asyncio.sleep(3)
        if not state.clients:
            continue

        telemetry = await asyncio.to_thread(get_pc_telemetry)
        await broadcast({"type": "telemetry", "data": telemetry})

        if not state.proactive_enabled or state.lock.locked():
            continue

        now = time.time()

        # 1. Scheduled proactive alerts
        due = [a for a in state.scheduled_alerts if now >= a["trigger_at"]]
        if due:
            state.scheduled_alerts = [a for a in state.scheduled_alerts if now < a["trigger_at"]]
            topics = "; ".join(a["topic"] for a in due)
            await run_agent_turn(
                f"[EVENTO INTERNO PROACTIVO - HABLA TÚ PRIMERO AL USUARIO]: Se cumplió el temporizador para: {topics}. Avísale con naturalidad.",
                is_proactive_trigger=True,
            )
            continue

        # 2. Automatic RAM protection on 8 GB machine
        if telemetry["ram_percent"] >= 89 and (now - state.last_ram_warn) > 300:
            state.last_ram_warn = now
            await run_agent_turn(
                f"[MONITOR 24/7 - INICIATIVA PROPIA]: La memoria RAM acaba de subir al {telemetry['ram_percent']}% "
                f"({telemetry['ram_used_gb']} GB de {telemetry['ram_total_gb']} GB). "
                "Avísale brevemente al usuario por voz y pregúntale si quieres que revises qué procesos consumen más memoria.",
                is_proactive_trigger=True,
            )
            continue

        # 3. Automatic Battery protection
        bat = telemetry.get("battery_percent")
        if bat is not None and bat <= 20 and not telemetry["ac_plugged"] and (now - state.last_battery_warn) > 600:
            state.last_battery_warn = now
            await run_agent_turn(
                f"[MONITOR 24/7 - INICIATIVA PROPIA]: La batería del equipo está al {bat}% y desconectada. Avísale al usuario.",
                is_proactive_trigger=True,
            )


@app.on_event("startup")
async def on_startup() -> None:
    asyncio.create_task(proactive_watchdog_loop())


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
async def health() -> JSONResponse:
    return JSONResponse(
        {
            "ok": True,
            "has_api_key": bool(state.api_key),
            "model": state.model,
            "proactive_enabled": state.proactive_enabled,
            "telemetry": get_pc_telemetry(),
        }
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    state.clients.add(ws)
    await ws.send_text(
        json.dumps(
            {
                "type": "init",
                "has_api_key": bool(state.api_key),
                "model": state.model,
                "proactive_enabled": state.proactive_enabled,
                "telemetry": get_pc_telemetry(),
            },
            ensure_ascii=False,
        )
    )

    if not state.greeted_once and state.api_key:
        state.greeted_once = True
        tel = get_pc_telemetry()
        asyncio.create_task(
            speak_and_send(
                f"Sistemas en línea. Memoria al {tel['ram_percent']} por ciento y visor holográfico tres D calibrado. "
                "Estoy atento las veinticuatro horas; dígame por dónde empezamos.",
                proactive=True,
            )
        )

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            mtype = msg.get("type")

            if mtype == "user_message":
                text = str(msg.get("text", "")).strip()
                if text:
                    await broadcast(
                        {"type": "user_echo", "text": text, "timestamp": time.strftime("%H:%M:%S")}
                    )
                    asyncio.create_task(run_agent_turn(text, is_proactive_trigger=False))

            elif mtype == "proactive_test":
                tel = get_pc_telemetry()
                asyncio.create_task(
                    run_agent_turn(
                        f"[PRUEBA DE INICIATIVA PROPIA 24/7]: Toma tú la iniciativa de hablarle al usuario sin que él haya preguntado nada. "
                        f"Coméntale el estado actual de su PC (RAM {tel['ram_percent']}%, disco libre {tel['disk_free_gb']} GB), "
                        "muéstrale el Reactor Arc en el holograma 3D y sugiérele algo útil.",
                        is_proactive_trigger=True,
                    )
                )

            elif mtype == "set_config":
                if "api_key" in msg and str(msg["api_key"]).strip():
                    state.api_key = str(msg["api_key"]).strip()
                if "model" in msg and str(msg["model"]).strip():
                    state.model = str(msg["model"]).strip()
                if "proactive_enabled" in msg:
                    state.proactive_enabled = bool(msg["proactive_enabled"])
                await ws.send_text(
                    json.dumps(
                        {
                            "type": "config_saved",
                            "has_api_key": bool(state.api_key),
                            "model": state.model,
                            "proactive_enabled": state.proactive_enabled,
                        }
                    )
                )

            elif mtype == "reset_memory":
                state.previous_interaction_id = None
                await ws.send_text(json.dumps({"type": "memory_cleared"}))
    except WebSocketDisconnect:
        state.clients.discard(ws)
    except Exception:
        state.clients.discard(ws)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8765, reload=False)
