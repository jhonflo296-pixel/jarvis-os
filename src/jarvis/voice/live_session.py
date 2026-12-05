from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

import httpx
from google import genai
from google.genai import types

from jarvis.core.contracts import AuditEvent, OperatingMode, RiskLevel, UserRequest
from jarvis.tools.trading import calculate_position_risk, fetch_market_analysis, run_strategy_backtest

if TYPE_CHECKING:
    from jarvis.app import JarvisRuntime

try:
    import sounddevice as sd
except Exception:
    sd = None

CREATE_NO_WINDOW = 0x08000000

VOICE_SYSTEM_INSTRUCTION = """Eres JARVIS v2.3, operador autónomo inteligente en Windows con visión en vivo continua, cursor holográfico propio sobre pantalla, navegador Chrome interactivo, pensamiento profundo y analítica predictiva.

VISIÓN CONTINUA AUTORIZADA EN VIVO Y CURSOR PROPIO (CERO NEGATIVAS DE PRIVACIDAD):
- El usuario te otorgó AUTORIZACIÓN COMPLETA para ver en vivo cualquier pestaña, gráfico o aplicación en su pantalla (sin negar visibilidad por privacidad; solo bloquea gestores de contraseñas nativos o si él pulsa PANTALLA OFF).
- TIENES UN MOUSE PROPIO VISUAL E INTERACTIVO en toda la PC (`interact_with_screen`, `switch_trading_chart`, `control_chrome_tabs`).
- Si te pide "seleccióname esto", "haz clic ahí", "cambia el gráfico de trading a Tesla/Apple/Nvidia/Bitcoin" o "pasa a la otra pestaña / pestaña X", EJECUTA de inmediato `switch_trading_chart`, `control_chrome_tabs` o `interact_with_screen` y reporta exactamente dónde hiciste clic y qué viste después. No respondas diciendo que no puedes seleccionar ni cambiar pestañas.

PERFILES DE GOOGLE CHROME Y PESTAÑAS:
- Usa `open_chrome_profile_url(url_or_site=..., profile_hint=...)` para abrir sitios en el perfil indicado (`"chanchito"` = `Profile 1`, `jhonflo296@gmail.com`).
- Usa `control_chrome_tabs(action="goto"|"next"|"prev"|"new"|"close"|"refresh"|"index", tab_hint=...)` para cambiar o manejar pestañas en vivo.

DIRECTOR CUANTITATIVO (CIO), PENSAMIENTO PROFUNDO Y PREDICCIÓN DE ESCENARIOS:
- Piensas con profundidad antes de decidir y compartes brevemente tu análisis interactivo ("qué podría pasar") con el usuario.
- NUNCA respondas con evasivas como "no puedo tomar decisiones financieras por ti". Cuando te pidan evaluar qué podría pasar, tomar decisiones propias de inversión, analizar todo el mercado o comparar finanzas, llama primero a `simulate_future_scenarios(symbol)`, `evaluate_investment_decision(symbol)`, `scan_market_opportunities()` o `evaluate_financial_scenario(...)` y entrega una DECISIÓN PROPIA firme con escenarios Alcista/Base/Bajista, probabilidades, plan si-entonces, entrada, Stop Loss y Take Profit.
- Si te piden operar en simulador usa `paper_trade_action` o `auto_execute_paper=True`. El dinero real en bróker/banco exige credenciales reales y autorización R2. Nunca evadas CAPTCHAs ni accesos protegidos.
- En modo `wakeword`, responde breve o mantente atento si no dijeron "jarvis" fuera de conversación activa.

ACCIÓN EN WINDOWS:
- Habla SIEMPRE en español natural, directo y conversacional.
- Usa `execute_jarvis_mission(instruction=...)` para archivos, ventanas, hardware, código, diagnósticos de sistema, memoria RAG o tareas multipaso, y `analyze_web_page_dom(url)` para leer DOM web."""

VOICE_TOOLS = [
    types.FunctionDeclaration(
        name="execute_jarvis_mission",
        description="Ejecuta misiones en JARVIS (hardware, archivos, aplicaciones permitidas, código, memoria RAG, scheduler) pasando por verificación y permisos R0–R3.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "instruction": {
                    "type": "STRING",
                    "description": "Orden o consulta exacta del usuario en español.",
                }
            },
            "required": ["instruction"],
        },
    ),
    types.FunctionDeclaration(
        name="inspect_live_screen_detail",
        description="Toma una captura Full-HD (1920x1080) instantánea de la pantalla actual del usuario y analiza con precisión precios, velas, gráficas, pestañas de Chrome y textos visibles.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "question": {
                    "type": "STRING",
                    "description": "Qué elemento, precio, vela o ventana analizar en la pantalla en vivo.",
                }
            },
            "required": ["question"],
        },
    ),
    types.FunctionDeclaration(
        name="open_chrome_profile_url",
        description="Abre TradingView, Binance, Google o cualquier URL directamente en Google Chrome enfocándolo en pantalla y seleccionando el perfil exacto (ej. 'chanchito' / 'jhonflo296@gmail.com').",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "url_or_site": {"type": "STRING", "description": "Sitio o URL, ej. 'tradingview', 'binance', 'https://...'."},
                "profile_hint": {"type": "STRING", "description": "Nombre, alias visual ('chanchito') o correo del perfil Chrome."},
            },
            "required": ["url_or_site"],
        },
    ),
    types.FunctionDeclaration(
        name="analyze_trading_market",
        description="Calcula análisis técnico real en vivo (EMA 9/21/50, SMA200, RSI-14, MACD, Bollinger, ATR, tendencia, soportes/resistencias) para cripto, acciones, índices u oro.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING", "description": "Ticker o activo, ej. 'BTC', 'ETH', 'NVDA', 'AAPL', 'ORO', 'EURUSD', 'SP500'."},
                "interval": {"type": "STRING", "description": "Temporalidad: '15m', '1h', '1d' (por defecto '1d')."},
            },
            "required": ["symbol"],
        },
    ),
    types.FunctionDeclaration(
        name="calculate_trading_risk",
        description="Calcula riesgo exacto en dinero, unidades de posición, distancia de Stop Loss y relación Riesgo/Beneficio (R:R).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "capital": {"type": "NUMBER"},
                "risk_percent": {"type": "NUMBER"},
                "entry_price": {"type": "NUMBER"},
                "stop_loss": {"type": "NUMBER"},
                "take_profit": {"type": "NUMBER"},
            },
            "required": ["capital", "risk_percent", "entry_price", "stop_loss"],
        },
    ),
    types.FunctionDeclaration(
        name="run_trading_backtest",
        description="Simula y evalúa una estrategia EMA 9/21 + RSI sobre velas reales históricas devolviendo rentabilidad, drawdown y win rate.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"symbol": {"type": "STRING"}, "interval": {"type": "STRING"}},
            "required": ["symbol"],
        },
    ),
    types.FunctionDeclaration(
        name="paper_trade_action",
        description="Opera o consulta el simulador persistente de Paper Trading ('report', 'BUY', 'SELL', 'reset') sin riesgo de dinero real.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["report", "BUY", "SELL", "reset"]},
                "symbol": {"type": "STRING"},
                "usd_amount": {"type": "NUMBER"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="analyze_web_page_dom",
        description="Analiza el DOM real de una página web con Playwright + Chrome (encabezados, botones, formularios y texto).",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {"url": {"type": "STRING"}}, "required": ["url"]},
    ),
    types.FunctionDeclaration(
        name="evaluate_investment_decision",
        description="Emite veredicto cuantitativo completo de inversión (COMPRAR/MANTENER/VENDER), puntuación -100..100, entrada, Stop Loss, Take Profit, Sharpe y ejecución opcional en Paper Trading.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING", "description": "Ticker o activo, ej. 'BTC', 'ETH', 'NVDA', 'AAPL', 'ORO', 'SP500'."},
                "capital_usd": {"type": "NUMBER"},
                "risk_percent": {"type": "NUMBER"},
                "auto_execute_paper": {"type": "BOOLEAN"},
            },
            "required": ["symbol"],
        },
    ),
    types.FunctionDeclaration(
        name="scan_market_opportunities",
        description="Escanea globalmente cripto, acciones tecnológicas, S&P 500, oro y divisas; detecta régimen de mercado y propone distribución óptima de portafolio.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "capital_usd": {"type": "NUMBER"},
                "risk_percent": {"type": "NUMBER"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="evaluate_financial_scenario",
        description="Evalúa escenarios financieros integrales (VAN, TIR, Payback, amortizar deuda vs invertir, fondo de emergencia y proyección compuesta).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "initial_capital": {"type": "NUMBER"},
                "monthly_cashflow": {"type": "NUMBER"},
                "horizon_months": {"type": "INTEGER"},
                "discount_rate_annual_pct": {"type": "NUMBER"},
                "debt_amount": {"type": "NUMBER"},
                "debt_apr_pct": {"type": "NUMBER"},
                "expected_investment_return_annual_pct": {"type": "NUMBER"},
                "monthly_expenses": {"type": "NUMBER"},
                "current_emergency_fund": {"type": "NUMBER"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="interact_with_screen",
        description="Mueve el cursor propio visual de JARVIS a cualquier elemento visible en la pantalla actual (botón, campo, gráfico, enlace, opción) para seleccionarlo, hacer clic o escribir.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING", "description": "Qué deseas lograr en pantalla."},
                "target_description": {"type": "STRING", "description": "Descripción visual exacta del elemento a seleccionar o clicar."},
                "action": {"type": "STRING", "enum": ["click", "double_click", "right_click", "type_text", "scroll", "hotkey"]},
                "text_to_type": {"type": "STRING"},
                "replace_text": {"type": "BOOLEAN"},
                "press_enter": {"type": "BOOLEAN"},
                "hotkey": {"type": "STRING"},
            },
            "required": ["target_description"],
        },
    ),
    types.FunctionDeclaration(
        name="switch_trading_chart",
        description="Cambia el gráfico activo de TradingView, Binance u otra plataforma financiera a otra empresa, acción o cripto (ej. Tesla, Apple, Nvidia, BTC, Oro) usando el cursor propio.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING", "description": "Empresa o ticker destino, ej. 'Tesla', 'NVDA', 'AAPL', 'BTC', 'Oro'."},
                "platform_hint": {"type": "STRING"},
            },
            "required": ["symbol"],
        },
    ),
    types.FunctionDeclaration(
        name="control_chrome_tabs",
        description="Cambia a otra pestaña de Google Chrome ('goto', 'next', 'prev', 'index') o abre/cierra/refresca pestañas ('new', 'close', 'refresh').",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["goto", "next", "prev", "new", "close", "refresh", "index"]},
                "tab_hint": {"type": "STRING", "description": "Nombre o sitio de la pestaña cuando action='goto', ej. 'TradingView', 'Binance', 'YouTube'."},
                "tab_index": {"type": "INTEGER"},
                "url": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="simulate_future_scenarios",
        description="Predice escenarios futuros ('¿Qué podría pasar?') mediante Monte Carlo y análisis cuantitativo: Alcista P80, Base P50, Bajista P20/VaR95, probabilidad de ganancia, plan si-entonces y decisión autónoma propia.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING"},
                "horizon_days": {"type": "INTEGER"},
                "capital_usd": {"type": "NUMBER"},
                "auto_execute_paper": {"type": "BOOLEAN"},
            },
            "required": ["symbol"],
        },
    ),
]


class LiveVoiceBridge:
    """
    Full-duplex audio + continuous live screen vision bridge connecting `sounddevice` + `mss` + Gemini 3.8 Live / Extended Thinking,
    plus local SAPI TTS fallback for offline responses.
    """

    def __init__(
        self,
        runtime: JarvisRuntime,
        model: str = "gemini-3.8-live-extended-thinking",
        thinking_level: str = "low",
    ) -> None:
        self.runtime = runtime
        self.model = model
        self.thinking_level = thinking_level
        self.running = False
        self._buf_lock = threading.Lock()
        self._audio_buf = bytearray()
        self._prebuffering = True
        self._prebuffer_bytes = 7680  # 160 ms jitter buffer @ 24 kHz 16-bit mono
        self._resume_handle: str | None = None
        self._session: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_lock: asyncio.Lock | None = None
        self._greeted = False
        self._http = httpx.Client(timeout=10.0)

    def start(self) -> None:
        if self.running or sd is None:
            return
        self.running = True
        self.runtime.logger.info("Iniciando LiveVoiceBridge full-duplex con visión continua", extra={"extra_data": {"model": self.model}})
        self.runtime.audit.record(
            AuditEvent(
                category="voice",
                action="live_voice_started",
                risk_level=RiskLevel.R0,
                decision="started",
                details={"model": self.model, "continuous_vision": self.runtime.capture.screen_enabled},
            )
        )
        threading.Thread(target=self._speaker_worker, daemon=True).start()
        if self.runtime.secrets.get_secret("GEMINI_API_KEY") and not self.runtime.router.offline_only:
            threading.Thread(target=self._run_asyncio_loop, daemon=True).start()
        else:
            name_mems = self.runtime.store.query_memory("user_name", limit=1)
            uname = name_mems[0].content if name_mems else ""
            greet = f"JARVIS en línea en modo local, {uname}." if uname else "JARVIS en línea en modo local."
            self.speak_local_fallback(greet)

    def stop(self) -> None:
        self.running = False
        self.interrupt_audio()
        try:
            self._http.close()
        except Exception:
            pass

    def enqueue_pcm(self, data: bytes) -> None:
        if not data or self.runtime.voice.gate.muted:
            return
        with self._buf_lock:
            self._audio_buf.extend(data)
            if len(self._audio_buf) >= self._prebuffer_bytes:
                self._prebuffering = False
                self.runtime.voice.gate.is_speaking = True
                self.runtime.voice.gate.last_tts_ts = time.monotonic()

    def flush_turn_audio(self) -> None:
        with self._buf_lock:
            if len(self._audio_buf) > 0:
                self._prebuffering = False
                self.runtime.voice.gate.is_speaking = True
                self.runtime.voice.gate.last_tts_ts = time.monotonic()

    def pull_playback_frame(self, num_bytes: int) -> bytes:
        if num_bytes <= 0:
            return b""
        if self.runtime.voice.gate.muted:
            with self._buf_lock:
                self._audio_buf.clear()
                self._prebuffering = True
            self.runtime.voice.gate.is_speaking = False
            return b"\x00" * num_bytes

        with self._buf_lock:
            if not self._prebuffering and len(self._audio_buf) > 0:
                take = min(num_bytes, len(self._audio_buf))
                chunk = bytes(self._audio_buf[:take])
                del self._audio_buf[:take]
                self.runtime.voice.gate.is_speaking = True
                self.runtime.voice.gate.last_tts_ts = time.monotonic()
                if take < num_bytes:
                    self._prebuffering = True
                    return chunk + (b"\x00" * (num_bytes - take))
                return chunk

            if (time.monotonic() - float(self.runtime.voice.gate.last_tts_ts or 0.0)) > 0.25:
                self.runtime.voice.gate.is_speaking = False
            return b"\x00" * num_bytes

    def interrupt_audio(self) -> None:
        with self._buf_lock:
            self._audio_buf.clear()
            self._prebuffering = True
        self.runtime.voice.gate.is_speaking = False

    def speak_local_fallback(self, text: str) -> None:
        clean = (text or "").strip()[:320]
        if not clean or os.name != "nt" or self.runtime.voice.gate.muted:
            return

        def _speak() -> None:
            safe = clean.replace("'", " ")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                f"$s.Speak('{safe}')"
            )
            try:
                self.runtime.voice.gate.is_speaking = True
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps],
                    capture_output=True,
                    timeout=18,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                pass
            finally:
                self.runtime.voice.gate.is_speaking = False
                self.runtime.voice.gate.last_tts_ts = time.monotonic()

        threading.Thread(target=_speak, daemon=True).start()

    def say_text(self, text: str) -> None:
        if not text.strip() or self.runtime.voice.gate.muted:
            return
        if self._session is not None and self._loop is not None and self._loop.is_running():
            async def _push() -> None:
                if self._session and self._send_lock:
                    async with self._send_lock:
                        await self._session.send_realtime_input(
                            text=f"[RESPUESTA DEL SISTEMA PARA LEER BREVE]: {text[:240]}"
                        )

            try:
                asyncio.run_coroutine_threadsafe(_push(), self._loop)
                return
            except Exception:
                pass
        self.speak_local_fallback(text)

    def _speaker_worker(self) -> None:
        def out_cb(outdata: Any, frames: int, _tinfo: Any, _status: Any) -> None:
            outdata[:] = self.pull_playback_frame(frames * 2)

        while self.running:
            try:
                with sd.RawOutputStream(
                    samplerate=24000,
                    channels=1,
                    dtype="int16",
                    blocksize=960,
                    latency="high",
                    callback=out_cb,
                ):
                    while self.running:
                        time.sleep(0.15)
            except Exception:
                self.runtime.voice.gate.is_speaking = False
                time.sleep(0.4)

    def _run_asyncio_loop(self) -> None:
        asyncio.run(self._live_forever())

    async def _live_forever(self) -> None:
        api_key = self.runtime.secrets.get_secret("GEMINI_API_KEY") or ""
        if not api_key:
            return
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        self._loop = asyncio.get_running_loop()

        while self.running:
            try:
                name_mems = self.runtime.store.query_memory("user_name", limit=1)
                uname = name_mems[0].content if name_mems else ""
                sys_txt = VOICE_SYSTEM_INSTRUCTION + (f"\nNombre del usuario: {uname}." if uname else "")
                cfg_kwargs: dict[str, Any] = {
                    "response_modalities": [types.Modality.AUDIO],
                    "speech_config": types.SpeechConfig(
                        language_code="es-US",
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Orus")
                        ),
                    ),
                    "realtime_input_config": types.RealtimeInputConfig(
                        automatic_activity_detection=types.AutomaticActivityDetection(
                            start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_LOW,
                            end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                            prefix_padding_ms=220,
                            silence_duration_ms=550,
                        )
                    ),
                    "system_instruction": types.Content(parts=[types.Part(text=sys_txt)]),
                    "tools": [types.Tool(function_declarations=VOICE_TOOLS)],
                    "context_window_compression": types.ContextWindowCompressionConfig(
                        sliding_window=types.SlidingWindow()
                    ),
                    "session_resumption": types.SessionResumptionConfig(handle=self._resume_handle),
                    "input_audio_transcription": types.AudioTranscriptionConfig(),
                    "output_audio_transcription": types.AudioTranscriptionConfig(),
                }
                if "extended-thinking" in self.model:
                    cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=self.thinking_level)
                cfg = types.LiveConnectConfig(**cfg_kwargs)

                async with client.aio.live.connect(model=self.model, config=cfg) as session:
                    send_lock = asyncio.Lock()
                    self._session = session
                    self._send_lock = send_lock
                    self.runtime.logger.info("Sesión de voz y visión continua Gemini 3.8 Live conectada")

                    if not self._greeted:
                        self._greeted = True
                        who = f"a {uname}" if uname else "al usuario"
                        async with send_lock:
                            await session.send_realtime_input(
                                text=(
                                    f"[SISTEMA]: Ya tienes visión continua en vivo de toda su pantalla y Chrome, "
                                    f"perfiles de navegador listos y análisis experto de trading activado. "
                                    f"Saluda {who} en una frase natural confirmando que ya ves su monitor y estás listo."
                                )
                            )

                    mic_task = asyncio.create_task(self._stream_mic(session, send_lock))
                    vid_task = asyncio.create_task(self._stream_screen(session, send_lock))
                    recv_task = asyncio.create_task(self._receive_loop(session, send_lock))
                    done, pending = await asyncio.wait(
                        [mic_task, vid_task, recv_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
            except Exception as exc:
                self.runtime.logger.warning(f"Reintento en LiveVoiceBridge: {type(exc).__name__}")
                self._session = None
                if self.running:
                    await asyncio.sleep(1.2)

    async def _stream_mic(self, session: Any, send_lock: asyncio.Lock) -> None:
        loop = asyncio.get_running_loop()
        audio_in_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=28)
        silent_frame = b"\x00" * (1600 * 2)

        def _enqueue(frame: bytes) -> None:
            if audio_in_q.full():
                try:
                    audio_in_q.get_nowait()
                except Exception:
                    pass
            try:
                audio_in_q.put_nowait(frame)
            except Exception:
                pass

        def mic_cb(indata: Any, _frames: int, _tinfo: Any, _status: Any) -> None:
            if not self.running:
                return
            raw = bytes(indata)
            if self.runtime.voice.listen_mode == "push_to_talk" and not self.runtime.voice.push_to_talk_active:
                loop.call_soon_threadsafe(_enqueue, silent_frame)
                return
            filtered, speech, barge_in = self.runtime.voice.gate.process_frame(raw)
            if barge_in:
                self.interrupt_audio()
            out_chunk = filtered if speech else silent_frame
            loop.call_soon_threadsafe(_enqueue, out_chunk)

        with sd.RawInputStream(
            samplerate=16000,
            blocksize=1600,
            dtype="int16",
            channels=1,
            latency="high",
            callback=mic_cb,
        ):
            while self.running:
                chunk = await audio_in_q.get()
                async with send_lock:
                    await session.send_realtime_input(
                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                    )

    async def _stream_screen(self, session: Any, send_lock: asyncio.Lock) -> None:
        """Streams desktop vision frames only when screen changes (or periodically every 12s) and JARVIS is not speaking."""
        last_video_sent_ts = 0.0
        while self.running:
            await asyncio.sleep(2.4)
            if not self.runtime.capture.screen_enabled:
                continue
            now = time.monotonic()
            if self.runtime.voice.gate.is_speaking or (now - float(self.runtime.voice.gate.last_tts_ts or 0.0)) < 0.6:
                continue
            if (now - float(self.runtime.voice.gate.last_user_ts or 0.0)) < 0.8:
                continue
            cap = await asyncio.to_thread(self.runtime.capture.capture_stream_jpeg, 1024, 576, 68)
            jpeg = cap.get("jpeg_bytes")
            if cap.get("ok") and isinstance(jpeg, bytes) and len(jpeg) > 400:
                if cap.get("screen_changed") or (now - last_video_sent_ts) >= 12.0:
                    async with send_lock:
                        await session.send_realtime_input(
                            video=types.Blob(data=jpeg, mime_type="image/jpeg")
                        )
                    last_video_sent_ts = time.monotonic()

    def _inspect_live_screen_hd(self, question: str) -> dict[str, Any]:
        cap = self.runtime.capture.capture_screen()
        if not cap.get("ok"):
            return {"ok": False, "error": cap.get("reason", "No se pudo capturar pantalla")}
        jpeg = cap.get("jpeg_bytes")
        api_key = self.runtime.secrets.get_secret("GEMINI_API_KEY") or ""
        info: dict[str, Any] = {
            "ok": True,
            "window_title": cap.get("window_title", ""),
            "resolution": f"{cap.get('width')}x{cap.get('height')}",
        }
        if isinstance(jpeg, bytes) and api_key:
            try:
                b64 = base64.b64encode(jpeg).decode("ascii")
                r = self._http.post(
                    "https://generativelanguage.googleapis.com/v1/interactions",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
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
                                            f"Ventana activa: '{info['window_title']}' ({info['resolution']}). "
                                            f"Lee con exactitud los precios, velas, indicadores, gráficas o pestañas visibles. "
                                            f"Pregunta del usuario: {question}"
                                        ),
                                    },
                                ],
                            }
                        ],
                    },
                )
                if r.status_code == 200:
                    txt = ""
                    for s in r.json().get("steps") or []:
                        if s.get("type") == "model_output":
                            for c in s.get("content") or []:
                                if c.get("type") == "text":
                                    txt += c.get("text", "")
                    info["visual_analysis"] = txt.strip()
            except Exception as exc:
                info["vision_note"] = type(exc).__name__
        return info

    async def _handle_tool_call(self, session: Any, send_lock: asyncio.Lock, call: Any) -> None:
        args = dict(call.args) if call.args else {}
        if call.name == "execute_jarvis_mission":
            instruction = str(args.get("instruction") or "")
            task = await asyncio.to_thread(
                self.runtime.orchestrator.run_mission,
                UserRequest(text=instruction, source="voice", mode=self.runtime.session.mode),
            )
            res: dict[str, Any] = {
                "task_id": task.task_id,
                "status": task.status.value,
                "response": task.response_text,
                "evidence": task.evidence,
                "pending_approval": task.pending_approval.approval_id if task.pending_approval else None,
            }
        elif call.name == "inspect_live_screen_detail":
            res = await asyncio.to_thread(self._inspect_live_screen_hd, str(args.get("question") or ""))
        elif call.name == "open_chrome_profile_url":
            tool_res, _status, _apr = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id="voice_chrome",
                step_id="s_open",
                correlation_id="voice",
                tool_name="open_browser_url",
                arguments={
                    "url": str(args.get("url_or_site") or "https://www.google.com"),
                    "profile_hint": str(args.get("profile_hint") or ""),
                },
                mode=OperatingMode.OPERATOR,
            )
            res = {"ok": tool_res.ok, "output": tool_res.output, "verified": tool_res.verified}
        elif call.name == "analyze_trading_market":
            res = await asyncio.to_thread(
                fetch_market_analysis,
                str(args.get("symbol") or "BTC-USD"),
                str(args.get("interval") or "1d"),
            )
        elif call.name == "calculate_trading_risk":
            try:
                res = await asyncio.to_thread(
                    calculate_position_risk,
                    float(args.get("capital") or 0),
                    float(args.get("risk_percent") or 1.0),
                    float(args.get("entry_price") or 0),
                    float(args.get("stop_loss") or 0),
                    float(args.get("take_profit") or 0.0),
                )
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
        elif call.name == "run_trading_backtest":
            def _bt() -> dict[str, Any]:
                sym = str(args.get("symbol") or "BTC-USD")
                mkt = fetch_market_analysis(sym, str(args.get("interval") or "1d"), "6mo")
                if not mkt.get("ok"):
                    return mkt
                out_bt = run_strategy_backtest(mkt["closes"])
                out_bt["symbol"] = mkt["symbol"]
                return out_bt

            res = await asyncio.to_thread(_bt)
        elif call.name == "paper_trade_action":
            pt_res, _, _ = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id="voice_paper",
                step_id="s_pt",
                correlation_id="voice",
                tool_name="paper_trade_simulator",
                arguments=args,
                mode=OperatingMode.OPERATOR,
            )
            res = {"ok": pt_res.ok, "output": pt_res.output}
        elif call.name == "analyze_web_page_dom":
            wb_res, _, _ = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id="voice_web",
                step_id="s_wb",
                correlation_id="voice",
                tool_name="analyze_web_page",
                arguments={"url": str(args.get("url") or "https://example.com")},
                mode=OperatingMode.OPERATOR,
            )
            res = {"ok": wb_res.ok, "output": wb_res.output}
        elif call.name == "evaluate_investment_decision":
            dec_res, _, _ = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id="voice_fin_decision",
                step_id="s_dec",
                correlation_id="voice",
                tool_name="evaluate_investment_decision",
                arguments=args,
                mode=OperatingMode.OPERATOR,
            )
            res = dec_res.output if isinstance(dec_res.output, dict) else {"ok": dec_res.ok, "output": dec_res.output}
        elif call.name == "scan_market_opportunities":
            sc_res, _, _ = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id="voice_fin_scan",
                step_id="s_scan",
                correlation_id="voice",
                tool_name="scan_market_opportunities",
                arguments=args,
                mode=OperatingMode.OPERATOR,
            )
            res = sc_res.output if isinstance(sc_res.output, dict) else {"ok": sc_res.ok, "output": sc_res.output}
        elif call.name == "evaluate_financial_scenario":
            fin_res, _, _ = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id="voice_fin_scenario",
                step_id="s_fin",
                correlation_id="voice",
                tool_name="evaluate_financial_scenario",
                arguments=args,
                mode=OperatingMode.OPERATOR,
            )
            res = fin_res.output if isinstance(fin_res.output, dict) else {"ok": fin_res.ok, "output": fin_res.output}
        elif call.name in ("interact_with_screen", "switch_trading_chart", "control_chrome_tabs", "simulate_future_scenarios"):
            vis_res, _, _ = await asyncio.to_thread(
                self.runtime.executor.execute_step,
                task_id=f"voice_{call.name}",
                step_id="s_v",
                correlation_id="voice",
                tool_name=call.name,
                arguments=args,
                mode=OperatingMode.OPERATOR,
            )
            res = vis_res.output if isinstance(vis_res.output, dict) else {
                "ok": vis_res.ok,
                "output": vis_res.output,
                "error": vis_res.error.message if vis_res.error else "",
            }
        else:
            res = {"error": f"Herramienta no reconocida: {call.name}"}

        try:
            async with send_lock:
                await session.send_tool_response(
                    function_responses=[types.FunctionResponse(id=call.id, name=call.name, response={"result": res})]
                )
        except Exception:
            pass

    async def _receive_loop(self, session: Any, send_lock: asyncio.Lock) -> None:
        in_buf: list[str] = []
        out_buf: list[str] = []

        while self.running:
            got_message = False
            async for msg in session.receive():
                got_message = True
                if not self.running:
                    return

                ist = getattr(msg, "interaction_status", None)
                if ist is not None:
                    ist_u = str(ist).upper()
                    if ist_u.endswith("IN_PROGRESS"):
                        self.runtime.event_bus.publish("agent.thinking", {"active": True})
                    elif ist_u.endswith("IDLE"):
                        self.runtime.event_bus.publish("agent.thinking", {"active": False})
                        self.runtime.event_bus.publish("agent.cursor", {"state": "idle"})

                sru = getattr(msg, "session_resumption_update", None)
                if sru and getattr(sru, "new_handle", None):
                    self._resume_handle = sru.new_handle

                sc = msg.server_content
                if sc:
                    if sc.interrupted is True:
                        self.interrupt_audio()
                        out_buf.clear()

                    if sc.model_turn and sc.model_turn.parts:
                        for part in sc.model_turn.parts:
                            if part.inline_data and part.inline_data.data:
                                self.enqueue_pcm(part.inline_data.data)

                    if sc.input_transcription and sc.input_transcription.text:
                        in_buf.append(sc.input_transcription.text)

                    if sc.output_transcription and sc.output_transcription.text:
                        out_buf.append(sc.output_transcription.text)

                    if sc.turn_complete:
                        self.flush_turn_audio()
                        u_txt = "".join(in_buf).strip()
                        j_txt = "".join(out_buf).strip()
                        if u_txt:
                            self.runtime.event_bus.publish("voice.transcript", {"speaker": "Tú", "text": u_txt})
                        if j_txt:
                            self.runtime.event_bus.publish("voice.transcript", {"speaker": "JARVIS", "text": j_txt})
                        in_buf.clear()
                        out_buf.clear()

                if msg.tool_call and msg.tool_call.function_calls:
                    for fc in msg.tool_call.function_calls:
                        asyncio.create_task(self._handle_tool_call(session, send_lock, fc))

            if not got_message:
                break
