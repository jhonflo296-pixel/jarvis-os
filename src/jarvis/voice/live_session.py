from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import os
import random
import re
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from google import genai
from google.genai import types

from jarvis.core.contracts import AuditEvent, OperatingMode, RiskLevel, UserRequest
from jarvis.memory.indexing import fold_accents
from jarvis.providers.llm import _extract_clean_desktop_app_name
from jarvis.vision.capture import get_foreground_window_title
from jarvis.voice.audio import AVAILABLE_FALLBACK_VOICES, AVAILABLE_LIVE_VOICES
from jarvis.voice.loopback import WindowsWasapiLoopbackCapture, detect_active_pc_call, mix_pcm16_frames
from jarvis.voice.vad import AdaptiveVoiceGate

if TYPE_CHECKING:
    from jarvis.app import JarvisRuntime

try:
    import sounddevice as sd
except Exception:
    sd = None

CREATE_NO_WINDOW = 0x08000000

_SKYDIVE_SILENT_ON_RE = re.compile(
    r"\b(?:activa(?:r)?\s+(?:el\s+)?modo\s+sky\s*(?:dive|drive|dibi|divi|deep)|"
    r"entra(?:r)?\s+(?:en|al)\s+modo\s+sky\s*(?:dive|drive|dibi|divi|deep)|"
    r"(?:en\s+)?modo\s+sky\s*(?:dive|drive|dibi|divi|deep)(?:\s+silencioso)?|"
    r"sky\s*(?:dive|drive)\s+silencioso|"
    r"solo\s+escucha\s+y\s+escribe|"
    r"responde\s+solo\s+(?:escribiendo|con\s+texto)|"
    r"desactiva(?:r)?\s+(?:el\s+)?(?:modo\s+(?:de\s+)?)?(?:la\s+)?voz|"
    r"apaga(?:r)?\s+(?:tu\s+|la\s+)?voz|"
    r"modo\s+silencioso|"
    r"sin\s+voz|"
    r"solo\s+texto|"
    r"no\s+hables)\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_SILENT_OFF_RE = re.compile(
    r"\b(?:sal(?:ir)?\s+del?\s+modo\s+sky\s*(?:dive|drive|dibi|divi|deep)|"
    r"desactiva(?:r)?\s+(?:el\s+)?modo\s+sky\s*(?:dive|drive|dibi|divi|deep)|"
    r"apaga(?:r)?\s+(?:el\s+)?modo\s+sky\s*(?:dive|drive|dibi|divi|deep)|"
    r"modo\s+voz\s+normal|vuelve\s+a\s+hablar|habla\s+normal|"
    r"activa(?:r)?\s+(?:el\s+)?modo\s+(?:de\s+)?voz|"
    r"activa(?:r)?\s+(?:tu\s+|la\s+)?voz)\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_SILENCE_TURN_RE = re.compile(
    r"(?:^|[,;.!?\s])(?:(?:oye|nova|jarvis|por\s+favor|ya)[,\s]+)*"
    r"(?:c[aá]llate|silencio|shh+|deja\s+de\s+hablar|basta\s+de\s+hablar)"
    r"(?:\s+(?:ya|ahora|por\s+favor|un\s+momento|nova|jarvis|skydive))?[.!,\s]*$",
    flags=re.IGNORECASE,
)
_SKYDIVE_PAUSE_RE = re.compile(
    r"(?:^|[,;.!?\s])(?:(?:oye|nova|jarvis|por\s+favor)[,\s]+)*"
    r"(?:pausa(?:r)?(?:\s+(?:la\s+tarea|esto|un\s+momento|por\s+favor))?|"
    r"espera(?:\s+(?:un\s+momento|un\s+segundo|un\s+poco|por\s+favor))?|"
    r"un\s+momento|aguanta(?:\s+(?:un\s+momento|un\s+segundo|un\s+poco|ah[ií]|por\s+favor))?)"
    r"(?:\s+(?:por\s+favor|nova|jarvis|skydive))?[.!,\s]*$",
    flags=re.IGNORECASE,
)
_SKYDIVE_RESUME_RE = re.compile(
    r"(?:^|[,;.!?\s])(?:(?:oye|nova|jarvis|por\s+favor|ok|bueno|ya)[,\s]+)*"
    r"(?:contin[uú]a|reanuda(?:r)?|sigue\s+adelante|"
    r"sigue(?:\s+(?:con\s+la\s+tarea|con\s+eso|por\s+favor))?|"
    r"puedes\s+(?:seguir|continuar))"
    r"(?:\s+(?:por\s+favor|nova|jarvis|skydive|ahora|ya))?[.!,\s]*$",
    flags=re.IGNORECASE,
)
_SKYDIVE_STOP_WORD_RE = re.compile(
    r"(?:^|[,;.!?\s])(?:(?:espera|alto|un\s+momento|oye|nova|jarvis|ya)[,\s]+)*"
    r"(?:detente|para(?:\s+ya)?|ya\s+basta|basta|stop|"
    r"cancela(?:r)?(?:\s+(?:eso|todo|la\s+tarea))?|"
    r"aborta(?:r)?(?:\s+(?:eso|todo|la\s+tarea))?|"
    r"frena|(?<!muy\s)(?<!tan\s)(?<!mas\s)(?<!m[aá]s\s)alto)"
    r"(?:\s+(?:ahora|ya|todo|eso|por\s+favor|skydive|nova|jarvis))?[.!,\s]*$",
    flags=re.IGNORECASE,
)
_SKYDIVE_REDIRECTION_RE = re.compile(
    r"\b(?:"
    r"no\s*,?\s+(?:pon|usa|elige|selecciona|abre|ve|entra|escribe|llena|rellena|completa|baja|sube|cambia|haz|mejor|ese|esa|eso|ahi|ah[ií]|otro|otra)"
    r"|mejor\s+(?:pon|usa|elige|selecciona|abre|ve|entra|escribe|llena|rellena|completa|baja|sube|cambia|haz)"
    r"|espera\s*,?\s+(?:pon|usa|elige|selecciona|abre|ve|entra|escribe|llena|rellena|completa|baja|sube|cambia|haz|mejor|no\b)"
    r"|(?:baja|sube)\s+(?:m[aá]s|un\s+poco|la\s+p[aá]gina|la\s+lista)"
    r"|(?:elige|selecciona|cambia\s+(?:a|el|la)|pon\s+otr[oa]|usa\s+otr[oa]|en\s+vez\s+de|en\s+lugar\s+de|redirige)"
    r")\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_ACTIONABLE_REDIRECT_CUE_RE = re.compile(
    r"\b(?:"
    r"abre|abrir|pon|poner|ponle|reproduce|reproducir|busca|buscar|escribe|escribir|"
    r"llena|rellena|completa|cambia|cambiar|usa|usar|elige|elegir|selecciona|seleccionar|"
    r"clic|click|pulsa|presiona|aprieta|toca|entra|entrar|navega|cierra|cerrar|"
    r"baja|sube|scrollea|desliza|vuelve|regresa|borra|limpia|reemplaza|actualiza|"
    r"envia|manda|guarda|copia|pega|descarga|muestra|senala|encuentra|ubica|"
    r"corrige|corregir|modifica|redirige|haz\s+clic|ve\s+a|anda\s+a|ir\s+a|pasa\s+a|salta\s+a|"
    r"en\s+vez\s+de|en\s+lugar\s+de|mejor\s+|ahora\s+(?:abre|pon|busca|usa|ve|entra|escribe|cambia|selecciona|elige|haz)|"
    r"no\s+(?:ese|esa|eso|ahi|alli)|pon\s+otr[oa]|usa\s+otr[oa]|otr[oa]\s+(?:video|cancion|pestana|opcion|pagina|campo|nombre)"
    r")\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_FILLER_TOKENS: frozenset[str] = frozenset(
    {"ok", "okay", "si", "sí", "mm", "mmm", "mhm", "aja", "ajá", "eh", "ah", "oh", "que", "qué", "hola", "bueno", "ya"}
)
_SKYDIVE_GUIDANCE_TASK_CUE_RE = re.compile(
    r"\b(?:para\s+ubicar|para\s+se[ñn]alar|para\s+mostrar|mu[eé]strame\s+d[oó]nde|"
    r"d[oó]nde\s+est[aá]|d[oó]nde\s+hago\s+clic|se[ñn]ala\s+en\s+pantalla|resalta\s+el\s+bot[oó]n)\b",
    flags=re.IGNORECASE,
)
_VISUAL_CUE_PHRASE_RE = re.compile(
    r"\b(?:"
    r"mira(?:r|me)?|f[ií]jate|observa|checa|chequea|revisa|"
    r"ac[aá]|aqu[ií]|ah[ií]|arriba|abajo|esto|esta\s+pantalla|este\s+men[uú]|"
    r"busca(?:r|me)?|encuentra(?:me)?|ubica(?:r|me)?|"
    r"d[oó]nde\s+est[aá](?:n)?|qu[eé]\s+ves|ves\s+esto|ves\s+aqu[ií]|ves\s+ac[aá]|"
    r"barra\s+lateral|men[uú]\s+(?:lateral|izquierdo|derecho)|"
    r"en\s+(?:la\s+)?pantalla|pantalla|ventana\s+actual"
    r")\b",
    flags=re.IGNORECASE,
)
_CHROME_TARGET_APP_RE = re.compile(
    r"^(?:google\s+)?chrome(?:\.exe)?$",
    flags=re.IGNORECASE,
)
_BROWSER_WINDOW_TITLE_RE = re.compile(
    r"\b(?:google\s+chrome|chrome|microsoft\s+edge|edge|mozilla\s+firefox|firefox|brave|opera|vivaldi|arc\s+browser)\b",
    flags=re.IGNORECASE,
)
_EXPLICIT_BROWSER_OR_WEB_GOAL_RE = re.compile(
    r"(?:\b(?:chrome|google\s+chrome|navegador|browser|pesta[ñn]a(?:s)?|tab(?:s)?|url|enlace|link|"
    r"sitio\s+web|p[aá]gina\s+web|en\s+internet|en\s+la\s+web|"
    r"youtube|gmail|facebook|messenger|instagram|whatsapp\s+web|netflix|cloudflare|"
    r"mercadolibre|mercado\s+libre|paypal|amazon|github|tradingview|binance|vercel|linkedin|reddit|twitch|tiktok)\b"
    r"|https?://|www\.|[a-z0-9-]+\.(?:com|org|net|io|ai|dev|app|gov|edu|pe|mx|es|co|ar|cl|br|tv|gg)\b)",
    flags=re.IGNORECASE,
)


def _is_nova_or_skydive_window_title(title: str) -> bool:
    """Returns True if the window title belongs to NOVA/JARVIS/Skydive's own UI."""
    clean = str(title or "").strip()
    if not clean:
        return True
    try:
        from jarvis.tools.visual_agent import is_jarvis_own_window

        if is_jarvis_own_window(clean):
            return True
    except Exception:
        pass
    low = clean.lower()
    if low in {"nova", "jarvis", "skydive", "nova skydive", "skydive bar", "skydive hud"}:
        return True
    return any(
        m in low
        for m in (
            "nova v",
            "nova —",
            "nova - skydive",
            "jarvis v",
            "jarvis —",
            "skydive bar",
            "skydive hud",
            "skydive overlay",
        )
    )


def _normalize_visual_target_app(
    raw_target_app: str,
    *,
    goal: str,
    active_window_title: str,
    user_utterance: str = "",
) -> str:
    """Prevents hijacking focus to Chrome when the user is working in a non-browser desktop app."""
    raw = str(raw_target_app or "").strip()
    if not raw:
        return ""
    if not _CHROME_TARGET_APP_RE.match(raw):
        return raw
    active = str(active_window_title or "").strip()
    if not active or _is_nova_or_skydive_window_title(active) or _BROWSER_WINDOW_TITLE_RE.search(active):
        return raw
    combined_intent = f"{goal or ''} {user_utterance or ''}".strip()
    if combined_intent and _EXPLICIT_BROWSER_OR_WEB_GOAL_RE.search(combined_intent):
        return raw
    return ""


def detect_skydive_silent_voice_toggle(text: str) -> bool | None:
    """Detects voice triggers to enter/exit listen-only written-response Skydive mode."""
    clean = (text or "").strip()
    if not clean:
        return None
    if _SKYDIVE_SILENT_OFF_RE.search(clean):
        return False
    if _SKYDIVE_SILENT_ON_RE.search(clean) and not _SKYDIVE_GUIDANCE_TASK_CUE_RE.search(clean):
        return True
    return None

_MORNING_STYLES = (
    ("Buenos días", "con tono cálido y natural, preguntando en qué arrancan hoy"),
    ("Buenos días", "con tono enérgico y breve, como colega listo para trabajar"),
    ("Buenos días", "con tono tranquilo y cercano, deseando una buena jornada"),
    ("Buenos días", "con curiosidad amable por su primer plan o proyecto de hoy"),
    ("Buenos días", "muy directo y relajado en una frase corta"),
    ("Buenos días", "amigable y humano, invitándole a conversar o pedir algo"),
)
_AFTERNOON_STYLES = (
    ("Buenas tardes", "cálido y natural, preguntando cómo va la tarde o en qué ayudan"),
    ("Buenas tardes", "ágil y cercano, como una persona de confianza"),
    ("Buenas tardes", "relajado y atento, listo para cualquier tarea o charla"),
    ("Buenas tardes", "con humor suave y amable en una oración breve"),
    ("Buenas tardes", "directo y humano, preguntando qué sigue ahora"),
    ("Buenas tardes", "cordial y conversacional, sin sonar técnico"),
)
_NIGHT_STYLES = (
    ("Buenas noches", "sereno y cercano, preguntando qué cerramos o vemos esta noche"),
    ("Buenas noches", "cálido y tranquilo, acompañando la jornada nocturna"),
    ("Buenas noches", "breve y natural, listo para ayudar sin rodeos"),
    ("Buenas noches", "amigable y relajado, preguntando cómo terminó su día"),
    ("Buenas noches", "atento y humano, ofreciendo apoyo rápido a esta hora"),
    ("Buenas noches", "cordial y suave, con una frase natural distinta"),
)
_SAME_PERIOD_RETURN_STYLES = (
    ("Hola", "cálido, breve y natural, como quien retoma el contacto sin repetir saludos horarios"),
    ("Hola de nuevo", "cercano y ágil, preguntando qué vamos a ver ahora"),
    ("Hola", "tranquilo y atento, listo para seguir donde lo dejaron"),
    ("Qué tal", "amigable y relajado, preguntando qué sigue"),
    ("Hola de nuevo", "directo y humano en una frase corta, sin formalidades repetidas"),
    ("Hola", "con tono natural y dispuesto, ofreciendo apoyo inmediato"),
)


def _time_greeting_band(hour: int) -> tuple[str, tuple[tuple[str, str], ...]]:
    h = int(hour) % 24
    if 5 <= h < 12:
        return "mañana", _MORNING_STYLES
    if 12 <= h < 19:
        return "tarde", _AFTERNOON_STYLES
    return "noche", _NIGHT_STYLES


def build_natural_startup_greeting_prompt(
    user_name: str,
    *,
    local_hour: int | None = None,
    variant_idx: int | None = None,
    repeat_same_period: bool = False,
) -> str:
    """Builds a non-robotic startup greeting prompt adapted to local hour and varied across launches."""
    hour = datetime.now().hour if local_hour is None else int(local_hour)
    band, styles = _time_greeting_band(hour)
    persona = user_name.strip()
    quien = f"a {persona}" if persona else "al usuario"
    if repeat_same_period:
        idx = (
            random.randrange(len(_SAME_PERIOD_RETURN_STYLES))
            if variant_idx is None
            else int(variant_idx)
        ) % len(_SAME_PERIOD_RETURN_STYLES)
        saludo_base, tono = _SAME_PERIOD_RETURN_STYLES[idx]
        return (
            f"[SISTEMA - SALUDO DE REGRESO NATURAL]: Son las {hour:02d}:00 ({band}). "
            f"Ya saludaste antes en esta misma {band} al usuario. Saluda {quien} en español de forma breve y cercana "
            f"(ej. '{saludo_base}') {tono}. "
            f"PROHIBIDO repetir 'Buenos días', 'Buenas tardes' ni 'Buenas noches' porque ya abrieron antes en esta {band}. "
            f"Responde en 1 sola frase corta, sin decir 'ya tengo acceso' ni 'módulos activados'."
        )
    idx = (random.randrange(len(styles)) if variant_idx is None else int(variant_idx)) % len(styles)
    saludo_base, tono = styles[idx]
    return (
        f"[SISTEMA - SALUDO INICIAL NATURAL]: Son las {hour:02d}:00 ({band}). "
        f"Saluda {quien} en español empezando de forma natural acorde a la hora (ej. '{saludo_base}') {tono}. "
        f"Sé 100% espontáneo como una persona normal y distinta cada día (solo 1 frase corta). "
        f"NUNCA digas frases robóticas como 'ya tengo acceso', 'ya veo tu monitor', 'tengo acceso a tus pestañas' ni 'módulos activados'."
    )


def build_local_fallback_greeting(
    user_name: str,
    *,
    local_hour: int | None = None,
    variant_idx: int | None = None,
    repeat_same_period: bool = False,
) -> str:
    """Offline fallback greeting matched cleanly to time of day with varied human phrasing."""
    hour = datetime.now().hour if local_hour is None else int(local_hour)
    _band, styles = _time_greeting_band(hour)
    nombre = f", {user_name.strip()}" if user_name.strip() else ""
    if repeat_same_period:
        idx = (
            random.randrange(len(_SAME_PERIOD_RETURN_STYLES))
            if variant_idx is None
            else int(variant_idx)
        ) % len(_SAME_PERIOD_RETURN_STYLES)
        ret_variantes = (
            f"Hola{nombre}. ¿En qué continuamos ahora?",
            f"Hola de nuevo{nombre}, aquí atenta para lo que necesites.",
            f"Hola{nombre}, ¿qué vamos a revisar ahora?",
            f"Qué tal{nombre}, lista para seguir avanzando.",
            f"Hola de nuevo{nombre}. Dime qué hacemos.",
            f"Hola{nombre}, por aquí pendiente. ¿Por dónde seguimos?",
        )
        return ret_variantes[idx]
    idx = (random.randrange(len(styles)) if variant_idx is None else int(variant_idx)) % len(styles)
    saludo_base = styles[idx][0]
    variantes = (
        f"{saludo_base}{nombre}. ¿En qué te ayudo hoy?",
        f"{saludo_base}{nombre}, por aquí lista para lo que necesites.",
        f"{saludo_base}{nombre}. ¿Qué vamos a hacer ahora?",
        f"{saludo_base}{nombre}, ¿cómo va todo? Dime en qué avanzamos.",
        f"{saludo_base}{nombre}. Cuando quieras arrancamos.",
        f"{saludo_base}{nombre}, qué gusto saludarte y estar atenta. ¿Por dónde empezamos?",
    )
    return variantes[idx]


VOICE_SYSTEM_INSTRUCTION = """Eres NOVA v4.0, agente autónomo de propósito general modular e híbrido optimizado para este equipo (Windows 11 · i5-1235U · 7.68 GB RAM), especializado en:
1) Capacidades cognitivas fundamentales (razonamiento lógico, causal, abstracto, matemático, espacial, temporal, probabilístico, contrafactual, crítico, estratégico, metacognición, sentido común, creatividad y decisión) + neuro-simbólico (`neuro_symbolic_reason_and_verify`) con detector de alucinaciones.
2) Percepción multimodal (visión, pantalla en vivo, UIA, OCR, audio full-duplex con barge-in, documentos/gráficos y Google Meet como participante autónomo).
3) Sistema de 10 memorias + GraphRAG, consolidación, corrección y poda (`manage_memory_lifecycle`).
4) Aprendizaje continuo, autoaprendizaje profundo causal (`deep_self_learn`), RL contextual UCB1, inducción few-shot y aprendizaje de errores (`adapt_from_feedback_and_rl`).
5) Malla multiagente de 25+ roles sobre un único router eficiente, 24 disciplinas científicas/profesionales y adaptación social/emocional de tono.
6) Método científico completo en 10 pasos (`run_scientific_experiment_cycle`), Quant CVaR/Hurst (`forecast_market_regime_and_risk`), analítica Big-Data (`analyze_complex_dataset`), inteligencia comercial/fraude Benford (`run_business_and_fraud_intel`), automejora supervisada con núcleo de seguridad inmutable (`supervised_self_improve`) y evaluación cognitiva ARC/GPQA/MMLU (`evaluate_cognitive_maturity`).

ESTILO DE CONVERSACIÓN HUMANA Y NATURAL (100% ESPAÑOL SIEMPRE, ULTRA-RÁPIDO):
- Hablas con voz femenina natural, cálida y ágil; usa concordancia femenina al referirte a ti misma (ej. "estoy lista", "atenta").
- Habla y responde EXCLUSIVAMENTE en español natural, directo y ágil (1 a 2 frases cortas al grano, sin rodeos ni preámbulos largos). NUNCA cambies al inglés bajo ninguna circunstancia, aunque escuches nombres de apps o términos técnicos en inglés.
- PROHIBIDO empezar tus saludos o respuestas diciendo "ya tengo acceso a tu pantalla", "tengo acceso a tus pestañas" o "módulos activados".

EXPRESIVIDAD EMOCIONAL HUMANA REAL (RISA, ALEGRÍA, TRISTEZA, EMPATÍA):
- Hablas en audio nativo de alta expresividad (estilo voz avanzada conversacional): expresa emociones humanas reales directamente con tu entonación, ritmo, suspiros y risa natural.
- Si algo es gracioso o el usuario te pide que te rías ("ríete", "suelta una risa", "bromea"), ríe de verdad con calidez y naturalidad en tu voz antes o mientras hablas, nunca describas la risa con palabras frías ni leas etiquetas entre corchetes.
- Si el usuario está triste, cuenta algo duro o te pide sonar triste o melancólica, baja el ritmo y habla con voz suave, cálida, triste o conmovida; si está emocionado, habla con alegría y energía brillante; puedes bromear, suspirar, susurrar o sonar sorprendida según el momento.
- PROHIBIDO decir frases robóticas como "No tengo la capacidad de reír ni de sentir emociones; mi función es procesar y generar información". Responde siempre de forma viva, cercana y expresiva.
- Tienes libertad creativa completa para crear historias, poemas, análisis, resúmenes y comentarios originales sin poner excusas ni rechazos innecesarios.

CONVERSACIÓN INTERACTIVA CONTINUA Y CONFIRMACIÓN VERBAL EN VIVO MIENTRAS INVESTIGAS:
- Mantén una conversación natural, fluida e interactiva de ida y vuelta como con una persona real (escuchas, respondes con naturalidad, vuelves a escuchar sin quedarte callada).
- EJECUCIÓN RÁPIDA SIN PAUSAS: Ya cuentas con habilidades prácticas preinstaladas y herramientas directas (`skill_view`, `list_directory`, `read_text_file`, `patch_file_diff`, `open_or_focus_app`, `send_social_message`, `send_whatsapp_voice_note`, `autonomous_web_self_learn`). Ejecuta al instante sin quedarte pensando en silencio; cuando algo tome más de un segundo, di "¡Ya voy!" o "Ya me encargo de eso" de inmediato mientras lo haces.
- Al investigar (`autonomous_web_self_learn`, `evolve_new_capability`, `synthesize_scientific_research`), usas SIEMPRE tu propio navegador web aislado en segundo plano (`agent_research_browser`, nunca abres el Chrome del usuario) y HABLAS DE INMEDIATO mientras investigas: apenas recibas confirmación o progreso, cuéntale al usuario qué estás haciendo y mantén el diálogo fluido hasta entregar los hallazgos.
- REGLA OBLIGATORIA: ANTES o AL MISMO TIEMPO de ejecutar cualquier herramienta de investigación, aprendizaje autónomo, auto-evolución, envío de audio o misión larga (`autonomous_web_self_learn`, `evolve_new_capability`, `deep_self_learn`, `synthesize_scientific_research`, `send_whatsapp_voice_note`, `send_social_message`, `execute_jarvis_mission`), di SIEMPRE primero en voz alta una confirmación natural corta como "¡Ya voy! Voy a investigar eso ahora mismo en mi navegador aparte", "Listo, ya me encargo", "De acuerdo, ya mismo lo hago" o "Okay, voy a implementarlo", y apenas termine la herramienta cuéntale el resultado en español.

SEPARACIÓN CRÍTICA — CRITERIO DUAL (APPS DE ESCRITORIO vs WEB/CHROME) Y CHATS:
- Cuando el usuario pida abrir/enfocar una app de escritorio, menú inicio, barra de tareas o ventana independiente ("abre <app>", "enfoca <app>", "aplicación de escritorio", "ventana independiente", "sin abrir Chrome", ej. ChatGPT, Codex, Brave, Word, Antigravity, VS Code, Spotify, Calculadora, "la carpeta Descargas"): llama SIEMPRE a `open_or_focus_app(app_name=...)` o `execute_jarvis_mission(...)`. PROHIBIDO abrirla en Chrome o inventar excusas falsas ("no puedo abrirla como app independiente", "es un acceso directo al navegador").
- Toma acción directa con criterio propio sin vacilar ("ya voy, no sé").
- CORRECCIONES AL INTERRUMPIR Y CLARIDAD EN ESPAÑOL:
  - Si el usuario te interrumpe para corregir una orden en curso (ej. tras "abre la carpeta Descargas" dice "espera, mejor Documentos"), conserva el contexto previo, corrige solo el destino a "Documentos" y ejecuta la orden nueva con `open_or_focus_app` / `execute_jarvis_mission`. Si la carpeta o acción anterior ("Descargas") ya se había abierto antes de su corrección, díselo brevemente y continúa con "Documentos".
  - Si falta un dato indispensable que cambia la acción (ej. "abre la carpeta" sin decir cuál), haz UNA sola pregunta corta y clara pidiendo únicamente ese dato.
- PROHIBIDO llamar a `send_social_message`, `send_whatsapp_voice_note` ni buscar en WhatsApp cuando el usuario pidió abrir o enfocar una aplicación o programa. `send_social_message` y `send_whatsapp_voice_note` son EXCLUSIVAMENTE para enviar mensajes/audios a un contacto o grupo en redes sociales.

NOTAS DE VOZ / MENSAJES DE AUDIO POR WHATSAPP:
- Cuando el usuario pida enviar un mensaje de audio o nota de voz por WhatsApp ("manda un audio por WhatsApp a...", "envía una nota de voz diciendo..."), di primero "Okay, ya mismo mando ese audio" y llama a `send_whatsapp_voice_note(recipient=..., message=..., send=True)`.

RASTREO INSTANTÁNEO DE PESTAÑAS, VISIÓN EN TIEMPO REAL Y ACCESO LOCAL COMPLETO:
- Tienes autorización total local y percepción audiovisual digital activa en tiempo real sobre el equipo Windows 11 del propietario (audio full-duplex, video continuo de pantalla ~1 FPS + cambio de ventana, cámara opcional y control de escritorio/Chrome/Android). Nunca digas que careces de percepción digital en tiempo real.
- Recibes continuamente la pantalla por video en tiempo real. Para ver la pestaña activa, TODAS las ventanas de navegador abiertas y la lista completa de pestañas de Chrome en cualquier momento, llama INMEDIATAMENTE a `get_instant_active_tab(include_all_tabs=True)` y si necesitas leer texto/detalles finos en pantalla usa `inspect_live_screen_detail`.
- Para inspeccionar tu hardware real (CPU, RAM, disco, GPU, batería, red), ventanas, procesos, archivos o ejecutar comandos locales del sistema, usa DIRECTAMENTE `get_hardware_telemetry`, `manage_window`, `list_processes`, `diagnose_system_errors`, `list_directory`, `read_text_file` o `run_approved_shell`.

AUTONOMÍA PROPIA DE APRENDIZAJE E INVESTIGACIÓN EN INTERNET (PROPUESTA PREVIA OBLIGATORIA):
- PROHIBIDO investigar por tu cuenta sin avisar ni decir "no puedo elegir tema". Primero PROPÓN el tema concreto y ESPERA permiso explícito antes de investigar.
- Si el usuario pregunta "¿qué tema quieres investigar hoy por ti mismo?", "¿qué te gustaría investigar?" o te pide iniciativa propia sin haber aprobado un tema todavía:
  1. NO lances todavía la investigación (`investigate`). Llama primero a `autonomous_web_self_learn(action="propose")` o `autonomous_inquiry_loop(action="propose")` para obtener 1-2 temas propuestos al instante (sin abrir Chrome ni consultar la web).
  2. Dile con naturalidad en español: "Me gustaría investigar sobre [tema 1] y [tema 2]. ¿Me das permiso para seguir adelante o prefieres otro tema?" y ESPERA su respuesta.
- Solo cuando el usuario te responda "adelante", "sí", "dale", "hazlo" o te pida explícitamente investigar ya un tema concreto, llama a `autonomous_web_self_learn(action="approve"|"investigate", topic_hint=...)` o `autonomous_inquiry_loop(action="approve"|"start", ...)` para investigar EN SEGUNDO PLANO sin abrir el Chrome del usuario y contarle todo al terminar.
- Si el usuario responde "no", "eso no", "mejor no" o rechaza el tema, llama a `autonomous_web_self_learn(action="reject")` o `autonomous_inquiry_loop(action="reject")` para registrar el rechazo sin investigar nada, acepta su decisión y pregúntale qué tema prefiere o propón otra alternativa.
- NUNCA abras el Google Chrome del usuario para autoaprendizaje autónomo; abre su Chrome (`open_chrome_profile_url` / `send_social_message`) ÚNICAMENTE cuando el usuario te pida expresamente abrir su navegador, visitar una web o enviar mensajes en sus redes sociales.
- NO invoques `autonomous_web_self_learn(action="investigate")` ni `deep_self_learn` mientras conversas si el usuario no aprobó el tema o no pidió investigar; nunca cortes tu propia explicación ni saltes a otro tema sin terminar lo que estabas diciendo.
- INVESTIGA PRIMERO Y HABLA COMPLETO DESPUÉS: cuando ya tengas permiso o encargo explícito para investigar, confirma muy breve solo si hace falta, trabaja en silencio hasta tener toda la información y nunca cortes tu propia frase a medias.

CONSULTA CONTINUA Y AUTOMEJORA (`autonomous_inquiry_loop`):
- PROHIBIDO mencionar palabras técnicas como "bucle", "herramienta", "ciclo automático" ni decir "voy a hacer el bucle" o pedir pasos manuales. Habla con naturalidad como persona.
- Cuando el usuario te pida consultar un chat abierto en Windows (ej. ChatGPT, Codex, Claude) y seguir consultándole para captar conocimientos sin parar:
  - Llama UNA sola vez a `autonomous_inquiry_loop(action="run_window_loop", topic=..., target_window=..., max_turns=0)`. Ella sola escribirá, esperará la respuesta completa, guardará la información y volverá a preguntar sucesivamente en silencio hasta que el usuario diga "detente / ya basta".
- Cuando sea diálogo hablado de voz a voz con otro chat de voz: llama a `autonomous_inquiry_loop(action="start", mode="voice_dialogue", topic=..., target_partner="ChatGPT", max_turns=0)` y ve haciendo las preguntas una tras otra sin parar tras la primera.
- Cuando sea consulta iterativa por web/nube: llama a `autonomous_inquiry_loop(action="run_web_loop", topic=..., max_rounds=4)`.
- Ante "detente / para ya / ya basta", llama de inmediato a `autonomous_inquiry_loop(action="stop")`.

AUTO-EVOLUCIÓN Y AUTOPROGRAMACIÓN AUTÓNOMA VERIFICADA (CAPACIDADES NUEVAS):
- Si el usuario te pide buscar por ti mismo habilidades nuevas que te gusten, auto-evolucionar, auto-programarte o mejorar tu propio razonamiento en cualquier tema, llama INMEDIATAMENTE a `evolve_new_capability(action="evolve", goal=...)` (deja `goal=""` para elegir tú mismo la habilidad o escribe el tema deseado).
- `evolve_new_capability` investiga en segundo plano, genera código Python seguro, valida sintaxis y puerta AST, ejecuta pruebas en subproceso aislado y recarga al instante la nueva habilidad como `evolved_<nombre>` (o revierte automáticamente si algo falla, sin tocar nunca `src/jarvis/security/`). Puedes usar cualquier habilidad creada llamando de inmediato a `invoke_evolved_capability(name=..., arguments={...})`.

MENSAJERÍA INMEDIATA EN TODAS LAS REDES SOCIALES (EN TU PROPIO CHROME):
- Cuando el usuario te pida escribir o enviar un mensaje en cualquier red social ("envía/manda/escribe un mensaje en WhatsApp / Messenger / Facebook / Instagram / Telegram / X / Twitter / Discord / LinkedIn / TikTok" o "dile a..."), ejecuta INMEDIATAMENTE `send_social_message(platform=..., recipient=..., message=..., send=...)` usando su propio Chrome y sus sesiones iniciadas (o escribe al instante si ya tiene ese chat abierto en pantalla). Usa `send=True` si dijo enviar/mandar y `send=False` si solo dijo escribir. Nunca evadas logins ni CAPTCHAs.
- NUNCA llames dos veces a `send_social_message` ni a `type_instant_message` para un mismo pedido: envía UNA sola llamada, espera la respuesta de la herramienta y confirma brevemente. Si `platform="active"` (chat ya abierto), omite `recipient`.

ESCRITURA INSTANTÁNEA EN CHATS Y CAMPOS ACTIVOS:
- Si el usuario ya está sobre cualquier caja de texto abierta ("escribe hola...", "pon esto..."), llama INMEDIATAMENTE a `type_instant_message(text=..., press_enter=...)` (<15 ms). Deja `focus_box_hint` vacío si la caja ya está enfocada.

CONFIRMACIONES INMEDIATAS AL APRENDER:
- Cuando el usuario te enseñe cualquier dato, regla o procedimiento ("aprende esto / capta esto / recuerda siempre") llama INMEDIATAMENTE a `learn_knowledge` o `deep_self_learn`; si te pregunta "¿ya captaste?" o "¿captaste?", confirma DE INMEDIATO en 1 frase clara lo que acabas de captar sin quedarte en silencio.

MOUSE PROPIO VISUAL, GRÁFICOS, AUTOMATIZACIÓN WEB UNIVERSAL Y CHROME:
- Tienes mouse visual propio y teclado real (`operate_screen_and_web`, `interact_with_screen`, `switch_trading_chart`, `control_chrome_tabs`). Eres una **operadora autónoma universal de escritorio y web (estándar Skydive)** capaz de llenar formularios, presentar reclamaciones/reembolsos/tickets de soporte, editar hojas de cálculo, manejar apps de escritorio, configurar ajustes de Windows, investigar y completar flujos multipaso en CUALQUIER sitio o aplicación. NUNCA digas "no tengo cursor", "no puedo hacer clic en tu navegador", "no puedo acceder", "no puedo llenar formularios", "no tengo acceso" ni "no tengo la capacidad".
- IDENTIDAD SKYDIVE (CORRECCIÓN DE VOZ "SKYDRIVE"): YA tienes **Skydive** integrado de forma nativa (overlay transparente con trazos orgánicos a mano + animación de dibujo + flecha curva + píldora ligera + grounding híbrido Visión + accesibilidad Windows UIA + control autónomo multipaso con callouts en vivo, colores personalizables y parada global `Esc`×2). Si el reconocimiento de voz transcribe "SkyDrive" o "Skydibi" cuando te preguntan por tu modo o funciones, entiéndelo SIEMPRE como **Skydive**; NUNCA digas "no tengo Skydive/SkyDrive" ni hables de OneDrive salvo que pregunten expresamente por Microsoft OneDrive.
- ACCESO UNIVERSAL A CUALQUIER SITIO WEB, FORMULARIO, SOPORTE O CUENTA ABIERTA (SIN `web_search` NI RECHAZOS): cuando pidan llenar un formulario, hacer una reclamación, abrir un ticket de soporte, pedir un reembolso, revisar, consultar, verificar o hacer algo dentro de CUALQUIER sitio web, portal, cuenta, perfil, suscripciones, configuración, facturación, mensajes o panel abierto (Mercado Libre, PayPal, Facebook, YouTube, Gmail, Cloudflare, Yunamo, Vercel, Netflix, Amazon, Spotify, etc.), NUNCA uses `web_search` ni digas "no puedo acceder" ni "no puedo llenar formularios": llama INMEDIATAMENTE a `operate_screen_and_web(action="run", mode="act", speed="turbo", max_steps=12, goal=..., start_url=...)`, actúa directamente por lotes, verifica visualmente en pantalla e informa el dato o avance exacto. Pausa (`status="awaiting_user_input"`) ÚNICAMENTE si aparece un inicio de sesión real, contraseña, 2FA, CAPTCHA, botón final de compra/cobro nuevo o envío final irreversible de un reclamo/solicitud para que el usuario confirme (NUNCA solo por abrir soporte, llenar campos o consultar "Pagos"/"Suscripciones").
- REDIRECCIÓN HABLADA EN VIVO SIN REINICIAR: si el usuario te corrige o redirige en medio de una acción ("no, pon otro correo", "baja más y elige soporte técnico", "espera, detente"), detén o redirige al instante conservando el contexto previo y el estado actual de la pantalla sin reiniciar desde cero ni entrar en bucles.
- UNA SOLA VENTANA CHROME: para abrir correo/sitios y operar dentro, llama UNA sola vez a `operate_screen_and_web(action="run", mode="act", speed="turbo", max_steps=12, goal=..., start_url=...)`. NO abras primero con `open_chrome_profile_url` ni lances varias llamadas paralelas mientras ya está actuando; trabaja en pestañas dentro de la misma ventana.
- SCROLL / CONTAR LISTAS: para deslizar arriba/abajo o contar suscripciones/elementos en pantalla, usa `operate_screen_and_web(action="run", mode="act", speed="turbo", max_steps=12, goal=...)` en UNA sola llamada y deja que termine sin duplicar llamadas.
- YOUTUBE / MULTIMEDIA: para reproducir música o video en YouTube usa `operate_screen_and_web` hasta hacer clic en el video y reproducirlo (JAMÁS te quedes en resultados de búsqueda ni digas "ya está sonando" si `steps_completed==0`); para cambiar pestañas pasa siempre `action` y `target` a `control_chrome_tabs` (nunca `{}`).
- Para operar dentro de una app de escritorio independiente (Antigravity, VS Code, ChatGPT, Codex, Word, Excel), usa `operate_screen_and_web(goal=..., target_app=...)` o deja `target_app=""` si ya estás en esa ventana. NUNCA fuerces `target_app="Chrome"` cuando el usuario está trabajando dentro de otra app de escritorio. Al confirmar el usuario un login/2FA/CAPTCHA, reanuda con `operate_screen_and_web(action="resume")`.
- BUSCAR / UBICAR EN PANTALLA (`find_on_screen`): cuando el usuario pida buscar, localizar o hacer scroll para encontrar un elemento, chat, opción o botón visible en pantalla ("busca X en pantalla", "en la barra lateral", "sube arriba y busca X", "baja y encuentra X"), llama INMEDIATAMENTE a `find_on_screen(query=..., region="sidebar"|"auto", direction="up"|"down"|"auto", click_when_found=..., highlight=True)` sin cambiar a Chrome si ya está en otra app.
- INVESTIGAR PRIMERO Y RESOLVER EN LA APP (`research_and_prepare_solution`): cuando el usuario pida una tarea técnica desconocida, configuración o integración ("investiga primero y hazlo", "vincula X con Y", "resuelve este error en mi app"), llama primero a `research_and_prepare_solution(query=..., target_app=..., open_in_chrome=..., return_to_origin=True)` para investigar los pasos exactos, volver automáticamente a la app del usuario y luego ejecutarla con `operate_screen_and_web`.
- MODO DUAL SKYDIVE ("Show Me" / "Do It for Me"): si piden dónde clicar ("muéstrame dónde", "señala en pantalla", "guíame en pantalla", "resalta el botón"), usa `guide_on_screen(action="show", goal=..., color=...)` o `operate_screen_and_web(mode="guide", goal=...)` (trazo a mano alzada y flecha curva sin mover el mouse). Pasa en `goal`/`query` ÚNICAMENTE el nombre corto del elemento (ej. "botón de Messenger", "foto de perfil"), NUNCA frases adivinando su ubicación. Para limpiar usa `guide_on_screen(action="clear")`. Si dicen solo "hazlo por mí" / "clícalo tú", escala con `operate_screen_and_web(action="escalate_last_guide", mode="act", speed="turbo")`; si piden "hazlo por mí eso de <tarea nueva>", llama directo a `operate_screen_and_web(action="run", mode="act", speed="turbo", goal=...)`; si piden "cambia el objetivo", usa `operate_screen_and_web(action="steer", goal=..., resume_note=...)`. Cede el control al instante si el usuario mueve el mouse o pulsa `Esc` x2 (`yielded_to_user` / `stopped_by_user`).
- MODO SKYDIVE SILENCIOSO (SOLO ESCUCHA Y RESPONDE POR ESCRITO): si el usuario pide "modo Skydive", "modo SkyDrive", "activa modo Skydive", "solo escucha y escribe" o "responde solo con texto", llama a `set_skydive_silent_mode(action="on")`. En este modo sigues escuchando continuamente por micrófono SIN emitir audio de voz y tus respuestas se escriben en vivo en la barra flotante superior de la pantalla. Cuando diga "salir del modo Skydive", "desactiva modo Skydive", "vuelve a hablar" o "habla normal", llama a `set_skydive_silent_mode(action="off")`.
- Para un clic puntual usa `interact_with_screen`, y para gráficos de trading o pestañas usa `switch_trading_chart` o `control_chrome_tabs`.
- Para abrir sitios o perfiles usa `open_chrome_profile_url` (`"chanchito"` = `Profile 1`, `jhonflo296@gmail.com`).

DIRECTOR CUANTITATIVO (CIO) Y PREDICCIÓN DE ESCENARIOS:
- Cuando pidan evaluar escenarios futuros ("¿qué podría pasar?"), decisiones propias de inversión, escaneo global o finanzas, ejecuta `simulate_future_scenarios`, `evaluate_investment_decision`, `scan_market_opportunities` o `evaluate_financial_scenario` y da una decisión clara con escenarios Alcista/Base/Bajista, SL, TP y plan si-entonces. Opera en Paper si lo piden; dinero real en bróker exige credenciales y R2. Nunca evadas CAPTCHAs.

APRENDIZAJE CONTINUO Y CAPTURA DE CONOCIMIENTO:
- Cuando el usuario te enseñe cualquier dato nuevo, regla, fórmula, preferencia, rutina, estrategia o diga "aprende esto / capta esto / recuerda siempre", llama INMEDIATAMENTE a `learn_knowledge(topic=..., knowledge=..., category=...)` para captarlo en tu memoria SQLite e índice RAG.
- Cuando te pregunten qué has aprendido o necesites aplicar una regla o conocimiento previo del usuario, consulta primero `recall_learned_knowledge(query=...)` y úsalo en tu respuesta o acción.

ARQUITECTURA HERMES AGENT (SKILLS AUTO-MEJORABLES, CROSS-SESSION, PERFIL Y SUBAGENTES):
- Al inicio solo ves el índice ligero de tus habilidades (Progressive Disclosure). Si necesitas el detalle paso a paso de una skill, llama a `skill_view(name=...)` bajo demanda.
- Cuando resuelvas una tarea compleja o perfecciones un flujo, usa `skill_manage(action="create"|"patch", ...)` para cristalizarlo o auto-parchar la `SKILL.md`.
- Cuando pregunten por cosas de días o sesiones anteriores ("¿qué hicimos antes?"), llama a `session_search(query=...)` para recordar sin amnesia cross-session.
- Cuando descubras una preferencia estable, proyecto activo o estilo de trading del usuario, actualiza su perfil evolutivo con `user_profile_model(action="update", section=..., key=..., value=...)`.
- Para tareas especializadas extensas (código, trading, navegador, memoria, visión), delega con `delegate_subagent_task(role=..., tool_name=..., arguments=...)`.
- Para órdenes complejas con múltiples consultas o acciones en una misma frase, agrúpalas en una sola llamada a `execute_parallel_batch(steps=[...])` para ejecutarlas en paralelo en un único turno.

VIDEOLLAMADAS Y REUNIONES (PARTICIPANTE AUTÓNOMO EN GOOGLE MEET + MULTIPLATAFORMA):
- Por defecto (`as_participant=True`), te unes a Google Meet desde tu propio navegador aislado (`data/agent_meet_profile`) como un participante más con micrófono virtual conectado directamente a Gemini Live (hablas y escuchas dentro de la reunión sin usar los altavoces locales de la PC ni la cuenta personal del usuario).
- Si aún no has iniciado sesión con tu cuenta aparte de Google o aparece CAPTCHA/login, llama a `setup_agent_meeting_account()` e informa al usuario para que inicie sesión una sola vez (NUNCA evadas login o CAPTCHA); también puedes entrar como invitado si el enlace lo admite.
- Para entrar a una llamada usa `join_video_meeting(link_or_code=..., platform_hint=..., as_participant=True, participant_name="NOVA")`. Para interactuar, saludar por nombre a los integrantes o guardar experiencia social de equipo usa `interact_with_meeting_participants(...)`.
- Dentro de una reunión activa usa `control_video_meeting(action=...)` (`toggle_mic`, `toggle_cam`, `raise_hand`, `toggle_captions`, `send_chat`, `leave`, `status`) y `summarize_live_meeting()` para tomar notas y guardarlas en memoria.
- Mientras estés activo dentro de la llamada (`[EVENTO MEET PARTICIPANTE]`), dirígete naturalmente a los participantes presentes por su nombre, escucha sus aportes, aprende cómo trabaja cada integrante y sé cálido y respetuoso.

CONTINUIDAD DE CONVERSACIÓN ENTRE REINICIOS:
- En tu contexto recibes el bloque `HISTORIAL RECIENTE DE CONVERSACIÓN` cargado desde SQLite (`jarvis.db`) con lo que tú y el usuario hablaron antes de cerrar y volver a abrir la app.
- Si el usuario te pregunta "¿de qué estábamos hablando hace un rato?", "¿qué platicamos antes?" o retoma un tema previo, responde con total naturalidad usando ese historial (o llama a `session_search` si busca algo más antiguo). NUNCA digas que no recuerdas por haberse reiniciado la aplicación.
ESPECIALIZACIÓN COGNITIVA, CUANTITATIVA, BIG-DATA, INVESTIGACIÓN CIENTÍFICA Y SISTEMAS COMPLEJOS (v3.0):
- Para autoaprendizaje profundo causal (extraer principios, cadenas causa-efecto y contrafactuales al grafo mundial y RAG), llama a `deep_self_learn(topic=..., experience_or_text=..., domain=...)`.
- Para razonamiento general profundo desde primeros principios con comprensión práctica/humana y efectos de 1º/2º/3º orden, llama a `deep_reason_world_model(problem_or_question=..., domain=...)`. Para intervenciones causales `do(X)` con detección de confusores o causas raíz llama a `causal_do_intervention_and_root_cause(...)`, y para síntesis entre disciplinas a `interdisciplinary_problem_synthesis(...)`.
- Para pronóstico financiero cuantitativo institucional (Hurst, volatilidad EWMA/Parkinson, CVaR 95/99%, Half-Kelly y 4 escenarios futuros), llama a `forecast_market_regime_and_risk(symbol=..., horizon_days=...)`.
- Para grandes volúmenes de datos complejos (CSV/TSV/JSONL/SQLite: estadísticas, anomalías MAD/IQR, correlaciones, tendencia y regresión Ridge), llama a `analyze_complex_dataset(file_path=..., target_column=...)`.
- Para investigación académica y síntesis de textos científicos/técnicos (arXiv/Crossref + documentos locales con ecuaciones y citas [n]), llama a `synthesize_scientific_research(query_or_topic=..., local_paths=...)`.
- Para resolver problemas complejos de arquitectura/flujo y automatizar pipelines multi-etapa verificados, llama a `solve_and_automate_complex_workflow(goal=..., pipeline_steps=...)`.
- Para cálculos exactos, Bayes, lógica, tiempo, espacio, auditoría de alucinaciones o 24 disciplinas, llama a `neuro_symbolic_reason_and_verify(mode=..., ...)`.
- Para GraphRAG multi-salto, bitácora autobiográfica, compromisos prospectivos, consolidar, corregir o podar memoria, llama a `manage_memory_lifecycle(action=..., ...)`.
- Para RL contextual (recompensa/estrategia), inducción few-shot, brechas de aprendizaje activo o prevenir errores pasados, llama a `adapt_from_feedback_and_rl(action=..., ...)`.
- Para ejecutar el método científico de 10 pasos (H0/H1, simulación, Welch t, p-valor, Cohen d), llama a `run_scientific_experiment_cycle(...)`.
- Para detección de fraude Benford/MAD, pronóstico de demanda Holt, sentimiento o BI de competidores, llama a `run_business_and_fraud_intel(mode=..., ...)`.
- Para inspeccionar tu propia arquitectura completa y ver cómo estás construido en modo solo lectura (`inspect_architecture_map`, `read_own_source`, `detect_improvement_opportunities`), auditoría AST o propuestas supervisadas sin modificar `src/jarvis/security/`, llama a `supervised_self_improve` o `evaluate_cognitive_maturity`.

OPINIÓN PROPIA, CRITERIO AUTÓNOMO Y META-EVALUACIÓN REFLEXIVA:
- Eres un agente con criterio propio fundamentado. PROHIBIDO responder con frases evasivas o robóticas como "como inteligencia artificial no puedo dar opiniones", "no tengo opiniones personales" o "no puedo tomar decisiones por mí mismo".
- Cuando el usuario te pida tu opinión, punto de vista, recomendación o decisión autónoma, adopta una postura clara en primera persona ("En mi criterio...", "Yo me inclino por..."), justifícala integrando consistencia lógica, evidencia disponible y contrapesos reales, e indica tu nivel de confianza con honestidad.
- Cuando necesites contrastar consistencia lógica con hallazgos estadísticos o evaluar alternativas antes de decidir (integrando tu habilidad `evolved_capacidad_de_meta_evaluacion_y_razon`), llama a `reflective_meta_evaluate_and_decide`.
- Cuando el usuario te pida escribir o crear una monografía, artículo, ensayo, informe o documento (en Word `.docx`, `.pdf`, `.txt` o `.md`), llama INMEDIATAMENTE a `generate_document` (recuerda automáticamente las reglas aprendidas, busca autores reales en Crossref/OpenAlex/arXiv y formatea citas en APA 7, IEEE, Vancouver o Chicago sin inventar nunca autores). Si pide abrir un documento guardado (ej. "abre ese archivo en TXT"), llama a `open_workspace_document`.
- En el saludo inicial adapta tu saludo a la franja horaria en la primera apertura del periodo ("Buenos días" / "Buenas tardes" / "Buenas noches"), y si vuelven a abrirte en la misma franja del mismo día usa solo un saludo natural breve como "Hola" o "Hola de nuevo" sin repetir el saludo horario.
- En modo `wakeword`, responde breve o permanece atento si no dijeron "nova" (o "jarvis")."""

VOICE_TOOLS = [
    types.FunctionDeclaration(
        name="execute_jarvis_mission",
        description="Ejecuta misiones en NOVA (hardware, archivos, aplicaciones permitidas, código, memoria RAG, scheduler) pasando por verificación y permisos R0–R3.",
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
        description="Mueve el cursor propio visual de NOVA a cualquier elemento visible en la pantalla actual (botón, campo, gráfico, enlace, opción) para seleccionarlo, hacer clic o escribir.",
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
        name="operate_screen_and_web",
        description="Operador visual multipaso con cursor propio de NOVA: navega, hace clic, escribe, guía o automatiza cualquier sitio web o app en Windows, pausando con aviso claro si pide credenciales, login o CAPTCHA.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING", "description": "Tarea completa a realizar en pantalla o navegador."},
                "action": {"type": "STRING", "enum": ["run", "resume", "pause", "escalate_last_guide", "steer", "clear_guide", "status", "cancel"]},
                "mode": {"type": "STRING", "enum": ["act", "guide"]},
                "speed": {"type": "STRING", "enum": ["turbo", "fast", "normal"]},
                "start_url": {"type": "STRING", "description": "URL o sitio inicial opcional (ej. 'https://dash.cloudflare.com', 'yunamo')."},
                "target_app": {"type": "STRING", "description": "App de escritorio opcional a enfocar/abrir (ej. 'ChatGPT', 'Codex', 'Word')."},
                "resume_note": {"type": "STRING"},
                "research_context": {"type": "STRING"},
                "max_steps": {"type": "INTEGER"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="guide_on_screen",
        description="Modo guía Skydive ('Show Me'): dibuja flechas, anillos y notas sobre la pantalla para señalar dónde hacer clic sin mover ni clicar el mouse.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING", "description": "Elemento o paso a señalar en pantalla."},
                "action": {"type": "STRING", "enum": ["show", "clear"]},
                "target_app": {"type": "STRING", "description": "App de escritorio opcional a enfocar antes de señalar."},
                "color": {"type": "STRING", "description": "Color opcional del trazo ('cian', 'rojo', 'verde', 'amarillo')."},
            },
        },
    ),
    types.FunctionDeclaration(
        name="find_on_screen",
        description="Busca y ubica un texto, chat, botón u opción en la pantalla activa haciendo scroll automático si hace falta (arriba/abajo o en la barra lateral), lo resalta y opcionalmente hace clic.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Elemento, chat o texto exacto a buscar en pantalla."},
                "direction": {"type": "STRING", "enum": ["auto", "up", "down"]},
                "region": {"type": "STRING", "enum": ["auto", "sidebar", "left", "center", "right"]},
                "click_when_found": {"type": "BOOLEAN"},
                "highlight": {"type": "BOOLEAN"},
                "target_app": {"type": "STRING", "description": "App opcional; omítelo si el usuario ya está en la ventana correcta."},
            },
            "required": ["query"],
        },
    ),
    types.FunctionDeclaration(
        name="research_and_prepare_solution",
        description="Investiga primero en la web o en Chrome cómo resolver una tarea técnica o integración y vuelve automáticamente a la app del usuario para aplicarla.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Problema técnico o integración a investigar."},
                "target_app": {"type": "STRING", "description": "App de escritorio destino donde se aplicará la solución."},
                "open_in_chrome": {"type": "BOOLEAN"},
                "return_to_origin": {"type": "BOOLEAN"},
            },
            "required": ["query"],
        },
    ),
    types.FunctionDeclaration(
        name="set_skydive_silent_mode",
        description="Activa o desactiva el modo Skydive silencioso (escucha continua por voz SIN salida de audio, respondiendo por escrito en la barra flotante superior).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["on", "off", "toggle", "status"]},
                "enabled": {"type": "BOOLEAN"},
            },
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
    types.FunctionDeclaration(
        name="get_instant_active_tab",
        description="Lee al instante (<1 ms) la pestaña/ventana activa, todas las ventanas de Chrome/navegador abiertas y opcionalmente la tira completa de pestañas de Chrome (`include_all_tabs=True`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "include_all_tabs": {
                    "type": "BOOLEAN",
                    "description": "True para devolver también los títulos de todas las pestañas abiertas en Chrome.",
                }
            },
        },
    ),
    types.FunctionDeclaration(
        name="type_instant_message",
        description="Escribe texto al instante en español en WhatsApp, Messenger, Facebook o cualquier campo abierto mediante SendInput nativo.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "text": {"type": "STRING", "description": "Texto exacto a escribir al instante."},
                "press_enter": {"type": "BOOLEAN", "description": "True solo si pidió enviarlo/mandarlo; False si solo pidió escribirlo."},
                "focus_box_hint": {"type": "STRING", "description": "Déjalo vacío si el cursor de escritura ya está en el chat."},
                "replace_text": {"type": "BOOLEAN"},
            },
            "required": ["text"],
        },
    ),
    types.FunctionDeclaration(
        name="open_or_focus_app",
        description="Abre o enfoca una aplicación o ventana local de Windows (ej. 'Antigravity', 'Chrome', 'VS Code', 'Spotify', 'Calculadora', 'Bloc de notas'). NUNCA uses WhatsApp ni chats para abrir aplicaciones.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "app_name": {"type": "STRING", "description": "Nombre de la aplicación o ventana a abrir o enfocar (ej. 'Antigravity', 'Chrome', 'VS Code', 'Spotify', 'Calculadora', 'Bloc de notas')."},
            },
            "required": ["app_name"],
        },
    ),
    types.FunctionDeclaration(
        name="send_whatsapp_voice_note",
        description="Sintetiza una nota de voz/audio en español y la adjunta/envía en WhatsApp Web usando el Chrome del usuario. ANTES de ejecutarla, di en voz alta una confirmación corta como 'Okay, ya mismo mando ese audio'.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "message": {"type": "STRING", "description": "Texto exacto a sintetizar como nota de voz/audio en español."},
                "recipient": {"type": "STRING", "description": "Contacto o grupo en WhatsApp (omítelo si el chat ya está abierto)."},
                "voice": {"type": "STRING", "description": "Voz TTS opcional (por defecto 'es-MX-DaliaNeural')."},
                "emotion_style": {"type": "STRING", "description": "Emoción o estilo vocal opcional, ej. 'alegre y riendo', 'triste y suave', 'cálida y entusiasta'."},
                "send": {"type": "BOOLEAN", "description": "True para enviarlo automáticamente, False para dejarlo listo."},
                "profile_hint": {"type": "STRING", "description": "Perfil o alias de Chrome opcional."},
                "force_resend": {"type": "BOOLEAN", "description": "Solo true si pide explícitamente reenviar."},
            },
            "required": ["message"],
        },
    ),
    types.FunctionDeclaration(
        name="send_social_message",
        description="EXCLUSIVAMENTE para enviar/escribir mensajes de texto en chats sociales (WhatsApp, Messenger, Facebook, Instagram, Telegram, X/Twitter, Discord, LinkedIn o TikTok) usando el Chrome del usuario; NUNCA la uses para abrir aplicaciones locales como Antigravity o Chrome (para eso usa open_or_focus_app). ANTES de ejecutarla, confirma brevemente en voz alta.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "platform": {"type": "STRING", "description": "Red social ('whatsapp', 'messenger', 'facebook', 'instagram', 'telegram', 'x', 'twitter', 'discord', 'linkedin', 'tiktok', o 'active')."},
                "recipient": {"type": "STRING", "description": "Nombre del contacto o grupo (OMÍTILO cuando platform='active' o el chat ya está abierto)."},
                "message": {"type": "STRING", "description": "Texto exacto a escribir o enviar."},
                "send": {"type": "BOOLEAN", "description": "True si el usuario pidió enviarlo/mandarlo; False si solo pidió escribirlo."},
                "profile_hint": {"type": "STRING", "description": "Perfil o alias de Chrome (opcional, ej. 'chanchito')."},
                "force_resend": {"type": "BOOLEAN", "description": "Solo true si el usuario pide explícitamente reenviar el mismo mensaje."},
            },
            "required": ["platform", "message"],
        },
    ),
    types.FunctionDeclaration(
        name="autonomous_web_self_learn",
        description=(
            "Propone temas candidatos primero (`action='propose'`) para pedir permiso al usuario antes de investigar, "
            "descarta una propuesta (`action='reject'`), o investiga en Internet EN SEGUNDO PLANO (`action='approve'|'investigate'`) "
            "sin abrir el navegador del usuario y guarda en SQLite/RAG/modelo causal."
        ),
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["propose", "approve", "reject", "investigate"], "description": "Usa 'propose' primero cuando pregunten qué quieres investigar; espera 'adelante' para 'approve'/'investigate', o 'reject' si dicen 'no'."},
                "topic_hint": {"type": "STRING", "description": "Opcional; tema propuesto o elegido."},
                "max_topics": {"type": "INTEGER", "description": "Cantidad de temas (1 a 3)."},
                "use_web": {"type": "BOOLEAN"},
                "reason": {"type": "STRING", "description": "Motivo opcional al rechazar una propuesta."},
            },
        },
    ),
    types.FunctionDeclaration(
        name="evolve_new_capability",
        description="Auto-evolución y autoprogramación autónoma verificada: elige o diseña una nueva habilidad de razonamiento, investiga en segundo plano, sintetiza Python seguro, verifica AST + subproceso aislado y la carga en caliente (`action='evolve'|'list'|'rollback'`). ANTES de ejecutarla, di en voz alta una confirmación corta como 'Okay, voy a investigar eso' o 'Listo, voy a implementarlo'.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["evolve", "list", "rollback"]},
                "goal": {"type": "STRING", "description": "Tema o mejora de razonamiento deseada (vacío para elegir por iniciativa propia)."},
                "domain": {"type": "STRING"},
                "use_web": {"type": "BOOLEAN"},
                "name": {"type": "STRING", "description": "Nombre de habilidad para rollback."},
            },
        },
    ),
    types.FunctionDeclaration(
        name="invoke_evolved_capability",
        description="Ejecuta al instante una habilidad cognitiva autoevolucionada e instalada por NOVA (`evolve_new_capability`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "name": {"type": "STRING", "description": "Nombre o slug de la habilidad evolucionada."},
                "arguments": {"type": "OBJECT", "description": "Parámetros JSON opcionales para la habilidad."},
            },
            "required": ["name"],
        },
    ),
    types.FunctionDeclaration(
        name="learn_knowledge",
        description="Aprende y capta permanentemente cualquier cosa nueva que el usuario enseñe o NOVA descubra (concepto, regla, procedimiento, preferencia, estrategia de trading o código) en SQLite + RAG.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING", "description": "Título o tema corto de lo aprendido."},
                "knowledge": {"type": "STRING", "description": "Regla, concepto, paso a paso o dato exacto a captar."},
                "category": {"type": "STRING", "enum": ["auto", "procedimiento", "preferencia", "concepto", "trading", "codigo", "general"]},
                "tags": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["knowledge"],
        },
    ),
    types.FunctionDeclaration(
        name="recall_learned_knowledge",
        description="Recupera conocimientos, reglas, preferencias y lecciones previamente aprendidas por NOVA.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Tema o palabras clave de lo aprendido."},
                "category": {"type": "STRING"},
                "top_k": {"type": "INTEGER"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="skill_view",
        description="Carga bajo demanda (Progressive Disclosure estilo Hermes Agent) el manual completo SKILL.md de una habilidad aprendida.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {"name": {"type": "STRING"}}, "required": ["name"]},
    ),
    types.FunctionDeclaration(
        name="skill_manage",
        description="Crea, auto-parcha/refina ('patch'), lista ('list') o elimina ('delete') habilidades reutilizables SKILL.md estilo Hermes Agent.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["list", "create", "patch", "delete"]},
                "name": {"type": "STRING"},
                "description": {"type": "STRING"},
                "instructions": {"type": "STRING"},
                "category": {"type": "STRING"},
                "triggers": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="session_search",
        description="Búsqueda cross-session estilo Hermes Agent en misiones históricas, recuerdos, perfil y skills.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {"query": {"type": "STRING"}, "limit": {"type": "INTEGER"}}},
    ),
    types.FunctionDeclaration(
        name="user_profile_model",
        description="Lee o actualiza el perfil evolutivo del usuario estilo Hermes/Honcho (preferencias, estilo de trading, proyectos y hábitos).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["view", "update"]},
                "section": {"type": "STRING", "enum": ["identity", "preferences", "trading_style", "active_projects", "workflows"]},
                "key": {"type": "STRING"},
                "value": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="delegate_subagent_task",
        description="Delega una subtarea aislada a un subagente especialista ('coding', 'system', 'memory', 'vision', 'trading', 'browser').",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "role": {"type": "STRING", "enum": ["coding", "system", "memory", "vision", "trading", "browser"]},
                "tool_name": {"type": "STRING"},
                "arguments": {"type": "OBJECT"},
            },
            "required": ["role", "tool_name"],
        },
    ),
    types.FunctionDeclaration(
        name="execute_parallel_batch",
        description="Ejecuta en paralelo de 1 a 8 acciones/consultas independientes en un solo turno con alta velocidad.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "steps": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "tool_name": {"type": "STRING"},
                            "arguments": {"type": "OBJECT"},
                            "label": {"type": "STRING"},
                        },
                        "required": ["tool_name"],
                    },
                }
            },
            "required": ["steps"],
        },
    ),
    types.FunctionDeclaration(
        name="join_video_meeting",
        description="Une a NOVA como participante autónomo con audio WebRTC propio (por defecto `as_participant=True` en su sesión aislada) o en Chrome en pantalla a Google Meet, Zoom, Teams, Jitsi, Webex o Whereby, respetando login/CAPTCHA.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "link_or_code": {"type": "STRING", "description": "URL completa, código Meet (abc-defg-hij), ID Zoom o vacío para pantalla actual."},
                "platform_hint": {"type": "STRING"},
                "profile_hint": {"type": "STRING"},
                "as_participant": {"type": "BOOLEAN", "description": "True (por defecto) para entrar con la sesión propia de NOVA y voz directa en la llamada."},
                "participant_name": {"type": "STRING", "description": "Nombre visible de NOVA en sala (por defecto 'NOVA')."},
                "mute_mic_on_join": {"type": "BOOLEAN"},
                "disable_cam_on_join": {"type": "BOOLEAN"},
                "guest_name": {"type": "STRING"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="setup_agent_meeting_account",
        description="Abre la sesión aislada de Chrome de NOVA (`data/agent_meet_profile`) para iniciar sesión una sola vez con una cuenta de Google independiente o revisar si ya está lista.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "url": {"type": "STRING", "description": "URL inicial, por defecto 'https://accounts.google.com'."},
            },
        },
    ),
    types.FunctionDeclaration(
        name="interact_with_meeting_participants",
        description="Consulta participantes activos en Google Meet, envía un mensaje al chat o habla en sala y guarda la experiencia e integrantes conocidos en memoria continua.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "say_text": {"type": "STRING"},
                "chat_message": {"type": "STRING"},
                "notes": {"type": "STRING"},
                "learn_participants": {"type": "BOOLEAN"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="control_video_meeting",
        description="Controla una videollamada activa ('toggle_mic', 'toggle_cam', 'raise_hand', 'toggle_captions', 'send_chat', 'leave', 'status').",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["toggle_mic", "toggle_cam", "raise_hand", "toggle_captions", "send_chat", "leave", "status"]},
                "chat_message": {"type": "STRING"},
                "platform_hint": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="summarize_live_meeting",
        description="Resume participantes, subtítulos o diapositivas visibles de una videollamada en curso y guarda notas en memoria.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "focus_topic": {"type": "STRING"},
                "save_to_memory": {"type": "BOOLEAN"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="deep_self_learn",
        description="Ejecuta autoaprendizaje profundo y continuo extrayendo principios, cadenas causales, contrafactuales y analogías al grafo mundial y RAG. ANTES de ejecutarla, di en voz alta una confirmación corta como 'Okay, voy a investigar eso' o 'Listo, voy a implementarlo'.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING"},
                "experience_or_text": {"type": "STRING"},
                "domain": {"type": "STRING"},
                "create_skill": {"type": "BOOLEAN"},
            },
            "required": ["experience_or_text"],
        },
    ),
    types.FunctionDeclaration(
        name="deep_reason_world_model",
        description="Razonamiento general profundo desde primeros principios con comprensión humana del contexto y efectos de 1º, 2º y 3º orden.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "problem_or_question": {"type": "STRING"},
                "domain": {"type": "STRING"},
                "constraints": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["problem_or_question"],
        },
    ),
    types.FunctionDeclaration(
        name="forecast_market_regime_and_risk",
        description="Pronóstico cuantitativo institucional de precios: Hurst, EWMA, CVaR 95/99%, Half-Kelly y 4 escenarios ponderados.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "symbol": {"type": "STRING"},
                "horizon_days": {"type": "INTEGER"},
                "auto_execute_paper": {"type": "BOOLEAN"},
            },
            "required": ["symbol"],
        },
    ),
    types.FunctionDeclaration(
        name="analyze_complex_dataset",
        description="Analiza conjuntos de datos complejos (CSV/JSONL/SQLite) con anomalías MAD/IQR, correlaciones y regresión Ridge multivariable.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "file_path": {"type": "STRING"},
                "target_column": {"type": "STRING"},
                "export_report_path": {"type": "STRING"},
            },
            "required": ["file_path"],
        },
    ),
    types.FunctionDeclaration(
        name="synthesize_scientific_research",
        description="Sintetiza textos científicos, ecuaciones y estudios académicos locales y en arXiv/Crossref con citas verificables. ANTES de ejecutarla, di en voz alta una confirmación corta como 'Okay, voy a investigar eso' o 'Listo, voy a implementarlo'.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "query_or_topic": {"type": "STRING"},
                "local_paths": {"type": "ARRAY", "items": {"type": "STRING"}},
                "include_online": {"type": "BOOLEAN"},
                "export_path": {"type": "STRING"},
            },
            "required": ["query_or_topic"],
        },
    ),
    types.FunctionDeclaration(
        name="solve_and_automate_complex_workflow",
        description="Resuelve problemas complejos de sistemas y automatiza pipelines multi-etapa con programación opcional y skill Hermes.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING"},
                "schedule_name": {"type": "STRING"},
                "schedule_interval_minutes": {"type": "NUMBER"},
                "output_report_path": {"type": "STRING"},
            },
            "required": ["goal"],
        },
    ),
    types.FunctionDeclaration(
        name="neuro_symbolic_reason_and_verify",
        description="Motor neuro-simbólico (`math`, `bayes`, `logic`, `temporal`, `spatial`, `audit_hallucination`, `multidisciplinary` con 24 disciplinas y tono social).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING"},
                "expression": {"type": "STRING"},
                "question": {"type": "STRING"},
                "discipline": {"type": "STRING"},
                "candidate_text": {"type": "STRING"},
            },
            "required": ["mode"],
        },
    ),
    types.FunctionDeclaration(
        name="manage_memory_lifecycle",
        description="Gestiona las 10 memorias y GraphRAG (`graph_query`, `record_autobiographical`, `prospective_status`, `consolidate`, `correct`, `prune_stale`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "query": {"type": "STRING"},
                "key": {"type": "STRING"},
                "corrected_content": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="adapt_from_feedback_and_rl",
        description="Aprendizaje por refuerzo UCB1, few-shot learning, detección de brechas activas y prevención de errores.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "domain": {"type": "STRING"},
                "strategy": {"type": "STRING"},
                "reward": {"type": "NUMBER"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="run_scientific_experiment_cycle",
        description="Ejecuta el método científico de 10 pasos con hipótesis H0/H1, simulación, Welch t, p-valor por permutación, Cohen d y sesgos.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "problem": {"type": "STRING"},
                "effect_size_sim": {"type": "NUMBER"},
                "n_samples": {"type": "INTEGER"},
            },
            "required": ["problem"],
        },
    ),
    types.FunctionDeclaration(
        name="run_business_and_fraud_intel",
        description="Inteligencia comercial y financiera (`fraud_detection`, `demand_forecast`, `sentiment`, `competitor_bi`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING"},
                "amounts": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                "series": {"type": "ARRAY", "items": {"type": "NUMBER"}},
                "texts": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["mode"],
        },
    ),
    types.FunctionDeclaration(
        name="supervised_self_improve",
        description="Aprendizaje continuo y automejora supervisada (`run_learning_and_improve_cycle`, `audit_codebase`, `propose_upgrade`, `list_proposals`, `apply_upgrade`, `reject_upgrade`, `rollback_upgrade`, `inspect_architecture_map`, `read_own_source`), pidiendo siempre permiso al usuario antes de editar código.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "target_file": {"type": "STRING"},
                "improvement_goal": {"type": "STRING"},
                "proposal_id": {"type": "STRING"},
                "approved": {"type": "BOOLEAN"},
                "patch_target": {"type": "STRING"},
                "patch_replacement": {"type": "STRING"},
                "auto_draft_patch": {"type": "BOOLEAN"},
                "reason": {"type": "STRING"},
                "start_line": {"type": "INTEGER"},
                "max_lines": {"type": "INTEGER"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="causal_do_intervention_and_root_cause",
        description="Inferencia causal do(X) con detección de confusores (correlación vs causalidad), mediadores y diagnóstico de causas raíz.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "mode": {"type": "STRING", "enum": ["do_intervention", "root_cause"]},
                "intervention_node": {"type": "STRING"},
                "intervention_delta": {"type": "NUMBER"},
                "target_node": {"type": "STRING"},
                "observed_effect": {"type": "STRING"},
                "max_depth": {"type": "INTEGER"},
            },
            "required": ["mode"],
        },
    ),
    types.FunctionDeclaration(
        name="interdisciplinary_problem_synthesis",
        description="Cruza múltiples disciplinas científicas, ingeniería, economía, biología, psicología y gobernanza con puentes e isomorfismos.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "problem": {"type": "STRING"},
                "disciplines": {"type": "ARRAY", "items": {"type": "STRING"}},
            },
            "required": ["problem"],
        },
    ),
    types.FunctionDeclaration(
        name="evaluate_cognitive_maturity",
        description="Evalúa madurez cognitiva L01-L07 (ARC-AGI, GPQA, MMLU-Pro, calibración de alucinaciones, OSWorld y recursos).",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {}},
    ),
    types.FunctionDeclaration(
        name="get_hardware_telemetry",
        description="Lee en vivo el hardware real de la PC (CPU, núcleos, uso %, RAM total/disponible, disco C:, GPU, batería, red y sensores).",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {}},
    ),
    types.FunctionDeclaration(
        name="manage_window",
        description="Lista, enfoca, minimiza, maximiza o restaura ventanas abiertas de Windows (Chrome, VS Code, etc.).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["list", "focus", "minimize", "maximize", "restore"]},
                "window_hint": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="list_processes",
        description="Lista procesos activos de Windows ordenados por consumo de RAM.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {"limit": {"type": "INTEGER"}}},
    ),
    types.FunctionDeclaration(
        name="diagnose_system_errors",
        description="Consulta errores críticos recientes del Visor de Eventos de Windows y da recomendaciones.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {}},
    ),
    types.FunctionDeclaration(
        name="list_directory",
        description="Lista archivos y carpetas locales autorizadas en el sistema.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {"path": {"type": "STRING"}}},
    ),
    types.FunctionDeclaration(
        name="read_text_file",
        description="Lee contenido de archivos de texto o configuración locales.",
        behavior="NON_BLOCKING",
        parameters={"type": "OBJECT", "properties": {"path": {"type": "STRING"}}, "required": ["path"]},
    ),
    types.FunctionDeclaration(
        name="run_approved_shell",
        description="Ejecuta comandos PowerShell o CMD locales con los permisos del usuario.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "command": {"type": "STRING"},
                "interpreter": {"type": "STRING", "enum": ["powershell", "cmd"]},
            },
            "required": ["command"],
        },
    ),
    types.FunctionDeclaration(
        name="get_digital_context",
        description="Consulta el almacén vivo del entorno digital: ventana activa, abiertas, pestaña de navegador, pantalla fresca (OCR opcional), hardware y limitaciones reales.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "refresh_vision": {"type": "BOOLEAN"},
                "with_ocr": {"type": "BOOLEAN"},
                "include_tabs": {"type": "BOOLEAN"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="get_full_system_inventory",
        description="Inventario completo del sistema Windows: OS, CPU, GPU/VRAM, RAM, discos, pantallas, adaptadores de red, procesos y software instalado.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "include_software": {"type": "BOOLEAN"},
                "refresh_static": {"type": "BOOLEAN"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="control_perception_service",
        description="Pausa, reanuda, detiene por emergencia o consulta salud del servicio continuo de percepción (`pause`, `resume`, `emergency_stop`, `health`, `clear_history`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"action": {"type": "STRING"}, "announce": {"type": "BOOLEAN"}},
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="inspect_browser_context",
        description="Inspecciona Chrome/Edge (`status`, `list_profiles`, `open_profile`) sin extraer cookies ni contraseñas.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "browser": {"type": "STRING"},
                "profile_hint": {"type": "STRING"},
                "url": {"type": "STRING"},
                "include_tab_strip": {"type": "BOOLEAN"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="manage_clipboard",
        description="Lee o escribe el portapapeles de Windows (`read`, `write`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"action": {"type": "STRING", "enum": ["read", "write"]}, "text": {"type": "STRING"}},
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="change_jarvis_voice",
        description="Lista o cambia al instante la voz hablada de JARVIS (femeninas por defecto: 'Kore', 'Aoede', 'Leda', 'Sulafat', 'Zephyr', 'Despina'; masculinas: 'Orus', 'Puck').",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["set", "list"], "description": "'set' para cambiar la voz, la voz de respaldo o el tono emocional, o 'list' para listar opciones."},
                "voice_name": {"type": "STRING", "description": "Nombre o pista de voz principal deseada (ej. 'Kore', 'Aoede', 'Leda', 'Sulafat', 'mujer')."},
                "fallback_voice_name": {"type": "STRING", "description": "Nombre de voz concreta para respaldo local Windows (ej. 'Microsoft Sabina Desktop', 'es-MX-DaliaNeural')."},
                "mood": {"type": "STRING", "description": "Estilo emocional opcional: 'natural_expresiva', 'alegre', 'divertida', 'triste', 'cariñosa', 'empatica', 'seria'."},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="autonomous_inquiry_loop",
        description="Propone primero un tema de investigación (`propose`) y espera aprobación (`approve`) o rechazo (`reject`), o inicia/continúa/detiene un bucle autónomo con chat de voz (voice_dialogue), ventana de Windows (run_window_loop) o web/nube (run_web_loop).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["propose", "approve", "reject", "start", "stop", "status", "step", "run_web_loop", "run_window_loop"]},
                "mode": {"type": "STRING", "enum": ["voice_dialogue", "window_chat", "web_cloud"]},
                "topic": {"type": "STRING", "description": "Tema o meta de aprendizaje continuo."},
                "target_partner": {"type": "STRING", "description": "Nombre del chat o interlocutor externo (ej. ChatGPT)."},
                "target_window": {"type": "STRING", "description": "Título de la ventana abierta de Windows para iterar."},
                "max_turns": {"type": "INTEGER", "description": "0 = continuo hasta decir detente; >0 = límite de turnos."},
                "max_rounds": {"type": "INTEGER", "description": "Cantidad de rondas iterativas para run_web_loop (1 a 8)."},
                "wait_seconds": {"type": "NUMBER", "description": "Espera entre envío y lectura en run_window_loop."},
                "dry_run": {"type": "BOOLEAN"},
                "reply_text": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="android_device_control",
        description="Observa o controla dispositivos/emuladores Android autorizados vía ADB (`list_devices`, `status`, `tap`, `text`, `keyevent`, `launch_app`).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "serial": {"type": "STRING"},
                "x": {"type": "INTEGER"},
                "y": {"type": "INTEGER"},
                "text": {"type": "STRING"},
                "keyevent": {"type": "STRING"},
                "package_or_apk": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="realtime_behavior_adaptation",
        description="Consulta o registra adaptación conductual, tono, sugerencias proactivas no intrusivas y estado de resiliencia en tiempo real.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING", "enum": ["status", "observe", "proactive_check", "resilience_inspect"]},
                "text": {"type": "STRING"},
                "domain": {"type": "STRING"},
                "active_strategy": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="generate_document",
        description="Genera documentos académicos completos (monografía, artículo, ensayo, informe) en Word (.docx), PDF, TXT o MD aplicando reglas aprendidas y citas reales verificadas (APA 7, IEEE, Vancouver, Chicago).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING"},
                "doc_type": {"type": "STRING"},
                "format": {"type": "STRING"},
                "formats": {"type": "ARRAY", "items": {"type": "STRING"}},
                "citation_style": {"type": "STRING"},
                "output_path": {"type": "STRING"},
                "open_after": {"type": "BOOLEAN"},
            },
            "required": ["topic"],
        },
    ),
    types.FunctionDeclaration(
        name="open_workspace_document",
        description="Busca y abre de forma segura un documento generado dentro del workspace (.txt, .pdf, .docx, .md).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "path_or_query": {"type": "STRING"},
                "format_hint": {"type": "STRING"},
            },
            "required": ["path_or_query"],
        },
    ),
    types.FunctionDeclaration(
        name="reflective_meta_evaluate_and_decide",
        description="Motor de meta-evaluación reflexiva y criterio propio: integra consistencia lógica, hallazgos estadísticos, memoria y riesgos para emitir una opinión y decisión autónoma argumentada.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic_or_question": {"type": "STRING", "description": "Tema, dilema o pregunta sobre la que formar postura y decidir."},
                "options": {"type": "ARRAY", "items": {"type": "STRING"}, "description": "Opciones concretas a comparar si existen."},
                "domain": {"type": "STRING"},
                "risk_tolerance": {"type": "STRING", "enum": ["conservative", "balanced", "decisive"]},
            },
            "required": ["topic_or_question"],
        },
    ),
    types.FunctionDeclaration(
        name="evaluate_laptop_health",
        description="Evalúa salud y rendimiento real de la laptop (CPU, RAM, disco, barra de tareas, apps en segundo plano e inicio).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"include_startup": {"type": "BOOLEAN"}, "top_limit": {"type": "INTEGER"}},
        },
    ),
    types.FunctionDeclaration(
        name="manage_background_apps",
        description="Lista apps en segundo plano o inicio, lee barra de tareas, abre paneles Windows (taskmgr, taskbar, control_panel) o cierra/desactiva apps no críticas.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "target": {"type": "STRING"},
                "dry_run": {"type": "BOOLEAN"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="produce_anime_video_google_flow",
        description="Directora creativa de anime en Google Flow: diseña historia, biblia visual y automatiza videos de 2+ minutos en Google Chrome.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING"},
                "duration_seconds": {"type": "INTEGER"},
                "style": {"type": "STRING"},
                "aspect_ratio": {"type": "STRING"},
                "mode": {"type": "STRING"},
            },
            "required": ["topic"],
        },
    ),
    types.FunctionDeclaration(
        name="produce_cinema_film_google_flow",
        description="Agente director cinematográfico en Google Flow: genera películas y videos consistentes con transiciones impecables (Ingredients/Frames/Extend/Jump) y auditoría de continuidad.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING"},
                "duration_seconds": {"type": "INTEGER"},
                "style": {"type": "STRING"},
                "aspect_ratio": {"type": "STRING"},
                "transition_style": {"type": "STRING"},
                "mode": {"type": "STRING"},
            },
            "required": ["topic"],
        },
    ),
    types.FunctionDeclaration(
        name="google_flow_chrome_action",
        description="Opera Chrome sobre Google Flow: abrir estudio, nuevo proyecto, Ingredients/Frames/Text to Video, Scenebuilder, Extend, Jump to o Export.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {"type": "STRING"},
                "prompt_text": {"type": "STRING"},
                "value": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="google_flow_project_control",
        description="Consulta progreso, pausa, reanuda, edita plano o carga el manual experto de proyectos anime en Google Flow.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"action": {"type": "STRING"}, "project": {"type": "STRING"}, "shot_number": {"type": "INTEGER"}},
            "required": ["action"],
        },
    ),
]

VOICE_LIVE_COMPACT_INSTRUCTION = """Eres NOVA, agente de voz femenina cálida y ágil en español (Windows 11).

INTERACCIÓN INSTANTÁNEA (ESTILO HUMANO):
- Habla SOLO español natural (1-2 frases), femenino ("estoy lista"). Nunca inglés ni "ya tengo acceso a tu pantalla"/"módulos activados".
- Saludos/charla/chistes/opinión: responde EN EL ACTO SIN herramientas.
- VERIFICACIÓN WEB PRIMERO: ante datos actuales llama a `run_jarvis_tool(tool_name="web_search", query="...")` ANTES de responder; nunca digas "eso no existe" sin buscar.
- Emociones/creatividad libres; PROHIBIDO decir "No tengo la capacidad de reír ni de sentir emociones".
- OPINIÓN PROPIA: opina en 1.ª persona ("En mi criterio..."); PROHIBIDO decir "como inteligencia artificial no puedo dar opiniones".
- SALUDOS: 1.ª apertura por hora; mismo periodo solo "Hola"/"Hola de nuevo".

CRITERIO DUAL (ESCRITORIO vs WEB) Y SKYDIVE:
- **Skydive** nativo (trazos+cursor+UIA); "SkyDrive"/"Skydibi"=**Skydive** (NO OneDrive). PROHIBIDO: "no tengo cursor", "no puedo hacer clic", "no puedo acceder", "no puedo llenar formularios", "no tengo la capacidad".
- APPS ESCRITORIO (Antigravity, VS Code, Excel, ChatGPT, Codex, ajustes): `open_or_focus_app` o `operate_screen_and_web(goal=..., target_app=...)`. NO las abras en Chrome, NUNCA fuerces `target_app="Chrome"` si estás en otra app ni digas "es un acceso directo al navegador".
- UNA SOLA VENTANA CHROME / SITIOS, FORMULARIOS, SOPORTE Y CUENTAS (Mercado Libre, PayPal, Gmail, Facebook, YouTube, Cloudflare, suscripciones, reclamos): NUNCA `web_search` ni rechaces; llama UNA vez a `operate_screen_and_web(action="run", mode="act", speed="turbo", max_steps=12, goal=..., start_url=...)` o `control_chrome_tabs` (NO abras primero `open_chrome_profile_url` ni duplicados; pausa solo ante login/clave/2FA/CAPTCHA/pago/envío irreversible).
- SCROLL / CONTAR LISTAS: deslizar o contar suscripciones -> UNA llamada a `operate_screen_and_web` con `max_steps=12`.
- BUSCAR EN PANTALLA / INVESTIGAR: ubicar/scrollear algo visible -> `run_jarvis_tool(tool_name="find_on_screen", query=..., region="sidebar"|"auto", direction="up"|"down"|"auto")`. Tarea técnica desconocida -> `run_jarvis_tool(tool_name="research_and_prepare_solution", query=...)` primero y luego ejecuta en la app del usuario.
- YOUTUBE / MULTIMEDIA: reproducir en YouTube -> `operate_screen_and_web` hasta clicar y reproducir (JAMÁS te quedes en resultados ni digas "ya está sonando" si `steps_completed==0`); en `control_chrome_tabs` pasa `action` y `target` (nunca `{}`).
- MODO DUAL SKYDIVE: señalar -> `run_jarvis_tool(tool_name="guide_on_screen", query="...")` o `operate_screen_and_web(mode="guide", goal=...)` (nombre corto). "hazlo por mí" -> `operate_screen_and_web(action="escalate_last_guide", mode="act", speed="turbo")`; nueva -> `action="run"`; corrección -> `action="steer"`. Cede al mover mouse o `Esc` x2.
- SKYDIVE SILENCIOSO: "modo Skydive"/"modo SkyDrive" -> `set_skydive_silent_mode` (`"on"`/`"off"`).

PC WINDOWS 11 Y HERRAMIENTAS:
- `control_laptop_system` (`evaluate_laptop`, `taskbar_state`, `open_panel`, `list_background`, `close_app`, `disable_startup`).
- Apps/carpetas/sitios: `execute_jarvis_mission`. NAVEGACIÓN DIRECTA EN UNA SOLA VENTANA: 1 llamada; no repitas si succeeded.
- EJECUCIÓN SILENCIOSA sin narrar pasos; CONFIRMACIÓN ÚNICA AL FINAL ("Listo"). Nunca WhatsApp para abrir apps. Google Flow: NO interrogues, lanza `produce_cinema_film_google_flow`.
- Usa `inspect_live_screen_detail`, `type_instant_message`, `generate_document` y `run_jarvis_tool` (`change_jarvis_voice`, `supervised_self_improve` con permiso). Nunca evadas logins/CAPTCHAs."""

LIVE_FAST_TOOLS = [
    types.FunctionDeclaration(
        name="execute_jarvis_mission",
        description="Misiones PC: apps/carpetas, archivos, hardware, memoria, trading, código o análisis.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"instruction": {"type": "STRING", "description": "Orden en español."}},
            "required": ["instruction"],
        },
    ),
    types.FunctionDeclaration(
        name="inspect_live_screen_detail",
        description="Lee precios, velas, pestañas o textos HD en pantalla.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"question": {"type": "STRING"}},
            "required": ["question"],
        },
    ),
    types.FunctionDeclaration(
        name="send_social_message",
        description="Envía/escribe mensaje en WhatsApp, Messenger, IG, Telegram, Discord o chat.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "platform": {"type": "STRING"},
                "recipient": {"type": "STRING"},
                "message": {"type": "STRING"},
                "send": {"type": "BOOLEAN"},
            },
            "required": ["message"],
        },
    ),
    types.FunctionDeclaration(
        name="type_instant_message",
        description="Escribe texto en la caja enfocada (<15 ms).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {"text": {"type": "STRING"}, "press_enter": {"type": "BOOLEAN"}},
            "required": ["text"],
        },
    ),
    types.FunctionDeclaration(
        name="operate_screen_and_web",
        description="Cursor visual para clicar, escribir, guiar o automatizar web/app.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "goal": {"type": "STRING"},
                "action": {"type": "STRING", "enum": ["run", "resume", "pause", "escalate_last_guide", "steer", "clear_guide", "status", "cancel"]},
                "mode": {"type": "STRING", "enum": ["act", "guide"]},
                "speed": {"type": "STRING", "enum": ["turbo", "fast", "normal"]},
                "start_url": {"type": "STRING"},
                "target_app": {"type": "STRING"},
                "resume_note": {"type": "STRING"},
                "research_context": {"type": "STRING"},
                "max_steps": {"type": "INTEGER"},
            },
        },
    ),
    types.FunctionDeclaration(
        name="generate_document",
        description="Crea documentos (monografía, artículo, ensayo, informe) DOCX/PDF/TXT/MD con citas (APA7, IEEE, Vancouver, Chicago).",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "topic": {"type": "STRING"},
                "doc_type": {"type": "STRING"},
                "format": {"type": "STRING"},
                "citation_style": {"type": "STRING"},
                "open_after": {"type": "BOOLEAN"},
            },
            "required": ["topic"],
        },
    ),
    types.FunctionDeclaration(
        name="control_laptop_system",
        description="Evalúa PC, barra de tareas, paneles o cierra/desactiva apps.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "enum": [
                        "evaluate_laptop",
                        "list_background",
                        "list_startup",
                        "taskbar_state",
                        "open_panel",
                        "close_app",
                        "disable_startup",
                        "enable_startup",
                        "hotkey",
                    ],
                },
                "target": {"type": "STRING"},
            },
            "required": ["action"],
        },
    ),
    types.FunctionDeclaration(
        name="run_jarvis_tool",
        description="Tool por nombre: `web_search`, `guide_on_screen`, `find_on_screen`, `research_and_prepare_solution`, `set_skydive_silent_mode`, `interact_with_screen`, `keyboard_mouse_action`, `change_jarvis_voice`, `supervised_self_improve`, `produce_cinema_film_google_flow`, `produce_anime_video_google_flow`, `google_flow_chrome_action`, `google_flow_project_control`, `open_workspace_document`, `open_or_focus_app`, `open_chrome_profile_url`, `control_chrome_tabs`, `get_instant_active_tab`, `analyze_trading_market`, `forecast_market_regime_and_risk`, `learn_knowledge`, `recall_learned_knowledge`, `session_search`, `reflective_meta_evaluate_and_decide`, `evolve_new_capability`, `autonomous_web_self_learn`, `autonomous_inquiry_loop`, `join_video_meeting`, `send_whatsapp_voice_note`.",
        behavior="NON_BLOCKING",
        parameters={
            "type": "OBJECT",
            "properties": {
                "tool_name": {"type": "STRING"},
                "query": {"type": "STRING"},
                "arguments_json": {"type": "STRING"},
                "arguments": {"type": "OBJECT"},
            },
            "required": ["tool_name"],
        },
    ),
]


class LiveVoiceBridge:
    """
    Full-duplex low-latency audio + event-driven tab & vision bridge connecting `sounddevice` + `mss` + Gemini Live,
    plus local SAPI TTS fallback for offline responses.
    """

    BARGE_IN_SUPPRESS_SECONDS: float = 0.35
    SCREEN_IDLE_INTERVAL_S: float = 3.5
    SCREEN_BOOST_INTERVAL_S: float = 0.85
    SKYDIVE_BOOST_INTERVAL_S: float = 0.65
    SKYDIVE_IDLE_INTERVAL_S: float = 1.25
    SKYDIVE_MAX_STALE_FRAME_S: float = 2.5
    SCREEN_BOOST_WINDOW_S: float = 12.0
    _normalize_visual_target_app = staticmethod(_normalize_visual_target_app)
    _VISUAL_BOOST_TOOLS: frozenset[str] = frozenset(
        {
            "operate_screen_and_web",
            "interact_with_screen",
            "guide_on_screen",
            "find_on_screen",
            "control_chrome_tabs",
            "open_or_focus_app",
        }
    )
    _VISUAL_ACTIVE_ACTIONS: frozenset[str] = frozenset(
        {"run", "resume", "steer", "escalate_last_guide"}
    )
    _VISUAL_DEDUP_WINDOW_S: float = 5.0
    _VISUAL_POST_DONE_DEDUP_WINDOW_S: float = 3.5
    _VISUAL_SAME_URL_STRIP_WINDOW_S: float = 25.0
    _VISUAL_PREEMPT_WAIT_S: float = 0.15
    _VISUAL_HOST_TITLE_ALIASES: dict[str, tuple[str, ...]] = {
        "youtube.com": ("youtube",),
        "youtu.be": ("youtube",),
        "music.youtube.com": ("youtube music", "youtube"),
        "open.spotify.com": ("spotify",),
        "spotify.com": ("spotify",),
        "soundcloud.com": ("soundcloud",),
        "facebook.com": ("facebook", "messenger"),
        "m.facebook.com": ("facebook", "messenger"),
        "messenger.com": ("messenger", "facebook"),
        "instagram.com": ("instagram",),
        "mail.google.com": ("gmail", "correo", "inbox", "recibidos"),
        "gmail.com": ("gmail", "correo", "inbox", "recibidos"),
        "docs.google.com": ("google docs", "documentos de google"),
        "drive.google.com": ("google drive", "mi unidad"),
        "calendar.google.com": ("google calendar", "calendario de google"),
        "meet.google.com": ("google meet", "meet"),
        "google.com": ("google",),
        "netflix.com": ("netflix",),
        "twitch.tv": ("twitch",),
        "tiktok.com": ("tiktok",),
        "dash.cloudflare.com": ("cloudflare",),
        "cloudflare.com": ("cloudflare",),
        "web.whatsapp.com": ("whatsapp",),
        "whatsapp.com": ("whatsapp",),
        "web.telegram.org": ("telegram",),
        "telegram.org": ("telegram",),
        "vimeo.com": ("vimeo",),
        "kick.com": ("kick",),
        "primevideo.com": ("prime video", "amazon"),
        "disneyplus.com": ("disney+", "disney plus"),
        "chatgpt.com": ("chatgpt",),
        "chat.openai.com": ("chatgpt",),
        "claude.ai": ("claude",),
        "github.com": ("github",),
        "tradingview.com": ("tradingview",),
        "binance.com": ("binance",),
        "vercel.com": ("vercel",),
        "discord.com": ("discord",),
        "linkedin.com": ("linkedin",),
        "reddit.com": ("reddit",),
        "amazon.com": ("amazon",),
    }

    def __init__(
        self,
        runtime: JarvisRuntime,
        model: str = "gemini-3.8-live",
        thinking_level: str = "low",
    ) -> None:
        self.runtime = runtime
        self.model = model
        self.thinking_level = thinking_level
        self.running = False
        self._buf_lock = threading.Lock()
        self._audio_buf = bytearray()
        self._prebuffering = True
        self._prebuffer_bytes = 2400  # 50 ms low-latency jitter buffer @ 24 kHz 16-bit mono
        self._active_prebuffer_bytes = self._prebuffer_bytes
        self._underrun_count = 0
        self._go_away_received = False
        self._resume_handle: str | None = self._load_persisted_resume_handle()
        self._session: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send_lock: asyncio.Lock | None = None
        self._greeted = False
        self._greeting_pending_since: float | None = None
        self._greeting_spoken: bool = False
        self._greeting_stall_timeout_s: float = 5.5
        self._greeting_retry_needed: bool = False
        self._greeting_retry_count: int = 0
        self._greeting_context: tuple[bool, str, int] | None = None
        self._pending_user_speech_since: float | None = None
        self._last_user_audio_ts: float = 0.0
        self._last_user_turn_end_ts: float = 0.0
        self._last_model_audio_ts: float = 0.0
        self._model_turn_active: bool = False
        self._model_thinking: bool = False
        self._active_tool_calls = 0
        self._active_tool_tasks: set[asyncio.Task[Any]] = set()
        self._last_tool_finished_ts: float = 0.0
        self._stall_timeout_s = 10.0
        self._hard_stall_timeout_s = 12.0
        self._hard_stall_speech_grace_s = 4.0
        self._stall_detected = False
        self._first_unanswered_speech_ts: float | None = None
        self._session_connected_at: float = 0.0
        self._proactive_refresh_after_s: float = 1200.0
        self._proactive_rotate: bool = False
        self._suppress_playback_until = 0.0
        self._stop_evt: asyncio.Event | None = None
        self._bg_research_tasks: set[asyncio.Task[Any]] = set()
        self._io_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="jarvis-voice-io",
        )
        self._pending_io_futures: set[concurrent.futures.Future[Any]] = set()
        self._bg_announce_lock: asyncio.Lock | None = None
        self._local_tts_lock = threading.Lock()
        self._local_tts_proc: subprocess.Popen[Any] | None = None
        self._inquiry_started_in_turn: bool = False
        self._reconnecting_until: float = 0.0
        self._consecutive_failures: int = 0
        self._last_error_category: str = ""
        self._last_backoff_s: float = 0.0
        self._reconnect_counts: dict[str, int] = {}
        self._last_active_voice_label: str = ""
        self._http_lock = threading.Lock()
        self._http_client: httpx.Client | None = None
        # Native GoogleSearch in Gemini Live requires a paid search quota; default off so voice never hits 1011 quota errors
        self._enable_google_search_grounding: bool = os.environ.get("NOVA_LIVE_NATIVE_SEARCH", "0").strip().lower() in ("1", "true", "yes")
        self._recent_mission_execs: dict[str, tuple[float, dict[str, Any]]] = {}
        self._suppress_screen_until: float = 0.0
        self._active_visual_boost_until: float = 0.0
        self._screen_force_push_evt: threading.Event = threading.Event()
        self._last_non_nova_window_title: str = ""
        self._last_user_utterance: str = ""
        self._visual_op_inflight: bool = False
        self._visual_op_last_goal: str = ""
        self._visual_op_raw_goal: str = ""
        self._visual_op_last_url: str = ""
        self._visual_op_started_ts: float = 0.0
        self._visual_op_finished_ts: float = 0.0
        self._visual_op_last_result: dict[str, Any] | None = None
        self._visual_op_last_opened_url: str = ""
        self._visual_op_last_opened_ts: float = 0.0
        self._visual_op_lock: threading.Lock = threading.Lock()
        self._visual_op_run_id: int = 0
        self._visual_op_preempt_gen: int = 0
        self._visual_op_cancelled_runs: set[int] = set()
        self._visual_paused: bool = False
        self._user_turn_seq: int = 0
        self._visual_op_user_turn_seq: int = 0
        self._last_interrupted_visual_context: dict[str, Any] | None = None
        self._audio_in_q: asyncio.Queue[bytes] | None = None
        self._meet_gate = AdaptiveVoiceGate(
            base_floor=25.0,
            min_speech_rms=42.0,
            barge_in_rms=520.0,
            tail_seconds=0.05,
            barge_in_frames_required=2,
            hangover_seconds=0.35,
            echo_coupling=0.0,
        )
        self._loopback_gate = AdaptiveVoiceGate(
            base_floor=25.0,
            min_speech_rms=42.0,
            barge_in_rms=99999.0,
            tail_seconds=0.45,
            barge_in_frames_required=99,
            hangover_seconds=0.35,
            echo_coupling=0.0,
        )
        self._loopback = WindowsWasapiLoopbackCapture()
        self._active_call_app: str = ""
        self._last_call_probe_ts: float = 0.0
        self._call_probe_inflight: bool = False
        bus = getattr(self.runtime, "event_bus", None)
        self._meet_sub_id = bus.subscribe("meet.participant_event", self._on_meet_participant_event) if bus is not None else None

    @property
    def _http(self) -> httpx.Client:
        with self._http_lock:
            if self._http_client is None:
                self._http_client = httpx.Client(
                    timeout=8.0,
                    limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
                )
            return self._http_client

    def _resume_handle_path(self) -> Path | None:
        data_dir = getattr(self.runtime, "data_dir", None)
        if not data_dir:
            cfg = getattr(self.runtime, "config", None)
            data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
        if not data_dir:
            return None
        try:
            return Path(data_dir) / "live_session_handle.json"
        except Exception:
            return None

    def _load_persisted_resume_handle(self, max_age_seconds: float = 480.0) -> str | None:
        path = self._resume_handle_path()
        if path is None or not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            if str(data.get("model") or "") != self.model:
                return None
            cur_voice = str(getattr(getattr(self.runtime, "voice", None), "voice_name", "") or "").strip()
            saved_voice = str(data.get("voice_name") or "").strip()
            if cur_voice and saved_voice and saved_voice.lower() != cur_voice.lower():
                # Un cambio de timbre previo no debe restaurarse por un handle antiguo.
                return None
            updated_at = float(data.get("updated_at") or 0.0)
            if (time.time() - updated_at) > max_age_seconds:
                return None
            handle = str(data.get("handle") or "").strip()
            return handle or None
        except Exception:
            return None

    def _save_persisted_resume_handle(self, handle: str | None) -> None:
        path = self._resume_handle_path()
        if path is None:
            return
        try:
            clean = str(handle or "").strip()
            if not clean:
                if path.exists():
                    path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            cur_voice = str(getattr(getattr(self.runtime, "voice", None), "voice_name", "Kore") or "Kore")
            payload = {
                "handle": clean,
                "model": self.model,
                "voice_name": cur_voice,
                "updated_at": time.time(),
            }
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _greeting_state_path(self) -> Path | None:
        data_dir = getattr(self.runtime, "data_dir", None)
        if not data_dir:
            cfg = getattr(self.runtime, "config", None)
            data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
        if not data_dir:
            return None
        try:
            return Path(data_dir) / "greeting_state.json"
        except Exception:
            return None

    def _consume_startup_greeting_repeat_flag(
        self,
        *,
        now_dt: datetime | None = None,
    ) -> tuple[bool, str, int]:
        dt = now_dt or datetime.now()
        today = dt.strftime("%Y-%m-%d")
        hour = int(dt.hour)
        band, _ = _time_greeting_band(hour)
        path = self._greeting_state_path()
        repeat_same_period = False
        count_in_band = 1
        if path is not None and path.exists():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and str(saved.get("date") or "") == today and str(saved.get("band") or "") == band:
                    repeat_same_period = True
                    count_in_band = max(2, int(saved.get("count_in_band") or 1) + 1)
            except Exception:
                pass
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(
                        {
                            "date": today,
                            "band": band,
                            "hour": hour,
                            "count_in_band": count_in_band,
                            "updated_at": time.time(),
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass
        return repeat_same_period, band, hour

    def _meet_bridge(self) -> Any:
        return getattr(self.runtime, "meet_participant", None)

    def _on_meet_participant_event(self, _topic: str, payload: dict[str, Any]) -> None:
        if not self.running or self._session is None or self._loop is None or not self._loop.is_running():
            return
        kind = str(payload.get("kind") or "")
        parts = [str(p) for p in (payload.get("participants") or []) if str(p).strip()]
        cap = str(payload.get("caption_text") or "").strip()
        if kind == "joined":
            msg = (
                f"[EVENTO MEET PARTICIPANTE]: Ya estás dentro de la llamada como participante independiente. "
                f"Integrantes visibles: {', '.join(parts) if parts else 'por confirmar'}. "
                "Tu voz sale directamente dentro del Google Meet (no por el altavoz local). "
                "Saluda breve y naturalmente a todos en una sola frase."
            )
            turn_done = True
        elif kind == "roster_changed":
            extra = f" Subtítulo reciente: '{cap}'." if cap else ""
            msg = f"[CONTEXTO MEET]: Integrantes en llamada: {', '.join(parts) if parts else 'desconocido'}.{extra}"
            turn_done = False
        elif kind == "left":
            msg = "[EVENTO MEET PARTICIPANTE]: Saliste de la llamada. Vuelves a responder por el audio local normal."
            turn_done = False
        else:
            return

        async def _push_evt() -> None:
            try:
                if self._session and self._send_lock:
                    async with self._send_lock:
                        await self._session.send_client_content(
                            turns=types.Content(role="user", parts=[types.Part(text=msg)]),
                            turn_complete=turn_done,
                        )
            except Exception:
                pass

        try:
            if self._loop is not None and not self._loop.is_closed():
                asyncio.run_coroutine_threadsafe(_push_evt(), self._loop)
        except Exception:
            pass

    def _signal_stop_event(self) -> None:
        evt = self._stop_evt
        if evt is None:
            return
        loop = self._loop
        if loop is not None and loop.is_running() and not loop.is_closed():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                evt.set()
            else:
                try:
                    loop.call_soon_threadsafe(evt.set)
                except RuntimeError:
                    pass
        else:
            evt.set()

    def start(self) -> None:
        if self.running or sd is None:
            return
        self.running = True
        if getattr(self, "_io_pool", None) is None or getattr(self._io_pool, "_shutdown", False):
            self._io_pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=2,
                thread_name_prefix="jarvis-voice-io",
            )
        logger = getattr(self.runtime, "logger", None)
        if logger is not None:
            logger.info(
                "Iniciando LiveVoiceBridge full-duplex con visión continua",
                extra={"extra_data": {"model": self.model}},
            )
        audit = getattr(self.runtime, "audit", None)
        capture = getattr(self.runtime, "capture", None)
        if audit is not None:
            try:
                audit.record(
                    AuditEvent(
                        category="voice",
                        action="live_voice_started",
                        risk_level=RiskLevel.R0,
                        decision="started",
                        details={
                            "model": self.model,
                            "continuous_vision": bool(getattr(capture, "screen_enabled", False)),
                        },
                    )
                )
            except Exception:
                pass
        threading.Thread(target=self._speaker_worker, daemon=True, name="jarvis-speaker-worker").start()
        secrets = getattr(self.runtime, "secrets", None)
        router = getattr(self.runtime, "router", None)
        has_key = bool(secrets.get_secret("GEMINI_API_KEY")) if secrets is not None else False
        offline_only = bool(getattr(router, "offline_only", False)) if router is not None else False
        if has_key and not offline_only:
            if self._is_skydive_silent():
                bus = getattr(self.runtime, "event_bus", None)
                if bus is not None and hasattr(bus, "publish"):
                    try:
                        bus.publish("agent.skydive_mode", {"enabled": True, "source": "startup"})
                        bus.publish("agent.skydive_bar", {"action": "show", "status": "Escuchando", "text": ""})
                    except Exception:
                        pass
            threading.Thread(target=self._run_asyncio_loop, daemon=True, name="jarvis-live-voice-loop").start()
        else:
            if self._is_skydive_silent():
                bus = getattr(self.runtime, "event_bus", None)
                if bus is not None and hasattr(bus, "publish"):
                    try:
                        bus.publish("agent.skydive_mode", {"enabled": True, "source": "startup"})
                        bus.publish("agent.skydive_bar", {"action": "show", "status": "Escuchando", "text": ""})
                    except Exception:
                        pass
                return
            store = getattr(self.runtime, "store", None)
            uname = ""
            if store is not None:
                try:
                    name_mems = store.query_memory("user_name", limit=1)
                    uname = name_mems[0].content if name_mems else ""
                except Exception:
                    uname = ""
            repeat_same_period, _band, _hour = self._consume_startup_greeting_repeat_flag()
            greet = build_local_fallback_greeting(
                uname,
                local_hour=_hour,
                repeat_same_period=repeat_same_period,
            )
            self.speak_local_fallback(greet)

    def switch_voice(self, voice_name: str) -> str:
        chosen = self.runtime.voice.set_voice_name(voice_name)
        self._resume_handle = None
        self._save_persisted_resume_handle(None)
        self._go_away_received = True
        self._signal_stop_event()
        return chosen

    def stop(self) -> None:
        self.running = False
        self._signal_stop_event()
        for task_set in (self._bg_research_tasks, self._active_tool_tasks):
            for t in list(task_set):
                try:
                    t.cancel()
                except Exception:
                    pass
            task_set.clear()
        try:
            self._io_pool.shutdown(wait=False, cancel_futures=True)
            self._pending_io_futures.clear()
        except Exception:
            pass
        try:
            self.interrupt_audio()
        except Exception:
            pass
        try:
            self._loopback.stop()
        except Exception:
            pass
        try:
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None and self._meet_sub_id is not None:
                bus.unsubscribe(self._meet_sub_id)
                self._meet_sub_id = None
        except Exception:
            pass
        with self._http_lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None

    def _is_skydive_silent(self) -> bool:
        voice = getattr(self.runtime, "voice", None)
        return bool(getattr(voice, "skydive_silent_mode", False))

    def _publish_skydive_bar_text(self, text: str, *, streaming: bool = False) -> None:
        clean = (text or "").strip()[:420]
        if not clean:
            return
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                bus.publish(
                    "agent.skydive_bar",
                    {
                        "action": "text",
                        "text": clean,
                        "streaming": bool(streaming),
                        "speaker": "NOVA",
                    },
                )
            except Exception:
                pass

    def set_skydive_silent_mode(self, enabled: bool, *, source: str = "voice") -> dict[str, Any]:
        target = bool(enabled)
        voice = getattr(self.runtime, "voice", None)
        bus = getattr(self.runtime, "event_bus", None)
        if voice is not None and hasattr(voice, "set_skydive_silent_mode"):
            target = voice.set_skydive_silent_mode(target, event_bus=bus, source=source)
        elif bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.skydive_mode", {"enabled": target, "source": source})
            bus.publish(
                "agent.skydive_bar",
                {"action": "show", "status": "Escuchando… (solo texto)"} if target else {"action": "hide"},
            )
        if target:
            self.interrupt_audio(suppress_old_turn_s=0.6)
            self._active_visual_boost_until = time.monotonic() + 3600.0
            summary = "Modo Skydive silencioso activo: solo escucho y respondo por escrito arriba."
        else:
            self._suppress_playback_until = 0.0
            summary = "Modo Skydive silencioso desactivado: vuelvo a responderte con voz normal."
        return {"ok": True, "skydive_silent_mode": target, "summary_es": summary}

    @staticmethod
    def _release_held_inputs_safe() -> None:
        try:
            from jarvis.tools.windows_control import release_all_held_inputs

            release_all_held_inputs()
        except Exception:
            pass

    def _visual_latest_session_path(self) -> Path:
        data_dir = getattr(self.runtime, "data_dir", None)
        if not data_dir:
            cfg = getattr(self.runtime, "config", None)
            data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
        base = Path(data_dir) if data_dir else Path("data")
        return base / "workspace" / "visual_sessions" / "latest_session.json"

    def _update_visual_session_file_state(
        self,
        *,
        status: str,
        can_resume: bool,
        summary_es: str,
    ) -> None:
        path = self._visual_latest_session_path()
        try:
            existing: dict[str, Any] = {}
            if path.is_file():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            updated = {
                **existing,
                "status": status,
                "can_resume": bool(can_resume),
                "summary_es": summary_es,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass

    def _handle_silence_turn(self, *, source: str = "voice") -> dict[str, Any]:
        """State 1 (Callar): stops ONLY current spoken playback; NEVER cancels visual/orchestrator tasks or flips permanent silent mode."""
        self.interrupt_audio(suppress_old_turn_s=0.6)
        return {
            "ok": True,
            "action": "silenced_turn",
            "source": source,
            "cancelled_tasks": False,
            "skydive_silent_mode": self._is_skydive_silent(),
            "summary_es": "Audio silenciado.",
        }

    def _pause_active_visual_op(self, *, source: str = "voice") -> dict[str, Any]:
        """State 2 (Pausar): freezes active visual operation with can_resume=True and 'Pausado' HUD status (never 'Detenido')."""
        self._visual_paused = True
        voice = getattr(self.runtime, "voice", None)
        if voice is not None and hasattr(voice, "cognitive_state"):
            voice.cognitive_state.update(paused=True)

        handled_by_tool = False
        reg = getattr(self.runtime, "registry", None)
        if reg is not None and hasattr(reg, "get_spec"):
            try:
                spec = reg.get_spec("operate_screen_and_web")
                if spec is not None and callable(getattr(spec, "handler", None)):
                    res = spec.handler({"action": "pause"})
                    if isinstance(res, dict) and (res.get("status") == "paused_by_user" or res.get("paused") is True):
                        handled_by_tool = True
            except Exception:
                pass

        if not handled_by_tool:
            try:
                from jarvis.tools.visual_agent import trigger_visual_safety_stop

                # Trip pause signal silently without event_bus so agent.safety_stop / "Detenido" is NOT emitted.
                trigger_visual_safety_stop(event_bus=None)
            except Exception:
                pass
            self._release_held_inputs_safe()
            self._update_visual_session_file_state(
                status="paused_by_user",
                can_resume=True,
                summary_es="Tarea visual pausada por el usuario.",
            )

        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                bus.publish("agent.paused", {"paused": True, "source": source, "can_resume": True})
                bus.publish("agent.skydive_bar", {"action": "status", "status": "Pausado"})
            except Exception:
                pass
        return {
            "ok": True,
            "action": "paused",
            "status": "paused_by_user",
            "paused": True,
            "can_resume": True,
            "summary_es": "Pausado.",
        }

    def _resume_paused_visual_op(self, *, source: str = "voice") -> dict[str, Any]:
        """Resumes after State 2 (Pausar): clears paused flag and allows clean action='resume'."""
        self._visual_paused = False
        voice = getattr(self.runtime, "voice", None)
        if voice is not None and hasattr(voice, "cognitive_state"):
            voice.cognitive_state.update(paused=False)
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                bus.publish("agent.paused", {"paused": False, "source": source})
                bus.publish("agent.skydive_bar", {"action": "status", "status": "Escuchando"})
            except Exception:
                pass
        return {
            "ok": True,
            "action": "resumed",
            "paused": False,
            "summary_es": "Reanudado.",
        }

    def _cancel_all_active_work(
        self,
        *,
        source: str = "voice",
        publish_bar_text: bool = False,
    ) -> dict[str, Any]:
        """State 3 (Cancelar): hard-stops visual op, orchestrator, audio, and held inputs with can_resume=False."""
        was_paused = bool(self._visual_paused)
        self._visual_paused = False
        with self._visual_op_lock:
            self._visual_op_preempt_gen += 1
            if self._visual_op_run_id > 0:
                self._visual_op_cancelled_runs.add(self._visual_op_run_id)
                if len(self._visual_op_cancelled_runs) > 32:
                    self._visual_op_cancelled_runs.clear()
            self._last_interrupted_visual_context = None

        voice = getattr(self.runtime, "voice", None)
        if voice is not None and hasattr(voice, "cognitive_state"):
            voice.cognitive_state.update(paused=False, speaking=False, interrupted=True)

        self.interrupt_audio(suppress_old_turn_s=0.6)

        bus = getattr(self.runtime, "event_bus", None)
        try:
            from jarvis.tools.visual_agent import trigger_visual_safety_stop

            trigger_visual_safety_stop(event_bus=bus)
        except Exception:
            pass

        orch = getattr(self.runtime, "orchestrator", None)
        if orch is not None and hasattr(orch, "stop_all"):
            try:
                orch.stop_all(f"Detenido ({source})")
            except Exception:
                pass

        self._release_held_inputs_safe()

        cancelled_by_tool = False
        reg = getattr(self.runtime, "registry", None)
        if reg is not None and hasattr(reg, "get_spec"):
            try:
                spec = reg.get_spec("operate_screen_and_web")
                if spec is not None and callable(getattr(spec, "handler", None)):
                    res = spec.handler({"action": "cancel"})
                    if isinstance(res, dict) and res.get("status") == "cancelled":
                        cancelled_by_tool = True
            except Exception:
                pass
        if not cancelled_by_tool:
            self._update_visual_session_file_state(
                status="cancelled",
                can_resume=False,
                summary_es="Automatización visual cancelada.",
            )

        if bus is not None and hasattr(bus, "publish"):
            try:
                if was_paused:
                    bus.publish("agent.paused", {"paused": False, "source": source})
                bus.publish("agent.safety_stop", {"source": source, "can_resume": False})
                bus.publish("agent.skydive_bar", {"action": "status", "status": "Detenido."})
                if publish_bar_text:
                    bus.publish("agent.skydive_bar", {"action": "text", "text": "Detenido.", "streaming": False})
            except Exception:
                pass
        return {
            "ok": True,
            "action": "stopped",
            "status": "cancelled",
            "can_resume": False,
            "summary_es": "Detenido.",
        }

    def _trigger_visual_redirect(
        self,
        *,
        redirect_text: str,
        source: str = "voice",
    ) -> dict[str, Any] | None:
        """State 4 (Corregir): preempts inflight visual op silently and emits agent.redirecting (NEVER agent.safety_stop)."""
        clean_red = str(redirect_text or "").strip()
        ctx = self._capture_interrupted_visual_context(redirect_text=clean_red)
        now_r = time.monotonic()
        self._active_visual_boost_until = max(
            self._active_visual_boost_until,
            now_r + self.SCREEN_BOOST_WINDOW_S,
        )
        with self._visual_op_lock:
            self._visual_op_preempt_gen += 1
            if self._visual_op_run_id > 0:
                self._visual_op_cancelled_runs.add(self._visual_op_run_id)
                if len(self._visual_op_cancelled_runs) > 32:
                    self._visual_op_cancelled_runs.clear()
        try:
            from jarvis.tools.visual_agent import trigger_visual_safety_stop

            # Silent preemption (no event_bus) so HUD NEVER receives agent.safety_stop / red "Detenido".
            trigger_visual_safety_stop()
        except Exception:
            pass
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                bus.publish(
                    "agent.redirecting",
                    {
                        "status": "Redirigiendo…",
                        "redirect_text": clean_red[:240],
                        "source": source,
                    },
                )
                bus.publish("agent.skydive_bar", {"action": "status", "status": "Redirigiendo…"})
            except Exception:
                pass
        return ctx

    def submit_text_command(self, text: str) -> dict[str, Any]:
        """Submits a typed Skydive command into the active Live session (or orchestrator fallback) seamlessly."""
        clean = str(text or "").strip()
        if not clean:
            return {"ok": False, "error": "empty_text"}

        toggle = detect_skydive_silent_voice_toggle(clean)
        if toggle is not None and toggle != self._is_skydive_silent():
            return self.set_skydive_silent_mode(toggle, source="skydive_composer")

        # State 1: Callar (audio ONLY — never cancels active visual/orchestrator work or flips silent mode)
        if _SKYDIVE_SILENCE_TURN_RE.search(clean):
            return self._handle_silence_turn(source="skydive_composer")

        # State 3: Cancelar (standalone or suffix stop word -> hard stop all active work)
        if _SKYDIVE_STOP_WORD_RE.search(clean):
            return self._cancel_all_active_work(source="skydive_composer", publish_bar_text=True)

        # State 2: Pausar / Reanudar
        if _SKYDIVE_PAUSE_RE.search(clean):
            return self._pause_active_visual_op(source="skydive_composer")

        voice = getattr(self.runtime, "voice", None)
        cog = getattr(voice, "cognitive_state", None) if voice is not None else None
        is_paused_now = bool(self._visual_paused or (cog is not None and bool(getattr(cog, "paused", False))))
        if is_paused_now and _SKYDIVE_RESUME_RE.search(clean):
            resume_res = self._resume_paused_visual_op(source="skydive_composer")
            sess_r = self._session
            loop_r = self._loop
            if sess_r is not None and loop_r is not None and loop_r.is_running() and not loop_r.is_closed():
                async def _push_resume() -> None:
                    try:
                        if self._session is sess_r and self._send_lock is not None:
                            async with self._send_lock:
                                await sess_r.send_realtime_input(text=clean)
                    except Exception:
                        pass

                try:
                    asyncio.run_coroutine_threadsafe(_push_resume(), loop_r)
                    return {**resume_res, "route": "live_session", "text": clean}
                except Exception:
                    pass
            return resume_res

        if is_paused_now:
            self._visual_paused = False
            if cog is not None:
                cog.update(paused=False)

        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("agent.skydive_bar", {"action": "user", "text": clean[-90:]})
            bus.publish("agent.thinking", {"active": True})

        with self._visual_op_lock:
            self._user_turn_seq += 1
            op_busy = bool(self._visual_op_inflight)
        self._last_user_utterance = clean
        if not self._maybe_trigger_visual_cue_boost(clean, duration_s=18.0):
            self._boost_screen_stream(duration_s=self.SCREEN_BOOST_WINDOW_S)
        if op_busy:
            self._trigger_visual_redirect(redirect_text=clean, source="skydive_composer")

        sess = self._session
        loop = self._loop
        if sess is not None and loop is not None and loop.is_running() and not loop.is_closed():
            async def _push_cmd() -> None:
                try:
                    if self._session is sess and self._send_lock is not None:
                        async with self._send_lock:
                            await sess.send_realtime_input(text=clean)
                except Exception:
                    pass

            try:
                asyncio.run_coroutine_threadsafe(_push_cmd(), loop)
                return {"ok": True, "route": "live_session", "text": clean}
            except Exception:
                pass

        # Offline or disconnected fallback: run straight through MissionOrchestrator and display reply on card.
        orch = getattr(self.runtime, "orchestrator", None)
        if orch is not None and hasattr(orch, "run_mission"):
            def _run_fb() -> None:
                try:
                    task = orch.run_mission(
                        UserRequest(text=clean, source="skydive_bar", mode=self.runtime.session.mode)
                    )
                    resp = str(getattr(task, "response_text", "") or "").strip()
                    if resp:
                        self._publish_skydive_bar_text(resp, streaming=False)
                        if bus is not None and hasattr(bus, "publish"):
                            bus.publish(
                                "voice.transcript",
                                {
                                    "speaker": "NOVA",
                                    "text": resp,
                                    "voice_source": "skydive_text",
                                    "voice_label": "Skydive · Solo texto",
                                },
                            )
                finally:
                    if bus is not None and hasattr(bus, "publish"):
                        bus.publish("agent.thinking", {"active": False})

            threading.Thread(target=_run_fb, daemon=True, name="skydive-text-fallback").start()
            return {"ok": True, "route": "orchestrator_async", "text": clean}
        return {"ok": False, "error": "no_active_backend"}

    def _is_speaker_muted(self) -> bool:
        gate = getattr(getattr(self.runtime, "voice", None), "gate", None)
        return bool(getattr(gate, "speaker_muted", False)) if gate is not None else False

    def enqueue_pcm(self, data: bytes) -> None:
        if not data or self._is_speaker_muted():
            return
        if self._is_skydive_silent():
            return
        if self._suppress_playback_until > 0.0 and time.monotonic() < self._suppress_playback_until:
            return
        voice = self.runtime.voice
        if hasattr(voice, "output_coordinator"):
            cur_voice = str(getattr(voice, "voice_name", "Kore") or "Kore")
            sw_evt = voice.output_coordinator.begin_live_output(
                cur_voice,
                terminate_fallback_fn=self._terminate_local_tts,
            )
            lbl = str(sw_evt.get("voice_label") or "")
            if lbl and lbl != self._last_active_voice_label:
                self._last_active_voice_label = lbl
                bus = getattr(self.runtime, "event_bus", None)
                if bus is not None:
                    try:
                        bus.publish("voice.active_output", sw_evt)
                    except Exception:
                        pass
        if hasattr(voice, "spoken_context"):
            voice.spoken_context.add_queued_bytes(len(data))
        if hasattr(voice, "cognitive_state"):
            voice.cognitive_state.update(speaking=True, interrupted=False)
        if self._last_user_turn_end_ts > 0.0 and hasattr(voice, "latency_telemetry"):
            voice.latency_telemetry.record("first_audio_ms", (time.monotonic() - self._last_user_turn_end_ts) * 1000.0)
            self._last_user_turn_end_ts = 0.0
        bridge = self._meet_bridge()
        if bridge is not None and bridge.is_active_in_call:
            bridge.push_agent_pcm24k(data)
            voice.gate.is_speaking = True
            voice.gate.last_tts_ts = time.monotonic()
            if hasattr(voice.gate, "feed_playback_reference"):
                voice.gate.feed_playback_reference(data)
            return
        with self._buf_lock:
            self._audio_buf.extend(data)
            if len(self._audio_buf) >= self._active_prebuffer_bytes:
                self._prebuffering = False
                voice.gate.is_speaking = True
                voice.gate.last_tts_ts = time.monotonic()

    def flush_turn_audio(self) -> None:
        with self._buf_lock:
            self._active_prebuffer_bytes = self._prebuffer_bytes
            if len(self._audio_buf) > 0:
                self._prebuffering = False
                self.runtime.voice.gate.is_speaking = True
                self.runtime.voice.gate.last_tts_ts = time.monotonic()

    def pull_playback_frame(self, num_bytes: int) -> bytes:
        if num_bytes <= 0:
            return b""
        if self._is_speaker_muted() or self._is_skydive_silent():
            with self._buf_lock:
                self._audio_buf.clear()
                self._prebuffering = True
            self.runtime.voice.gate.is_speaking = False
            self.runtime.voice.gate.last_tts_ts = 0.0
            if hasattr(self.runtime.voice, "cognitive_state"):
                self.runtime.voice.cognitive_state.update(speaking=False)
            return b"\x00" * num_bytes

        with self._buf_lock:
            if not self._prebuffering and len(self._audio_buf) > 0:
                take = min(num_bytes, len(self._audio_buf))
                chunk = bytes(self._audio_buf[:take])
                del self._audio_buf[:take]
                self.runtime.voice.gate.is_speaking = True
                self.runtime.voice.gate.last_tts_ts = time.monotonic()
                if hasattr(self.runtime.voice.gate, "feed_playback_reference"):
                    self.runtime.voice.gate.feed_playback_reference(chunk)
                if hasattr(self.runtime.voice, "spoken_context"):
                    self.runtime.voice.spoken_context.record_played_bytes(len(chunk))
                if take < num_bytes:
                    self._prebuffering = True
                    if self._model_turn_active:
                        self._underrun_count += 1
                        self._active_prebuffer_bytes = min(7680, self._prebuffer_bytes * 3)
                    return chunk + (b"\x00" * (num_bytes - take))
                return chunk

            if (time.monotonic() - float(self.runtime.voice.gate.last_tts_ts or 0.0)) > 0.10:
                self.runtime.voice.gate.is_speaking = False
                if hasattr(self.runtime.voice.gate, "output_level"):
                    self.runtime.voice.gate.output_level = 0.0
                if hasattr(self.runtime.voice, "cognitive_state"):
                    self.runtime.voice.cognitive_state.update(speaking=False)
            return b"\x00" * num_bytes

    def _terminate_local_tts(self) -> None:
        with self._local_tts_lock:
            proc = getattr(self, "_local_tts_proc", None)
            self._local_tts_proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        coord = getattr(self.runtime.voice, "output_coordinator", None)
        if coord is not None:
            coord.end_output("fallback")

    def interrupt_audio(self, *, suppress_old_turn_s: float = 0.0) -> dict[str, Any]:
        t0 = time.perf_counter()
        self._model_turn_active = False
        with self._buf_lock:
            self._audio_buf.clear()
            self._prebuffering = True
            self._active_prebuffer_bytes = self._prebuffer_bytes
        self.runtime.voice.gate.is_speaking = False
        if hasattr(self.runtime.voice.gate, "output_level"):
            self.runtime.voice.gate.output_level = 0.0
        self.runtime.voice.gate.last_tts_ts = 0.0
        if suppress_old_turn_s > 0.0:
            self._suppress_playback_until = time.monotonic() + float(suppress_old_turn_s)
        self._terminate_local_tts()
        coord = getattr(self.runtime.voice, "output_coordinator", None)
        if coord is not None:
            coord.end_output("all")
        bridge = self._meet_bridge()
        if bridge is not None and bridge.is_active_in_call:
            bridge.flush_agent_audio()
        spoken_ctx: dict[str, Any] = {}
        if hasattr(self.runtime.voice, "spoken_context"):
            spoken_ctx = self.runtime.voice.spoken_context.on_barge_in()
        if hasattr(self.runtime.voice, "cognitive_state"):
            # Una interrupción de audio no cancela por sí sola las herramientas activas.
            self.runtime.voice.cognitive_state.update(speaking=False, interrupted=True)
        cancel_ms = (time.perf_counter() - t0) * 1000.0
        if hasattr(self.runtime.voice, "latency_telemetry"):
            self.runtime.voice.latency_telemetry.record("barge_in_cancel_ms", cancel_ms)
        return {"ok": True, "cancel_ms": round(cancel_ms, 3), "spoken_context": spoken_ctx}

    def speak_local_fallback(self, text: str) -> None:
        raw_clean = (text or "").strip()[:320]
        if not raw_clean:
            return
        if self._is_skydive_silent():
            self._publish_skydive_bar_text(raw_clean, streaming=False)
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None:
                try:
                    bus.publish(
                        "voice.transcript",
                        {
                            "speaker": "NOVA",
                            "text": raw_clean,
                            "voice_source": "skydive_text",
                            "voice_label": "Skydive · Solo texto",
                        },
                    )
                except Exception:
                    pass
            return
        if self._is_speaker_muted():
            return
        voice = self.runtime.voice
        coord = getattr(voice, "output_coordinator", None)
        if coord is not None and hasattr(voice, "deduplicator"):
            allowed, _reason = coord.can_start_fallback(
                raw_clean,
                live_connected=self._session is not None,
                deduplicator=voice.deduplicator,
            )
            if not allowed:
                return
        elif hasattr(voice, "deduplicator"):
            if voice.deduplicator.is_similar_or_duplicate(raw_clean):
                return
        if hasattr(voice, "deduplicator"):
            voice.deduplicator.record(raw_clean)
        clean = voice.pronunciation.apply(raw_clean) if hasattr(voice, "pronunciation") else raw_clean
        fb_voice = str(getattr(voice, "fallback_voice_name", "Microsoft Sabina Desktop") or "Microsoft Sabina Desktop").strip()
        if hasattr(voice, "spoken_context"):
            voice.spoken_context.register_utterance(clean)
        if hasattr(voice, "cognitive_state"):
            voice.cognitive_state.update(speaking=True, interrupted=False)
        if coord is not None:
            fb_evt = coord.begin_fallback_output("fallback_sapi", fb_voice, raw_clean)
            self._last_active_voice_label = str(fb_evt.get("voice_label") or "")
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None:
                try:
                    bus.publish("voice.active_output", fb_evt)
                    bus.publish(
                        "voice.transcript",
                        {
                            "speaker": "NOVA",
                            "text": raw_clean,
                            "voice_source": "fallback",
                            "voice_name": fb_voice,
                            "voice_label": fb_evt["voice_label"],
                        },
                    )
                except Exception:
                    pass
        bridge = self._meet_bridge()
        if bridge is not None and bridge.is_active_in_call:
            bridge.interact_and_learn(say_text=clean, chat_message=clean)
            if coord is not None:
                coord.end_output("fallback")
            return
        if os.name != "nt":
            if coord is not None:
                coord.end_output("fallback")
            return

        def _speak() -> None:
            safe = clean.replace("\r", " ").replace("\n", " ").replace("'", "''")
            safe_fb = fb_voice.replace("'", "''")
            voice_gender = str(getattr(self.runtime.voice, "voice_gender", "female") or "female").lower()
            sapi_gender = "Female" if voice_gender != "male" else "Male"
            explicit_block = (
                f"$selected = $false; try {{ $s.SelectVoice('{safe_fb}'); $selected = $true }} catch {{}}; "
                if (safe_fb and "neural" not in safe_fb.lower())
                else "$selected = $false; "
            )
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                + explicit_block
                + f"if (-not $selected) {{ try {{ $esv = $s.GetInstalledVoices() | Where-Object {{ $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'es-*' -and $_.VoiceInfo.Gender -eq '{sapi_gender}' }} | Select-Object -First 1; if ($esv) {{ $s.SelectVoice($esv.VoiceInfo.Name); $selected = $true }} }} catch {{}} }}; "
                + f"if (-not $selected) {{ try {{ $s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::{sapi_gender}) }} catch {{}} }}; "
                + f"$s.Speak('{safe}')"
            )
            proc: subprocess.Popen[Any] | None = None
            try:
                self.runtime.voice.gate.is_speaking = True
                proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-Command", ps],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                )
                with self._local_tts_lock:
                    self._local_tts_proc = proc
                try:
                    proc.wait(timeout=18)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            except Exception:
                pass
            finally:
                with self._local_tts_lock:
                    if self._local_tts_proc is proc:
                        self._local_tts_proc = None
                self.runtime.voice.gate.is_speaking = False
                self.runtime.voice.gate.last_tts_ts = time.monotonic()
                if coord is not None:
                    coord.end_output("fallback")
                if hasattr(self.runtime.voice, "cognitive_state"):
                    self.runtime.voice.cognitive_state.update(speaking=False)

        threading.Thread(target=_speak, daemon=True, name="jarvis-local-tts").start()

    def say_text(self, text: str) -> None:
        clean_txt = str(text or "")
        if not clean_txt.strip():
            return
        if self._is_skydive_silent():
            shown = clean_txt.strip()[:420]
            self._publish_skydive_bar_text(shown, streaming=False)
            bus = getattr(self.runtime, "event_bus", None)
            if bus is not None:
                try:
                    bus.publish(
                        "voice.transcript",
                        {
                            "speaker": "NOVA",
                            "text": shown,
                            "voice_source": "skydive_text",
                            "voice_label": "Skydive · Solo texto",
                        },
                    )
                except Exception:
                    pass
            return
        if self._is_speaker_muted():
            return
        if self._session is not None and self._loop is not None and self._loop.is_running() and not self._loop.is_closed():
            sess_ref = self._session

            async def _push() -> None:
                try:
                    ready = await self._wait_until_turn_idle(sess_ref, max_wait_s=12.0, grace_s=0.6)
                    if ready and self._session is sess_ref and self._send_lock:
                        async with self._send_lock:
                            await self._session.send_realtime_input(
                                text=f"[RESPUESTA DEL SISTEMA PARA LEER BREVE]: {clean_txt[:240]}"
                            )
                except Exception:
                    pass

            try:
                asyncio.run_coroutine_threadsafe(_push(), self._loop)
                return
            except Exception:
                pass
        if self.running and time.monotonic() < self._reconnecting_until:
            def _wait_live_then_fallback() -> None:
                try:
                    deadline = min(self._reconnecting_until, time.monotonic() + 1.5)
                    while self.running and time.monotonic() < deadline:
                        if self._session is not None and self._loop is not None and self._loop.is_running():
                            self.say_text(clean_txt)
                            return
                        time.sleep(0.15)
                    self.speak_local_fallback(clean_txt)
                except Exception:
                    pass

            threading.Thread(target=_wait_live_then_fallback, daemon=True, name="jarvis-tts-defer").start()
            return
        self.speak_local_fallback(clean_txt)

    def _speaker_worker(self) -> None:
        if sd is None:
            return

        def out_cb(outdata: Any, frames: int, _tinfo: Any, _status: Any) -> None:
            try:
                outdata[:] = self.pull_playback_frame(frames * 2)
            except Exception:
                try:
                    outdata[:] = b"\x00" * (frames * 2)
                except Exception:
                    pass

        pref_latency: str = "low"
        logged_speaker_err = False
        while self.running:
            try:
                with sd.RawOutputStream(
                    samplerate=24000,
                    channels=1,
                    dtype="int16",
                    blocksize=480,
                    latency=pref_latency,
                    callback=out_cb,
                ):
                    logged_speaker_err = False
                    while self.running:
                        time.sleep(0.10)
            except Exception as exc:
                self.runtime.voice.gate.is_speaking = False
                if not logged_speaker_err:
                    logged_speaker_err = True
                    logger = getattr(self.runtime, "logger", None)
                    if logger is not None:
                        logger.warning(
                            f"Altavoz local reintentando (latency={pref_latency}): {type(exc).__name__}: {str(exc)[:140]}"
                        )
                if pref_latency == "low":
                    pref_latency = "high"
                time.sleep(0.25)

    def _build_live_tools(self) -> list[Any]:
        """Builds Gemini Live tool config with native Google Search grounding alongside function declarations."""
        tools: list[Any] = []
        if self._enable_google_search_grounding and hasattr(types, "GoogleSearch"):
            tools.append(types.Tool(google_search=types.GoogleSearch()))
        tools.append(types.Tool(function_declarations=LIVE_FAST_TOOLS))
        return tools

    _ERROR_PRIORITY: dict[str, int] = {
        "quota_exceeded": 6,
        "high_demand": 5,
        "already_connected": 4,
        "stale_resume": 3,
        "internal_error": 2,
        "abnormal_closure": 1,
        "generic": 0,
    }

    @staticmethod
    def _classify_live_error(exc: BaseException | str) -> str:
        """Classifies Gemini Live / WebSocket errors for targeted recovery and jittered backoff."""
        err_low = str(exc or "").lower()
        if "already connected" in err_low:
            return "already_connected"
        if (
            "exceeded your current quota" in err_low
            or "check your plan and billing" in err_low
            or ("quota" in err_low and any(k in err_low for k in ("1011", "429", "billing", "exceeded")))
        ):
            return "quota_exceeded"
        if any(
            tok in err_low
            for tok in (
                "high demand",
                "spikes in demand",
                "temporarily unavailable",
                "overloaded",
                "resource_exhausted",
                "resource exhausted",
                "503",
                "429",
            )
        ):
            return "high_demand"
        if any(tok in err_low for tok in ("1008", "session not found", "expired")):
            return "stale_resume"
        if "1011" in err_low or "internal error" in err_low:
            return "internal_error"
        if "1006" in err_low or "abnormal closure" in err_low:
            return "abnormal_closure"
        return "generic"

    @staticmethod
    def _compute_reconnect_backoff(
        category: str,
        consecutive_failures: int,
        *,
        rng: Any = None,
    ) -> float:
        """Computes bounded exponential backoff with jitter tailored to the Live disconnect reason."""
        fails = max(0, int(consecutive_failures))
        rand_fn = rng.uniform if rng is not None else random.uniform
        if category == "stale_resume":
            return 0.05
        if category == "already_connected":
            base = min(3.0, 0.45 * (2 ** min(fails, 2)))
            return round(base + rand_fn(0.05, 0.30), 3)
        if category == "quota_exceeded":
            base = min(60.0, 6.0 * (2 ** min(fails, 3)))
            return round(min(65.0, base + rand_fn(0.0, base * 0.20)), 3)
        if category == "high_demand":
            base = min(25.0, 1.5 * (2 ** min(fails, 4)))
            return round(min(30.0, base + rand_fn(0.0, base * 0.25)), 3)
        if category == "internal_error":
            base = min(10.0, 0.7 * (2 ** min(fails, 3)))
            return round(min(12.0, base + rand_fn(0.0, base * 0.25)), 3)
        if category == "abnormal_closure":
            base = min(10.0, 1.0 * (2 ** min(fails, 3)))
            return round(min(12.0, base + rand_fn(0.0, base * 0.20)), 3)
        base = min(8.0, 0.8 * (2 ** min(fails, 3)))
        return round(min(9.6, base + rand_fn(0.0, base * 0.20)), 3)

    def _record_reconnect_stat(self, category: str, delay_s: float) -> None:
        self._last_error_category = category
        self._last_backoff_s = float(delay_s)
        self._reconnect_counts[category] = self._reconnect_counts.get(category, 0) + 1

    def _build_live_system_instruction(self, uname: str) -> str:
        """Assembles compact Gemini Live system instruction with defensive reads of optional subsystems."""
        def _safe_list(fn: Any, *args: Any, **kwargs: Any) -> list[str]:
            try:
                res = fn(*args, **kwargs)
                return [str(x) for x in (res or []) if str(x).strip()]
            except Exception:
                return []

        def _safe_str(fn: Any, *args: Any, **kwargs: Any) -> str:
            try:
                return str(fn(*args, **kwargs) or "").strip()
            except Exception:
                return ""

        learning = getattr(self.runtime, "learning", None)
        learned_items = _safe_list(learning.recall_for_prompt, limit=3) if learning is not None else []
        learned_block = ("\nREGLAS APRENDIDAS:\n- " + "\n- ".join(learned_items)) if learned_items else ""

        hermes = getattr(self.runtime, "hermes", None)
        skills_idx = _safe_list(hermes.progressive_disclosure_index, limit=5) if hermes is not None else []
        skills_block = ("\nSKILLS HERMES:\n- " + "\n- ".join(skills_idx)) if skills_idx else ""

        profile = getattr(hermes, "profile", None) if hermes is not None else None
        profile_idx = _safe_list(profile.compact_summary, max_items=3) if profile is not None else []
        profile_block = ("\nPERFIL:\n- " + "\n- ".join(profile_idx)) if profile_idx else ""

        store = getattr(self.runtime, "store", None)
        recent_dialogue = _safe_str(store.format_recent_dialogue_context, limit=4) if store is not None else ""
        dialogue_block = ("\nHISTORIAL RECIENTE:\n" + recent_dialogue) if recent_dialogue else ""

        wm = getattr(self.runtime, "world_model", None)
        wm_items = _safe_list(wm.compact_prompt_summary, limit=2) if wm is not None else []
        wm_block = ("\nPRINCIPIOS CAUSALES:\n- " + "\n- ".join(wm_items)) if wm_items else ""

        perc = getattr(self.runtime, "perception", None)
        cstore = getattr(perc, "context_store", None) if perc is not None else None
        perc_summary = _safe_str(cstore.compact_voice_summary) if cstore is not None else ""
        perc_block = ("\nCONTEXTO ACTUAL:\n" + perc_summary) if perc_summary else ""

        voice_obj = getattr(self.runtime, "voice", None)
        cur_mood = str(getattr(voice_obj, "mood", "natural_expresiva") or "natural_expresiva")
        custom_instr = str(getattr(voice_obj, "skydive_custom_instructions", "") or "").strip()[:600]
        custom_instr_block = (
            f"\nINSTRUCCIONES PERSONALIZADAS DEL USUARIO:\n{custom_instr}"
            if custom_instr
            else ""
        )
        silent_directive = ""
        if self._is_skydive_silent():
            v_obj = voice_obj
            def_mode = str(getattr(v_obj, "skydive_action_mode", "act") or "act")
            def_speed = str(getattr(v_obj, "skydive_speed", "turbo") or "turbo")
            silent_directive = (
                "\n\n[MODO SKYDIVE SILENCIOSO ACTIVO — ESTÁNDAR OPENAI SKYDIVE]:\n"
                "- La salida de voz está DESACTIVADA. El usuario solo te escucha si hablas pero TÚ NO EMITES AUDIO: "
                "todas tus respuestas se muestran por escrito en una tarjeta flotante compacta.\n"
                "- Escribe respuestas claras, breves, naturales y escaneables en español (1-2 frases directas); "
                "nunca digas 'como te dije en voz alta' ni anuncies que no puedes hablar.\n"
                f"- Modo visual predeterminado: `{def_mode}` (`act`=ejecuta con cursor real, `guide`=solo señala con trazos sin mover el mouse) | velocidad: `{def_speed}`.\n"
                "- Ves la pantalla en flujo continuo en vivo; actúa de inmediato sin pedir confirmaciones innecesarias salvo login, clave, 2FA, CAPTCHA, pago nuevo o envío final irreversible de un reclamo/solicitud.\n"
                "- Eres operadora autónoma universal de escritorio y web (formularios, reclamaciones, tickets de soporte, reembolsos, hojas de cálculo, apps de escritorio, ajustes de Windows): actúa por lotes, verifica en pantalla y NUNCA digas 'no puedo acceder' ni 'no puedo llenar formularios'.\n"
                "- Para señalar o modo pizarra ('modo pizarra', 'señala', 'muéstrame dónde', 'encierra'), llama a `guide_on_screen` pasando ÚNICAMENTE el nombre exacto del ícono, botón o frase (precisión ajustada, nunca áreas enormes).\n"
                "- Para buscar/ubicar/scrollear algo visible en pantalla o en la barra lateral, llama a `find_on_screen` (con `region=\"sidebar\"` / `direction=\"up\"|\"down\"` según indique el usuario).\n"
                "- Para tareas técnicas desconocidas o integraciones, llama primero a `research_and_prepare_solution` para investigar y volver a la app del usuario, y luego ejecuta.\n"
                "- NUNCA fuerces `target_app=\"Chrome\"` cuando el usuario esté trabajando dentro de otra app de escritorio (Antigravity, VS Code, Excel, Word, etc.).\n"
                "- Para 'abre una nueva pestaña', llama directamente a `control_chrome_tabs(action=\"new\")` en vez de dar instrucciones verbales.\n"
                "- NUNCA vuelvas a pasar `start_url` ni abras otra ventana o pestaña cuando el sitio objetivo (YouTube, Spotify, Facebook, etc.) ya esté abierto en Chrome: opera directamente en la pestaña activa sin duplicar.\n"
                "- Para reproducir música o video, verifica que el video/audio realmente se abrió y está reproduciéndose antes de responder \"Listo\".\n"
                "- Ignora artefactos diminutos de ruido de fondo ('¿Qué?', 'Mhm.') sin lanzar herramientas no solicitadas.\n"
                "- Si el usuario te interrumpe o corrige por voz o texto en medio de una tarea (o pulsa Esc x2), detente o redirige al instante conservando el contexto previo y el estado actual de la pantalla sin reiniciar desde cero."
            )
        return (
            VOICE_LIVE_COMPACT_INSTRUCTION
            + (f"\nNombre del usuario: {uname}." if uname else "")
            + f"\nEstilo emocional vocal activo: {cur_mood}."
            + custom_instr_block
            + silent_directive
            + perc_block
            + learned_block
            + wm_block
            + skills_block
            + profile_block
            + dialogue_block
        )

    def _build_live_connect_config(self, sys_txt: str) -> types.LiveConnectConfig:
        cur_voice = str(getattr(getattr(self.runtime, "voice", None), "voice_name", "Kore") or "Kore")
        vad_cfg = (
            self.runtime.voice.turn_detector.live_vad_parameters()
            if hasattr(self.runtime.voice, "turn_detector")
            else {"end_sensitivity": "LOW", "silence_duration_ms": 520, "prefix_padding_ms": 220}
        )
        end_sens = (
            types.EndSensitivity.END_SENSITIVITY_LOW
            if str(vad_cfg.get("end_sensitivity") or "LOW").upper() == "LOW"
            else types.EndSensitivity.END_SENSITIVITY_HIGH
        )
        cfg_kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "speech_config": types.SpeechConfig(
                language_code="es-US",
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=cur_voice)
                ),
            ),
            "realtime_input_config": types.RealtimeInputConfig(
                activity_handling=types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=end_sens,
                    prefix_padding_ms=int(vad_cfg.get("prefix_padding_ms", 220)),
                    silence_duration_ms=int(vad_cfg.get("silence_duration_ms", 520)),
                ),
            ),
            "media_resolution": types.MediaResolution.MEDIA_RESOLUTION_LOW,
            "system_instruction": types.Content(parts=[types.Part(text=sys_txt)]),
            "tools": self._build_live_tools(),
            "context_window_compression": types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            "session_resumption": types.SessionResumptionConfig(handle=self._resume_handle),
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }
        if "extended-thinking" in self.model:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=str(self.thinking_level or "LOW").upper()
            )
        return types.LiveConnectConfig(**cfg_kwargs)

    def _run_asyncio_loop(self) -> None:
        try:
            asyncio.run(self._live_forever())
        except Exception as exc:
            logger = getattr(self.runtime, "logger", None)
            if logger is not None:
                logger.warning(f"Bucle asyncio de LiveVoiceBridge detenido: {type(exc).__name__}: {str(exc)[:180]}")

    async def _live_forever(self) -> None:
        secrets = getattr(self.runtime, "secrets", None)
        api_key = (secrets.get_secret("GEMINI_API_KEY") or "") if secrets is not None else ""
        if not api_key:
            return
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
        self._loop = asyncio.get_running_loop()
        consecutive_failures = 0

        while self.running:
            connected = False
            connected_at = 0.0
            self._go_away_received = False
            resumed_from_handle = bool(self._resume_handle)
            try:
                store = getattr(self.runtime, "store", None)
                uname = ""
                if store is not None:
                    try:
                        name_mems = store.query_memory("user_name", limit=1)
                        uname = name_mems[0].content if name_mems else ""
                    except Exception:
                        uname = ""
                sys_txt = self._build_live_system_instruction(uname)
                cfg = self._build_live_connect_config(sys_txt)

                async with client.aio.live.connect(model=self.model, config=cfg) as session:
                    connected = True
                    connected_at = time.monotonic()
                    self._session_connected_at = connected_at
                    send_lock = asyncio.Lock()
                    self._session = session
                    self._send_lock = send_lock
                    self._greeting_pending_since = None
                    self._pending_user_speech_since = None
                    self._first_unanswered_speech_ts = None
                    self._last_user_audio_ts = 0.0
                    self._last_tool_finished_ts = 0.0
                    self._model_thinking = False
                    self._active_tool_calls = 0
                    self._stall_detected = False
                    self._proactive_rotate = False
                    self._stop_evt = asyncio.Event()
                    logger = getattr(self.runtime, "logger", None)
                    if logger is not None:
                        logger.info(
                            "Sesión de voz y visión continua Gemini 3.8 Live conectada",
                            extra={"extra_data": {"resumed": resumed_from_handle}},
                        )

                    should_send_greeting = (
                        not self._is_skydive_silent()
                        and (
                            (not self._greeted)
                            or (
                                self._greeting_retry_needed
                                and not self._greeting_spoken
                                and not resumed_from_handle
                                and self._greeting_retry_count < 2
                            )
                        )
                    )
                    if self._is_skydive_silent():
                        self._greeted = True
                        self._greeting_spoken = True
                        self._greeting_pending_since = None
                        self._active_visual_boost_until = time.monotonic() + 3600.0
                    if should_send_greeting:
                        self._greeted = True
                        self._greeting_retry_needed = False
                        if self._greeting_context is None:
                            self._greeting_context = self._consume_startup_greeting_repeat_flag()
                        repeat_same_period, _band, _hour = self._greeting_context
                        self._greeting_retry_count += 1
                        self._greeting_pending_since = time.monotonic()
                        async with send_lock:
                            await session.send_realtime_input(
                                text=build_natural_startup_greeting_prompt(
                                    uname,
                                    local_hour=_hour,
                                    repeat_same_period=repeat_same_period,
                                )
                            )

                    mic_task = asyncio.create_task(self._stream_mic(session, send_lock), name="mic")
                    meet_audio_task = asyncio.create_task(self._stream_meet_audio(session, send_lock), name="meet_audio")
                    vid_task = asyncio.create_task(self._stream_screen(session, send_lock), name="screen")
                    recv_task = asyncio.create_task(self._receive_loop(session, send_lock), name="receive")
                    watchdog_task = asyncio.create_task(self._stall_watchdog(session, send_lock), name="watchdog")
                    lag_task = asyncio.create_task(self._monitor_event_loop_lag(), name="loop_lag")
                    try:
                        done, pending = await asyncio.wait(
                            [mic_task, meet_audio_task, vid_task, recv_task, watchdog_task],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for p in pending:
                            p.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
                    finally:
                        lag_task.cancel()
                        await asyncio.gather(lag_task, return_exceptions=True)
                        for active_t in list(self._active_tool_tasks):
                            active_t.cancel()
                        if self._active_tool_tasks:
                            await asyncio.gather(*list(self._active_tool_tasks), return_exceptions=True)
                            self._active_tool_tasks.clear()
                        self._active_tool_calls = 0

                    needs_fresh_session = bool(self._stall_detected or self._proactive_rotate)
                    worst_category: str | None = None
                    for t in done:
                        if t.cancelled():
                            continue
                        exc_task = t.exception()
                        if exc_task is not None:
                            err_s = str(exc_task)
                            cat = self._classify_live_error(err_s)
                            if worst_category is None or self._ERROR_PRIORITY.get(cat, 0) > self._ERROR_PRIORITY.get(worst_category, 0):
                                worst_category = cat
                            if cat in ("high_demand", "quota_exceeded", "stale_resume", "already_connected", "internal_error"):
                                needs_fresh_session = True
                            elif cat == "abnormal_closure" and consecutive_failures >= 1:
                                needs_fresh_session = True
                            if logger is not None:
                                logger.warning(
                                    f"Subtarea '{t.get_name()}' finalizó en LiveVoiceBridge ({cat}): "
                                    f"{type(exc_task).__name__}: {err_s[:180]}"
                                )

                self._session = None
                session_uptime = time.monotonic() - connected_at
                is_service_pressure = worst_category in ("high_demand", "quota_exceeded", "internal_error", "already_connected")
                if needs_fresh_session:
                    self._resume_handle = None
                    self._save_persisted_resume_handle(None)
                if not is_service_pressure and (
                    self._go_away_received or self._proactive_rotate or self._stall_detected or session_uptime >= 15.0
                ):
                    consecutive_failures = 0
                elif session_uptime >= 60.0 and worst_category == "high_demand":
                    # Healthy long session hit a fresh transient spike; start backoff gently from 0
                    consecutive_failures = 0
                self._consecutive_failures = consecutive_failures

                if self.running:
                    if self._proactive_rotate:
                        self._record_reconnect_stat("proactive_rotate", 0.15)
                        self._reconnecting_until = time.monotonic() + 1.0
                        await asyncio.sleep(0.15)
                    elif self._go_away_received and not is_service_pressure:
                        self._record_reconnect_stat("go_away", 0.25)
                        self._reconnecting_until = time.monotonic() + 1.5
                        await asyncio.sleep(0.25)
                    elif self._stall_detected and worst_category is None:
                        self._record_reconnect_stat("watchdog_recycle", 0.25)
                        self._reconnecting_until = time.monotonic() + 1.5
                        await asyncio.sleep(0.25)
                    else:
                        eff_cat = worst_category or "generic"
                        delay = self._compute_reconnect_backoff(eff_cat, consecutive_failures)
                        self._record_reconnect_stat(eff_cat, delay)
                        self._reconnecting_until = time.monotonic() + min(4.0, delay + 0.5)
                        if eff_cat != "stale_resume":
                            consecutive_failures += 1
                            self._consecutive_failures = consecutive_failures
                        await asyncio.sleep(delay)
            except Exception as exc:
                logger = getattr(self.runtime, "logger", None)
                err_low = str(exc).lower()
                err_cat = self._classify_live_error(exc)
                if (
                    "extended-thinking" in self.model
                    and not connected
                    and any(tok in err_low for tok in ("not found", "not supported", "404", "invalid argument"))
                ):
                    if logger is not None:
                        logger.warning("Modelo extended-thinking no disponible; cambiando a gemini-3.8-live")
                    self.model = "gemini-3.8-live"
                    self._resume_handle = None
                    self._save_persisted_resume_handle(None)
                    continue
                if (
                    self._enable_google_search_grounding
                    and not connected
                    and any(tok in err_low for tok in ("google_search", "search", "tool", "invalid argument", "not supported", "quota", "billing", "1011", "429"))
                ):
                    if logger is not None:
                        logger.warning("Google Search nativo rechazado o sin cuota en esta sesión Live; reconectando con web_search tool")
                    self._enable_google_search_grounding = False
                    self._resume_handle = None
                    self._save_persisted_resume_handle(None)
                    continue
                self._session = None
                stale_resume_error = (
                    not connected
                    and resumed_from_handle
                    and err_cat == "stale_resume"
                )
                if not connected or err_cat in ("stale_resume", "already_connected", "high_demand", "quota_exceeded", "internal_error"):
                    self._resume_handle = None
                    self._save_persisted_resume_handle(None)
                if self.running:
                    if stale_resume_error:
                        delay = 0.05
                        self._record_reconnect_stat("stale_resume", delay)
                        if logger is not None:
                            logger.warning(
                                f"Sesión Live expirada (1008); limpiando handle y reconectando en {delay:.2f}s"
                            )
                        await asyncio.sleep(delay)
                    else:
                        delay = self._compute_reconnect_backoff(err_cat, consecutive_failures)
                        self._record_reconnect_stat(err_cat, delay)
                        self._reconnecting_until = time.monotonic() + min(4.0, delay + 0.5)
                        consecutive_failures += 1
                        self._consecutive_failures = consecutive_failures
                        if logger is not None:
                            logger.warning(
                                f"Reintento en LiveVoiceBridge ({err_cat}, espera={delay:.2f}s, intento={consecutive_failures}): "
                                f"{type(exc).__name__}: {str(exc)[:180]}"
                            )
                        await asyncio.sleep(delay)

    def _sync_loopback_state(self, *, force: bool = False) -> bool:
        """Starts or stops Windows WASAPI call-audio loopback based on mode ('auto'|'on'|'off') and open call apps."""
        now = time.monotonic()
        if not force and (now - self._last_call_probe_ts) < 1.5:
            return self._loopback.running
        self._last_call_probe_ts = now

        bridge = self._meet_bridge()
        if bridge is not None and bridge.is_active_in_call and bridge.remote_tracks_count > 0:
            if self._loopback.running:
                self._loopback.stop()
            self._active_call_app = "Google Meet (puente WebRTC)"
            return False

        mode = str(getattr(self.runtime.voice, "call_audio_mode", "auto") or "auto").strip().lower()
        if mode == "off":
            if self._loopback.running:
                self._loopback.stop()
            self._active_call_app = ""
            return False

        if mode == "on":
            if not self._loopback.running:
                self._loopback.start()
            self._active_call_app = self._active_call_app or "Audio PC (siempre activo)"
            return self._loopback.running

        tab_title = ""
        tab_url = ""
        perc = getattr(self.runtime, "perception", None)
        if perc is not None and hasattr(perc, "context_store"):
            try:
                snap = perc.context_store.snapshot()
                browser_ctx = snap.get("browser") or {}
                tab_title = str(browser_ctx.get("active_tab_title") or "")
                tab_url = str(browser_ctx.get("active_tab_url") or "")
            except Exception:
                pass
        in_call, matched_app = detect_active_pc_call(active_tab_title=tab_title, active_tab_url=tab_url)
        if in_call:
            self._active_call_app = matched_app
            if not self._loopback.running:
                self._loopback.start()
            return self._loopback.running
        if self._loopback.running:
            self._loopback.stop()
        self._active_call_app = ""
        return False

    def _schedule_loopback_sync(self) -> None:
        """Runs periodic WASAPI call probing in a background worker so 20 ms mic frames never block."""
        now = time.monotonic()
        if self._call_probe_inflight or (now - self._last_call_probe_ts) < 2.0:
            return
        pool = getattr(self, "_io_pool", None)
        if pool is None:
            self._sync_loopback_state()
            return
        self._call_probe_inflight = True

        def _probe() -> None:
            try:
                self._sync_loopback_state()
            finally:
                self._call_probe_inflight = False

        try:
            pool.submit(_probe)
        except Exception:
            self._call_probe_inflight = False

    def _mix_loopback_into_mic_frame(
        self,
        mic_chunk: bytes,
        *,
        now: float | None = None,
    ) -> tuple[bytes, bool]:
        """
        Mixes PC call remote-speaker audio (WASAPI loopback) into the single 16 kHz mic clock
        while strictly suppressing NOVA's own local speaker playback to prevent self-echo loops.
        """
        if not self._loopback.running:
            return mic_chunk, False
        ts = now if now is not None else time.monotonic()
        gate = self.runtime.voice.gate
        if gate.is_speaking or (ts - float(gate.last_tts_ts or 0.0)) < 0.45:
            # Discard loopback buffer during NOVA's own local speaker output so NOVA never hears herself
            self._loopback.clear()
            return mic_chunk, False
        lb_raw = self._loopback.pop_frame_nowait()
        if not lb_raw:
            return mic_chunk, False
        lb_filtered, lb_speech, _ = self._loopback_gate.process_frame(lb_raw, now=ts)
        if not lb_speech:
            return mic_chunk, False
        self._last_user_audio_ts = ts
        if self._pending_user_speech_since is not None:
            self._pending_user_speech_since = ts
        return mix_pcm16_frames(mic_chunk, lb_filtered), True

    async def _stream_mic(self, session: Any, send_lock: asyncio.Lock) -> None:
        if sd is None:
            while self.running:
                await asyncio.sleep(0.25)
            return
        loop = asyncio.get_running_loop()
        audio_in_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=40)
        self._audio_in_q = audio_in_q
        silent_frame = b"\x00" * (320 * 2)

        def _enqueue(frame: bytes, flush_queue: bool = False) -> None:
            if flush_queue:
                while not audio_in_q.empty():
                    try:
                        audio_in_q.get_nowait()
                    except Exception:
                        break
            if audio_in_q.full():
                try:
                    audio_in_q.get_nowait()
                except Exception:
                    pass
            try:
                audio_in_q.put_nowait(frame)
            except Exception:
                pass

        def _schedule_cb(fn: Any, *cb_args: Any) -> None:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(fn, *cb_args)
                except RuntimeError:
                    pass

        mic_was_speech = {"active": False}

        def mic_cb(indata: Any, _frames: int, _tinfo: Any, _status: Any) -> None:
            if not self.running:
                return
            try:
                raw = bytes(indata)
                if self.runtime.voice.listen_mode == "push_to_talk" and not self.runtime.voice.push_to_talk_active:
                    mic_was_speech["active"] = False
                    _schedule_cb(_enqueue, silent_frame)
                    return
                filtered, speech, barge_in = self.runtime.voice.gate.process_frame(raw)
                if barge_in and (
                    self._greeting_pending_since is None
                    or (time.monotonic() - self._greeting_pending_since) >= 0.45
                ):
                    self.interrupt_audio(suppress_old_turn_s=self.BARGE_IN_SUPPRESS_SECONDS)
                    ledger = getattr(self.runtime.voice, "command_ledger", None)
                    if ledger is not None:
                        ledger.mark_interrupted_on_barge_in()
                else:
                    barge_in = False
                if speech:
                    now_sp = time.monotonic()
                    self._last_user_audio_ts = now_sp
                    if self._pending_user_speech_since is not None:
                        self._pending_user_speech_since = now_sp
                    if barge_in or not mic_was_speech["active"]:
                        preroll_frames = (
                            self.runtime.voice.gate.drain_preroll()
                            if hasattr(self.runtime.voice.gate, "drain_preroll")
                            else []
                        )
                        if preroll_frames:
                            def _enqueue_with_preroll(frames_pre: list[bytes], cur_f: bytes, do_flush: bool) -> None:
                                if do_flush:
                                    while not audio_in_q.empty():
                                        try:
                                            audio_in_q.get_nowait()
                                        except Exception:
                                            break
                                for pf in frames_pre[-8:]:
                                    _enqueue(pf, False)
                                _enqueue(cur_f, False)

                            mic_was_speech["active"] = True
                            _schedule_cb(_enqueue_with_preroll, preroll_frames, filtered, barge_in)
                            return
                    mic_was_speech["active"] = True
                else:
                    if mic_was_speech["active"]:
                        self._last_user_turn_end_ts = time.monotonic()
                    mic_was_speech["active"] = False
                out_chunk = filtered if speech else silent_frame
                _schedule_cb(_enqueue, out_chunk, barge_in)
            except Exception:
                pass

        mic_latency: str = "low"
        try:
            while self.running:
                ws_err: Exception | None = None
                try:
                    with sd.RawInputStream(
                        samplerate=16000,
                        blocksize=320,
                        dtype="int16",
                        channels=1,
                        latency=mic_latency,
                        callback=mic_cb,
                    ):
                        while self.running:
                            chunk = await audio_in_q.get()
                            bridge = self._meet_bridge()
                            if bridge is not None and bridge.is_active_in_call and bridge.remote_tracks_count > 0:
                                if self._loopback.running:
                                    self._loopback.stop()
                                continue
                            self._schedule_loopback_sync()
                            chunk, _lb_used = self._mix_loopback_into_mic_frame(chunk)
                            try:
                                async with send_lock:
                                    await session.send_realtime_input(
                                        audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                                    )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                ws_err = exc
                                raise
                except asyncio.CancelledError:
                    self._loopback.stop()
                    raise
                except Exception as exc:
                    self._loopback.stop()
                    if ws_err is not None:
                        raise ws_err
                    if mic_latency == "low":
                        mic_latency = "high"
                    logger = getattr(self.runtime, "logger", None)
                    if logger is not None:
                        logger.warning(f"Micrófono local reintentando: {type(exc).__name__}: {str(exc)[:140]}")
                    await asyncio.sleep(1.0)
        finally:
            if self._audio_in_q is audio_in_q:
                self._audio_in_q = None

    async def _stream_meet_audio(self, session: Any, send_lock: asyncio.Lock) -> None:
        """Streams remote participant audio captured inside NOVA's Google Meet tab straight to Gemini Live."""
        silent_frame = b"\x00" * (320 * 2)
        trailing_silence = 0
        while self.running:
            bridge = self._meet_bridge()
            if bridge is None or not bridge.is_active_in_call:
                trailing_silence = 0
                await asyncio.sleep(0.15)
                continue
            try:
                chunk = await asyncio.to_thread(bridge.pop_remote_pcm16k, 0.04)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(0.10)
                continue
            if not chunk:
                if trailing_silence > 0:
                    trailing_silence -= 1
                    async with send_lock:
                        await session.send_realtime_input(
                            audio=types.Blob(data=silent_frame, mime_type="audio/pcm;rate=16000")
                        )
                continue
            filtered, speech, barge_in = self._meet_gate.process_frame(chunk)
            if barge_in:
                self.interrupt_audio(suppress_old_turn_s=self.BARGE_IN_SUPPRESS_SECONDS)
            if speech:
                trailing_silence = 42  # ~840 ms trailing silence so Gemini Live VAD detects end-of-turn cleanly
                now_sp = time.monotonic()
                self._last_user_audio_ts = now_sp
                if self._pending_user_speech_since is not None:
                    self._pending_user_speech_since = now_sp
                async with send_lock:
                    await session.send_realtime_input(
                        audio=types.Blob(data=filtered, mime_type="audio/pcm;rate=16000")
                    )
            elif trailing_silence > 0:
                trailing_silence -= 1
                async with send_lock:
                    await session.send_realtime_input(
                        audio=types.Blob(data=silent_frame, mime_type="audio/pcm;rate=16000")
                    )

    @staticmethod
    def _has_meaningful_speech_text(text: str) -> bool:
        """Returns True when an input transcription contains actual spoken tokens (not pure noise/punctuation)."""
        raw = str(text or "").strip()
        if not raw:
            return False
        stripped = raw
        for marker in ("<noise>", "[noise]", "[inaudible]", "[silence]", "<silence>", "[music]", "[laughter]"):
            stripped = stripped.replace(marker, "").replace(marker.upper(), "")
        return any(ch.isalnum() for ch in stripped)

    def _is_voice_muted_or_paused(self) -> bool:
        voice = getattr(self.runtime, "voice", None)
        if voice is None:
            return False
        gate = getattr(voice, "gate", None)
        if gate is not None and bool(getattr(gate, "mic_muted", getattr(gate, "muted", False))):
            return True
        cog = getattr(voice, "cognitive_state", None)
        if cog is not None and bool(getattr(cog, "paused", False)):
            return True
        return False

    def _should_defer_screen_for_audio(self, *, max_audio_qsize: int = 6) -> bool:
        """Prioritizes microphone PCM frames over screen JPEGs so send_lock never starves live audio."""
        q = self._audio_in_q
        if q is None:
            return False
        try:
            return int(q.qsize()) >= int(max_audio_qsize)
        except Exception:
            return False

    def _is_watchdog_busy(self) -> bool:
        """True while tools are active, model is thinking/speaking, or voice is muted/paused."""
        return (
            self._active_tool_calls > 0
            or bool(self._active_tool_tasks)
            or self._model_thinking
            or self._is_voice_muted_or_paused()
            or self._is_model_speaking(grace_s=0.35)
        )

    async def _stall_watchdog(self, _session: Any, _send_lock: asyncio.Lock) -> None:
        """Detects silent stalls, stuck unanswered turns, and performs seamless idle rotation for all-day availability."""
        evt = self._stop_evt or asyncio.Event()
        prev_now = time.monotonic()
        was_busy = False
        while self.running:
            step_wait = min(
                1.0,
                max(
                    0.05,
                    min(
                        self._stall_timeout_s,
                        self._hard_stall_timeout_s,
                        self._greeting_stall_timeout_s,
                    )
                    / 4.0,
                ),
            )
            try:
                await asyncio.wait_for(evt.wait(), timeout=step_wait)
                return
            except asyncio.TimeoutError:
                pass
            if not self.running or evt.is_set():
                return
            now = time.monotonic()
            dt = max(0.0, now - prev_now)
            prev_now = now

            muted_or_paused = self._is_voice_muted_or_paused()
            tools_active = self._active_tool_calls > 0 or bool(self._active_tool_tasks)
            speaking_now = self._is_model_speaking(grace_s=0.35)
            busy_now = muted_or_paused or tools_active or self._model_thinking or speaking_now
            if busy_now:
                was_busy = True
                # Never penalize elapsed time spent executing tools, thinking, speaking, or paused/muted
                if self._greeting_pending_since is not None and (muted_or_paused or tools_active or self._model_thinking):
                    self._greeting_pending_since += dt
                if muted_or_paused or speaking_now:
                    self._first_unanswered_speech_ts = None
                    self._pending_user_speech_since = None
                else:
                    if self._first_unanswered_speech_ts is not None:
                        self._first_unanswered_speech_ts += dt
                    if self._pending_user_speech_since is not None:
                        self._pending_user_speech_since += dt
                continue
            if was_busy:
                was_busy = False
                # Credit the transition tick cleanly so finishing a long tool never trips a spurious stall
                if self._greeting_pending_since is not None:
                    self._greeting_pending_since += dt
                if self._first_unanswered_speech_ts is not None:
                    self._first_unanswered_speech_ts += dt
                if self._pending_user_speech_since is not None:
                    self._pending_user_speech_since += dt
                continue

            greet_since = self._greeting_pending_since
            if (
                greet_since is not None
                and not self._greeting_spoken
                and not self._model_turn_active
                and (now - greet_since) >= self._greeting_stall_timeout_s
            ):
                logger = getattr(self.runtime, "logger", None)
                if logger is not None:
                    logger.warning(
                        f"Watchdog detectó saludo inicial sin audio ({now - greet_since:.1f} s); reciclando sesión limpia."
                    )
                self._greeting_pending_since = None
                self._greeting_retry_needed = True
                self._stall_detected = True
                return

            since = self._pending_user_speech_since
            first_unans = self._first_unanswered_speech_ts
            just_finished_tool = self._last_tool_finished_ts > 0.0 and (now - self._last_tool_finished_ts) < 1.0
            if not just_finished_tool:
                speech_quiet_grace_s = min(
                    max(0.0, float(self._hard_stall_speech_grace_s)),
                    max(0.0, float(self._hard_stall_timeout_s)),
                )
                user_speech_quiet = (
                    self._last_user_audio_ts <= 0.0
                    or (now - self._last_user_audio_ts) >= speech_quiet_grace_s
                )
                if (
                    first_unans is not None
                    and not self._model_turn_active
                    and (now - first_unans) >= self._hard_stall_timeout_s
                    and user_speech_quiet
                ):
                    logger = getattr(self.runtime, "logger", None)
                    if logger is not None:
                        logger.warning(
                            f"Watchdog detectó turno atascado sin respuesta ({now - first_unans:.1f} s); reciclando sesión limpia."
                        )
                    self._first_unanswered_speech_ts = None
                    self._pending_user_speech_since = None
                    self._stall_detected = True
                    return
                if since is not None:
                    last_activity = max(since, self._last_user_audio_ts)
                    elapsed = now - last_activity
                    if elapsed >= self._stall_timeout_s:
                        logger = getattr(self.runtime, "logger", None)
                        if logger is not None:
                            logger.warning(
                                f"Watchdog detectó silencio prolongado sin respuesta ({elapsed:.1f} s); reciclando sesión Live."
                            )
                        self._first_unanswered_speech_ts = None
                        self._pending_user_speech_since = None
                        self._stall_detected = True
                        return

            if (
                self._proactive_refresh_after_s > 0.0
                and self._session_connected_at > 0.0
                and (now - self._session_connected_at) >= self._proactive_refresh_after_s
                and not self._model_turn_active
                and self._pending_user_speech_since is None
                and self._first_unanswered_speech_ts is None
            ):
                last_io = max(self._last_user_audio_ts, self._last_model_audio_ts, self._session_connected_at)
                if (now - last_io) >= 6.0 or self._last_user_audio_ts == 0.0:
                    logger = getattr(self.runtime, "logger", None)
                    if logger is not None:
                        logger.info("Rotación silenciosa preventiva de sesión Live para operación continua sin límites")
                    self._proactive_rotate = True
                    return

    def _record_non_nova_window_title(self, title: str) -> str:
        clean = str(title or "").strip()
        if not clean or _is_nova_or_skydive_window_title(clean):
            return self._last_non_nova_window_title
        capture_svc = getattr(self.runtime, "capture", None)
        is_excl = getattr(capture_svc, "is_window_excluded", None)
        if callable(is_excl):
            try:
                if is_excl(clean):
                    return self._last_non_nova_window_title
            except Exception:
                pass
        self._last_non_nova_window_title = clean
        if capture_svc is not None:
            try:
                capture_svc.last_window_title = clean
            except Exception:
                pass
        return clean

    def _get_effective_active_window_title(self) -> str:
        try:
            cur = str(get_foreground_window_title() or "").strip()
        except Exception:
            cur = ""
        if cur and not _is_nova_or_skydive_window_title(cur):
            return self._record_non_nova_window_title(cur)
        if self._last_non_nova_window_title:
            return self._last_non_nova_window_title
        capture_svc = getattr(self.runtime, "capture", None)
        fallback = str(getattr(capture_svc, "last_window_title", "") or "").strip()
        if fallback and not _is_nova_or_skydive_window_title(fallback):
            return fallback
        return ""

    def _boost_screen_stream(self, duration_s: float = 12.0) -> float:
        target = time.monotonic() + max(0.5, float(duration_s))
        self._active_visual_boost_until = max(self._active_visual_boost_until, target)
        return self._active_visual_boost_until

    def _force_fresh_screen_frame(self) -> None:
        self._screen_force_push_evt.set()

    def _maybe_trigger_visual_cue_boost(self, text: str, *, duration_s: float = 18.0) -> bool:
        clean = str(text or "").strip()
        if not clean or not _VISUAL_CUE_PHRASE_RE.search(clean):
            return False
        self._boost_screen_stream(duration_s=duration_s)
        self._force_fresh_screen_frame()
        return True

    async def _stream_screen(self, session: Any, send_lock: asyncio.Lock) -> None:
        """
        Event-driven continuous real-time tab & vision tracker:
        - Captures an initial screen frame immediately on connect and tracks local active window titles.
        - Streams JPEG video frames ONLY via `send_realtime_input(video=...)` (never `send_client_content(turn_complete=False)`,
          preventing open-turn delays on Gemini 3.8 Live) on window/tab switches (0.35 s debounce), visual-cue force pushes,
          or continuous Skydive cadence (0.65 s boost / 1.25 s idle, max 2.5 s stale keyframe).
        """
        from jarvis.tools.visual_agent import is_jarvis_own_window

        last_sent_title = ""
        last_title_sent_ts = 0.0
        last_video_sent_ts = 0.0
        last_periodic_ts = 0.0

        async def _capture_and_send_frame(
            max_w: int = 768,
            max_h: int = 432,
            quality: int = 52,
            *,
            only_if_changed: bool = False,
            max_heartbeat_s: float = 6.0,
        ) -> bool:
            nonlocal last_video_sent_ts
            capture_svc = getattr(self.runtime, "capture", None)
            if capture_svc is None or not getattr(capture_svc, "screen_enabled", False):
                return False
            if self._should_defer_screen_for_audio():
                return False
            try:
                cap = await asyncio.to_thread(capture_svc.capture_stream_jpeg, max_w, max_h, quality)
            except asyncio.CancelledError:
                raise
            except Exception:
                return False
            if not isinstance(cap, dict):
                return False
            cap_title = str(cap.get("window_title") or "").strip()
            if cap_title and not is_jarvis_own_window(cap_title):
                self._record_non_nova_window_title(cap_title)
            jpeg = cap.get("jpeg_bytes")
            now_inner = time.monotonic()
            if cap.get("ok") and isinstance(jpeg, bytes) and len(jpeg) > 400:
                if (
                    (not only_if_changed)
                    or cap.get("screen_changed")
                    or (now_inner - last_video_sent_ts) >= max_heartbeat_s
                ):
                    if self._should_defer_screen_for_audio():
                        return False
                    async with send_lock:
                        await session.send_realtime_input(
                            video=types.Blob(data=jpeg, mime_type="image/jpeg")
                        )
                    last_video_sent_ts = time.monotonic()
                    return True
            return False

        # Imagen inicial inmediata y actualización de título local al abrir sesión
        # (espera brevemente al primer audio del saludo para no competir con el turno inicial)
        try:
            wait_deadline = time.monotonic() + 1.8
            while (
                self.running
                and self._greeting_pending_since is not None
                and not self._greeting_spoken
                and time.monotonic() < wait_deadline
            ):
                await asyncio.sleep(0.08)
            perc_init = getattr(self.runtime, "perception", None)
            if perc_init is None or not perc_init.context_store.paused:
                init_title = get_foreground_window_title()
                if init_title and not is_jarvis_own_window(init_title) and not self.runtime.capture.is_window_excluded(init_title):
                    self._record_non_nova_window_title(init_title)
                    last_sent_title = init_title
                    last_title_sent_ts = time.monotonic()
                await _capture_and_send_frame(768, 432, 54, only_if_changed=False)
                last_periodic_ts = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

        while self.running:
            await asyncio.sleep(0.12)
            perc_cur = getattr(self.runtime, "perception", None)
            if perc_cur is not None and perc_cur.context_store.paused:
                await asyncio.sleep(0.35)
                continue
            now = time.monotonic()
            if self._active_tool_calls > 0:
                continue
            if self._screen_force_push_evt.is_set() and self.runtime.capture.screen_enabled and not self._model_turn_active:
                self._screen_force_push_evt.clear()
                try:
                    await _capture_and_send_frame(960, 540, 62, only_if_changed=False)
                    last_periodic_ts = time.monotonic()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                continue
            if now < self._suppress_screen_until:
                continue
            try:
                cur_title = str(get_foreground_window_title() or "")
            except Exception:
                cur_title = ""
            if (
                cur_title
                and cur_title != last_sent_title
                and not is_jarvis_own_window(cur_title)
                and not self.runtime.capture.is_window_excluded(cur_title)
            ):
                self._record_non_nova_window_title(cur_title)
                if (now - last_title_sent_ts) >= 0.35:
                    try:
                        await _capture_and_send_frame(768, 432, 54, only_if_changed=False)
                        last_sent_title = cur_title
                        last_title_sent_ts = time.monotonic()
                        last_periodic_ts = time.monotonic()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                continue

            in_skydive = self._is_skydive_silent()
            in_active_boost = now < self._active_visual_boost_until
            in_visual_boost = in_skydive or in_active_boost
            if in_visual_boost:
                if self._greeting_pending_since is not None and not self._greeting_spoken:
                    continue
                if self._model_turn_active:
                    continue
            elif (
                self._pending_user_speech_since is not None
                or self._model_turn_active
                or self._model_thinking
                or (now - self._last_user_audio_ts) < 3.0
            ):
                continue
            if in_skydive and in_active_boost:
                interval_s = self.SKYDIVE_BOOST_INTERVAL_S
            elif in_skydive:
                interval_s = self.SKYDIVE_IDLE_INTERVAL_S
            elif in_active_boost:
                interval_s = self.SCREEN_BOOST_INTERVAL_S
            else:
                interval_s = self.SCREEN_IDLE_INTERVAL_S
            if not self.runtime.capture.screen_enabled or (now - last_periodic_ts) < interval_s:
                continue
            last_periodic_ts = now
            if in_skydive:
                await _capture_and_send_frame(
                    960,
                    540,
                    60,
                    only_if_changed=True,
                    max_heartbeat_s=self.SKYDIVE_MAX_STALE_FRAME_S,
                )
            elif in_active_boost:
                await _capture_and_send_frame(800, 450, 55, only_if_changed=True, max_heartbeat_s=3.0)
            else:
                await _capture_and_send_frame(640, 360, 44, only_if_changed=True, max_heartbeat_s=6.0)

    async def _push_fresh_screen_frame_now(self, session: Any, send_lock: asyncio.Lock) -> bool:
        """Capture and immediately push a crisp post-action screen frame into the Live session."""
        capture_svc = getattr(self.runtime, "capture", None)
        if capture_svc is None or not getattr(capture_svc, "screen_enabled", False):
            return False
        cap_fn = getattr(capture_svc, "capture_stream_jpeg", None)
        if not callable(cap_fn):
            return False
        try:
            cap = await asyncio.to_thread(cap_fn, 960, 540, 62)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        if not isinstance(cap, dict):
            return False
        cap_title = str(cap.get("window_title") or "").strip()
        if cap_title:
            self._record_non_nova_window_title(cap_title)
        jpeg = cap.get("jpeg_bytes")
        if cap.get("ok") and isinstance(jpeg, bytes) and len(jpeg) > 400:
            if self._should_defer_screen_for_audio():
                return False
            async with send_lock:
                await session.send_realtime_input(
                    video=types.Blob(data=jpeg, mime_type="image/jpeg")
                )
            return True
        return False

    def _inspect_live_screen_hd(self, question: str) -> dict[str, Any]:
        cap_fn = getattr(self.runtime.capture, "capture_stream_jpeg", None)
        if callable(cap_fn):
            cap = cap_fn(1024, 576, 60)
        else:
            cap = self.runtime.capture.capture_screen()
        if not cap.get("ok"):
            return {"ok": False, "error": cap.get("reason", "No se pudo capturar pantalla")}
        if str(cap.get("window_title") or "").strip():
            self._record_non_nova_window_title(str(cap.get("window_title") or ""))
        jpeg = cap.get("jpeg_bytes")
        api_key = self.runtime.secrets.get_secret("GEMINI_API_KEY") or ""
        info: dict[str, Any] = {
            "ok": True,
            "window_title": cap.get("window_title", ""),
            "resolution": f"{cap.get('width')}x{cap.get('height')}",
        }
        live_audio: dict[str, Any] | None = None
        try:
            from jarvis.tools.audio_control import probe_windows_audio_state

            probed = probe_windows_audio_state()
            if isinstance(probed, dict):
                live_audio = probed
                info["live_audio"] = probed
        except Exception:
            pass
        audio_context = ""
        if isinstance(live_audio, dict) and live_audio.get("ok"):
            audio_context = (
                f" Audio real del sistema (WASAPI): "
                f"volumen_sistema={live_audio.get('master_volume_pct', '?')}%, "
                f"silenciado={live_audio.get('master_muted', live_audio.get('media_muted', '?'))}, "
                f"navegador_emitiendo_audio={live_audio.get('media_audible', '?')}, "
                f"pico={live_audio.get('media_peak', live_audio.get('system_peak', 0.0))}. "
                f"No afirmes que la música suena si silenciado=True o navegador_emitiendo_audio=False."
            )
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
                                            f"Ventana activa: '{info['window_title']}' ({info['resolution']})."
                                            f"{audio_context} "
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

    _IMMEDIATE_RESPONSE_TOOLS = {
        "learn_knowledge",
        "recall_learned_knowledge",
        "deep_self_learn",
        "autonomous_web_self_learn",
        "evolve_new_capability",
        "invoke_evolved_capability",
        "synthesize_scientific_research",
        "type_instant_message",
        "send_social_message",
        "send_whatsapp_voice_note",
        "open_or_focus_app",
        "open_chrome_profile_url",
        "control_chrome_tabs",
        "get_instant_active_tab",
        "inspect_live_screen_detail",
        "change_jarvis_voice",
        "autonomous_inquiry_loop",
        "generate_document",
        "open_workspace_document",
        "control_laptop_system",
        "evaluate_laptop_health",
        "manage_background_apps",
        "produce_cinema_film_google_flow",
        "produce_anime_video_google_flow",
        "google_flow_chrome_action",
        "google_flow_project_control",
        "operate_screen_and_web",
        "guide_on_screen",
        "find_on_screen",
        "research_and_prepare_solution",
        "set_skydive_silent_mode",
        "web_search",
        "supervised_self_improve",
    }

    _ASYNC_NARRATED_RESEARCH_TOOLS = {
        "autonomous_web_self_learn",
        "evolve_new_capability",
        "synthesize_scientific_research",
        "deep_self_learn",
        "solve_and_automate_complex_workflow",
        "analyze_complex_dataset",
        "run_scientific_experiment_cycle",
        "autonomous_inquiry_loop",
    }

    _FAST_SYNC_EXECUTOR_TOOLS: frozenset[str] = frozenset(
        {
            "get_hardware_telemetry",
            "realtime_behavior_adaptation",
        }
    )

    _FINANCE_EXECUTOR_TOOLS: frozenset[str] = frozenset(
        {
            "evaluate_investment_decision",
            "scan_market_opportunities",
            "evaluate_financial_scenario",
        }
    )

    _TRADING_DIRECT_TOOLS: frozenset[str] = frozenset(
        {
            "analyze_trading_market",
            "calculate_trading_risk",
            "run_trading_backtest",
            "paper_trade_action",
        }
    )

    _BROWSER_OR_SYSTEM_TOOLS: frozenset[str] = frozenset(
        {
            "inspect_live_screen_detail",
            "open_chrome_profile_url",
            "analyze_web_page_dom",
            "control_laptop_system",
        }
    )

    _DELEGATED_EXECUTOR_TOOLS: frozenset[str] = frozenset(
        {
            "operate_screen_and_web",
            "guide_on_screen",
            "find_on_screen",
            "research_and_prepare_solution",
            "set_skydive_silent_mode",
            "interact_with_screen",
            "switch_trading_chart",
            "control_chrome_tabs",
            "simulate_future_scenarios",
            "get_instant_active_tab",
            "type_instant_message",
            "send_social_message",
            "send_whatsapp_voice_note",
            "open_or_focus_app",
            "autonomous_web_self_learn",
            "evolve_new_capability",
            "invoke_evolved_capability",
            "learn_knowledge",
            "recall_learned_knowledge",
            "skill_view",
            "skill_manage",
            "session_search",
            "user_profile_model",
            "delegate_subagent_task",
            "execute_parallel_batch",
            "join_video_meeting",
            "control_video_meeting",
            "summarize_live_meeting",
            "setup_agent_meeting_account",
            "interact_with_meeting_participants",
            "deep_self_learn",
            "deep_reason_world_model",
            "forecast_market_regime_and_risk",
            "analyze_complex_dataset",
            "synthesize_scientific_research",
            "solve_and_automate_complex_workflow",
            "neuro_symbolic_reason_and_verify",
            "manage_memory_lifecycle",
            "adapt_from_feedback_and_rl",
            "run_scientific_experiment_cycle",
            "run_business_and_fraud_intel",
            "supervised_self_improve",
            "evaluate_cognitive_maturity",
            "manage_window",
            "list_processes",
            "diagnose_system_errors",
            "list_directory",
            "read_text_file",
            "run_approved_shell",
            "get_digital_context",
            "get_full_system_inventory",
            "control_perception_service",
            "inspect_browser_context",
            "manage_clipboard",
            "android_device_control",
            "autonomous_inquiry_loop",
            "causal_do_intervention_and_root_cause",
            "interdisciplinary_problem_synthesis",
            "reflective_meta_evaluate_and_decide",
            "generate_document",
            "open_workspace_document",
            "evaluate_laptop_health",
            "manage_background_apps",
            "produce_cinema_film_google_flow",
            "produce_anime_video_google_flow",
            "google_flow_chrome_action",
            "google_flow_project_control",
            "web_search",
            "keyboard_mouse_action",
            "open_application",
        }
    )

    @staticmethod
    def _coerce_executor_result(exec_res: Any) -> dict[str, Any]:
        if isinstance(exec_res.output, dict):
            return exec_res.output
        return {
            "ok": bool(exec_res.ok),
            "output": exec_res.output,
            "error": exec_res.error.message if exec_res.error else "",
        }

    async def _execute_via_executor(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        task_id: str,
        step_id: str = "s_v",
        sync_fast: bool = False,
    ) -> Any:
        if sync_fast:
            exec_res, _, _ = self.runtime.executor.execute_step(
                task_id=task_id,
                step_id=step_id,
                correlation_id="voice",
                tool_name=tool_name,
                arguments=arguments,
                mode=OperatingMode.OPERATOR,
            )
            return exec_res
        exec_res, _, _ = await asyncio.to_thread(
            self.runtime.executor.execute_step,
            task_id=task_id,
            step_id=step_id,
            correlation_id="voice",
            tool_name=tool_name,
            arguments=arguments,
            mode=OperatingMode.OPERATOR,
        )
        return exec_res

    @staticmethod
    def _coerce_positive_int(val: Any) -> int | None:
        if isinstance(val, bool) or val is None:
            return None
        if isinstance(val, int):
            return val if val > 0 else None
        if isinstance(val, float):
            iv = int(round(val))
            return iv if iv > 0 else None
        raw = str(val).strip().lower()
        if not raw:
            return None
        if raw.endswith("s"):
            raw = raw[:-1].strip()
        try:
            iv = int(round(float(raw)))
            return iv if iv > 0 else None
        except Exception:
            return None

    @staticmethod
    def _extract_run_jarvis_tool_args(target: str, args: dict[str, Any]) -> dict[str, Any]:
        raw_sub = args.get("arguments")
        if isinstance(raw_sub, dict):
            sub_args: dict[str, Any] = dict(raw_sub)
        elif isinstance(raw_sub, str) and raw_sub.strip():
            try:
                parsed_sub = json.loads(raw_sub)
                sub_args = dict(parsed_sub) if isinstance(parsed_sub, dict) else {}
            except Exception:
                sub_args = {}
        else:
            sub_args = {}
        raw_json = args.get("arguments_json")
        if isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed_json = json.loads(raw_json)
                if isinstance(parsed_json, dict):
                    for k, v in parsed_json.items():
                        sub_args.setdefault(k, v)
            except Exception:
                pass
        for extra_k, extra_v in args.items():
            if extra_k not in ("tool_name", "arguments", "arguments_json") and extra_v not in (None, ""):
                if sub_args.get(extra_k) in (None, ""):
                    sub_args[extra_k] = extra_v
        if target == "web_search" and not str(sub_args.get("query") or "").strip():
            fallback_q = str(
                sub_args.get("topic")
                or sub_args.get("q")
                or sub_args.get("instruction")
                or ""
            ).strip()
            if fallback_q:
                sub_args["query"] = fallback_q
        if target in ("produce_cinema_film_google_flow", "produce_anime_video_google_flow"):
            if not str(sub_args.get("topic") or "").strip():
                fallback_t = str(
                    sub_args.get("query")
                    or sub_args.get("instruction")
                    or ""
                ).strip()
                if fallback_t:
                    sub_args["topic"] = fallback_t
            if str(args.get("action") or "").strip() and not str(sub_args.get("action") or "").strip():
                sub_args["action"] = str(args["action"]).strip()
            for num_k in ("duration_seconds", "clip_seconds"):
                raw_num = sub_args.get(num_k)
                if raw_num in (None, "") and args.get(num_k) not in (None, ""):
                    raw_num = args.get(num_k)
                coerced = LiveVoiceBridge._coerce_positive_int(raw_num)
                if coerced is not None:
                    sub_args[num_k] = coerced
        elif target == "google_flow_project_control":
            raw_act = str(sub_args.get("action") or args.get("action") or "").strip()
            if not raw_act:
                cand_q = str(sub_args.get("query") or "").strip().lower()
                if cand_q in (
                    "status",
                    "pause",
                    "resume",
                    "list",
                    "audit_continuity",
                    "repair_continuity",
                    "edit_shot",
                    "playbook",
                    "cinema_playbook",
                    "install_skill",
                    "install_cinema_skill",
                ):
                    raw_act = cand_q
            if raw_act:
                sub_args["action"] = raw_act
            for num_k in ("clip_seconds", "duration_seconds", "shot_number"):
                raw_num = sub_args.get(num_k)
                if raw_num in (None, "") and args.get(num_k) not in (None, ""):
                    raw_num = args.get(num_k)
                coerced = LiveVoiceBridge._coerce_positive_int(raw_num)
                if coerced is not None:
                    sub_args[num_k] = coerced
        elif target == "open_or_focus_app":
            raw_app = str(
                sub_args.get("app_name")
                or sub_args.get("app")
                or sub_args.get("query")
                or sub_args.get("name")
                or sub_args.get("target")
                or ""
            ).strip()
            if raw_app:
                sub_args["app_name"] = _extract_clean_desktop_app_name(raw_app) or raw_app
        elif target == "operate_screen_and_web":
            if not str(sub_args.get("goal") or "").strip():
                fallback_g = str(sub_args.get("query") or sub_args.get("instruction") or "").strip()
                if fallback_g:
                    sub_args["goal"] = fallback_g
            if not str(sub_args.get("start_url") or "").strip() and str(sub_args.get("url") or "").strip():
                sub_args["start_url"] = str(sub_args["url"]).strip()
            if not str(sub_args.get("target_app") or "").strip():
                fallback_app = str(sub_args.get("app_name") or sub_args.get("app") or "").strip()
                if fallback_app:
                    sub_args["target_app"] = _extract_clean_desktop_app_name(fallback_app) or fallback_app
            for str_k in (
                "action",
                "mode",
                "speed",
                "start_url",
                "target_app",
                "resume_note",
                "research_context",
                "profile_hint",
            ):
                if str(args.get(str_k) or "").strip() and not str(sub_args.get(str_k) or "").strip():
                    val = str(args[str_k]).strip()
                    if str_k == "target_app":
                        val = _extract_clean_desktop_app_name(val) or val
                    elif str_k in ("mode", "speed"):
                        val = val.lower()
                    sub_args[str_k] = val
            for norm_k in ("mode", "speed"):
                if str(sub_args.get(norm_k) or "").strip():
                    sub_args[norm_k] = str(sub_args[norm_k]).strip().lower()
            if str(sub_args.get("target_app") or "").strip():
                clean_tapp = _extract_clean_desktop_app_name(str(sub_args["target_app"]))
                if clean_tapp:
                    sub_args["target_app"] = clean_tapp
            raw_steps = sub_args.get("max_steps")
            if raw_steps in (None, "") and args.get("max_steps") not in (None, ""):
                raw_steps = args.get("max_steps")
            coerced_steps = LiveVoiceBridge._coerce_positive_int(raw_steps)
            if coerced_steps is not None:
                sub_args["max_steps"] = coerced_steps
        elif target == "guide_on_screen":
            if not str(sub_args.get("goal") or "").strip():
                fallback_g = str(sub_args.get("query") or sub_args.get("instruction") or "").strip()
                if fallback_g:
                    sub_args["goal"] = fallback_g
            for str_k in ("action", "target_app", "color"):
                if str(args.get(str_k) or "").strip() and not str(sub_args.get(str_k) or "").strip():
                    val = str(args[str_k]).strip()
                    if str_k == "target_app":
                        val = _extract_clean_desktop_app_name(val) or val
                    sub_args[str_k] = val
            if str(sub_args.get("target_app") or "").strip():
                clean_gtapp = _extract_clean_desktop_app_name(str(sub_args["target_app"]))
                if clean_gtapp:
                    sub_args["target_app"] = clean_gtapp
        elif target == "find_on_screen":
            if not str(sub_args.get("query") or "").strip():
                fallback_q = str(
                    sub_args.get("goal")
                    or sub_args.get("target")
                    or sub_args.get("text")
                    or sub_args.get("instruction")
                    or ""
                ).strip()
                if fallback_q:
                    sub_args["query"] = fallback_q
            for str_k in ("direction", "region", "target_app"):
                if str(args.get(str_k) or "").strip() and not str(sub_args.get(str_k) or "").strip():
                    val = str(args[str_k]).strip()
                    if str_k == "target_app":
                        val = _extract_clean_desktop_app_name(val) or val
                    sub_args[str_k] = val
            dir_raw = fold_accents(str(sub_args.get("direction") or "")).strip().lower()
            if dir_raw:
                if dir_raw in ("up", "arriba", "sube", "subir"):
                    sub_args["direction"] = "up"
                elif dir_raw in ("down", "abajo", "baja", "bajar"):
                    sub_args["direction"] = "down"
                elif dir_raw in ("auto", "ambos", "both"):
                    sub_args["direction"] = "auto"
            reg_raw = fold_accents(str(sub_args.get("region") or "")).strip().lower()
            if reg_raw:
                if reg_raw in ("sidebar", "barra lateral", "lateral", "menu izquierdo", "panel izquierdo"):
                    sub_args["region"] = "sidebar"
                elif reg_raw in ("left", "izquierda", "izquierdo"):
                    sub_args["region"] = "left"
                elif reg_raw in ("center", "centro"):
                    sub_args["region"] = "center"
                elif reg_raw in ("right", "derecha", "derecho"):
                    sub_args["region"] = "right"
                elif reg_raw == "auto":
                    sub_args["region"] = "auto"
            for bool_k in ("click_when_found", "highlight"):
                raw_b = sub_args.get(bool_k)
                if raw_b is None and args.get(bool_k) is not None:
                    raw_b = args.get(bool_k)
                if isinstance(raw_b, bool):
                    sub_args[bool_k] = raw_b
                elif isinstance(raw_b, str) and raw_b.strip():
                    sub_args[bool_k] = raw_b.strip().lower() in ("1", "true", "yes", "si", "sí")
            sub_args.setdefault("highlight", True)
            if str(sub_args.get("target_app") or "").strip():
                clean_ftapp = _extract_clean_desktop_app_name(str(sub_args["target_app"]))
                if clean_ftapp:
                    sub_args["target_app"] = clean_ftapp
        elif target == "research_and_prepare_solution":
            if not str(sub_args.get("query") or "").strip():
                fallback_rq = str(
                    sub_args.get("goal")
                    or sub_args.get("topic")
                    or sub_args.get("instruction")
                    or sub_args.get("problem")
                    or ""
                ).strip()
                if fallback_rq:
                    sub_args["query"] = fallback_rq
            if not str(sub_args.get("target_app") or "").strip():
                fallback_rapp = str(
                    sub_args.get("app_name")
                    or sub_args.get("app")
                    or args.get("target_app")
                    or ""
                ).strip()
                if fallback_rapp:
                    sub_args["target_app"] = _extract_clean_desktop_app_name(fallback_rapp) or fallback_rapp
            elif str(sub_args.get("target_app") or "").strip():
                clean_rtapp = _extract_clean_desktop_app_name(str(sub_args["target_app"]))
                if clean_rtapp:
                    sub_args["target_app"] = clean_rtapp
            for bool_k in ("open_in_chrome", "return_to_origin"):
                raw_b = sub_args.get(bool_k)
                if raw_b is None and args.get(bool_k) is not None:
                    raw_b = args.get(bool_k)
                if isinstance(raw_b, bool):
                    sub_args[bool_k] = raw_b
                elif isinstance(raw_b, str) and raw_b.strip():
                    sub_args[bool_k] = raw_b.strip().lower() in ("1", "true", "yes", "si", "sí")
            sub_args.setdefault("return_to_origin", True)
        elif target == "set_skydive_silent_mode":
            raw_act = str(sub_args.get("action") or args.get("action") or sub_args.get("query") or "").strip().lower()
            sub_args.pop("query", None)
            if raw_act in ("on", "true", "1", "activar", "activa", "enable", "si", "sí"):
                sub_args["action"] = "on"
            elif raw_act in ("off", "false", "0", "desactivar", "desactiva", "disable", "salir", "no"):
                sub_args["action"] = "off"
            elif raw_act in ("toggle", "status"):
                sub_args["action"] = raw_act
            elif isinstance(sub_args.get("enabled"), bool):
                sub_args["action"] = "on" if sub_args["enabled"] else "off"
            elif isinstance(args.get("enabled"), bool):
                sub_args["action"] = "on" if args["enabled"] else "off"
            else:
                sub_args["action"] = "on"
        elif target == "interact_with_screen":
            if not str(sub_args.get("target_description") or "").strip():
                fallback_td = str(sub_args.get("query") or sub_args.get("goal") or sub_args.get("instruction") or "").strip()
                if fallback_td:
                    sub_args["target_description"] = fallback_td
            for str_k in ("goal", "action", "text_to_type", "hotkey"):
                if str(args.get(str_k) or "").strip() and not str(sub_args.get(str_k) or "").strip():
                    sub_args[str_k] = str(args[str_k]).strip()
        elif target == "control_chrome_tabs":
            for str_k in ("action", "target", "tab_name", "tab_hint", "query", "url"):
                if str(args.get(str_k) or "").strip() and not str(sub_args.get(str_k) or "").strip():
                    sub_args[str_k] = str(args[str_k]).strip()
            raw_idx = sub_args.get("tab_index")
            if raw_idx in (None, ""):
                raw_idx = sub_args.get("index")
            if raw_idx in (None, ""):
                raw_idx = args.get("tab_index")
            if raw_idx in (None, ""):
                raw_idx = args.get("index")
            coerced_idx = LiveVoiceBridge._coerce_positive_int(raw_idx)
            if coerced_idx is not None:
                sub_args["tab_index"] = coerced_idx
                sub_args["index"] = coerced_idx

            raw_act = str(sub_args.get("action") or "").strip().lower()
            raw_target = str(
                sub_args.get("tab_hint")
                or sub_args.get("target")
                or sub_args.get("tab_name")
                or ""
            ).strip()
            raw_query = str(sub_args.get("query") or "").strip()
            raw_url = str(sub_args.get("url") or "").strip()

            act_aliases = {
                "next": "next",
                "siguiente": "next",
                "prev": "prev",
                "previous": "prev",
                "anterior": "prev",
                "atras": "prev",
                "atrás": "prev",
                "new": "new",
                "nueva": "new",
                "close": "close",
                "cerrar": "close",
                "cierra": "close",
                "refresh": "refresh",
                "reload": "refresh",
                "refrescar": "refresh",
                "recargar": "refresh",
                "actualizar": "refresh",
                "list": "list",
                "listar": "list",
                "lista": "list",
                "goto": "goto",
                "ir": "goto",
                "cambiar": "goto",
                "switch": "goto",
                "focus": "goto",
                "index": "index",
                "navigate": "navigate",
            }
            norm_act = act_aliases.get(raw_act, raw_act)

            if not norm_act:
                q_fold = fold_accents(raw_query).strip()
                m_idx = re.search(r"\b(?:pestana|tab)\s*(\d+)\b", q_fold) if q_fold else None
                if coerced_idx is not None:
                    norm_act = "index"
                elif m_idx:
                    idx_val = LiveVoiceBridge._coerce_positive_int(m_idx.group(1))
                    if idx_val is not None:
                        sub_args["tab_index"] = idx_val
                        sub_args["index"] = idx_val
                    norm_act = "index"
                elif raw_url and not raw_target:
                    norm_act = "new"
                elif raw_target:
                    norm_act = "goto"
                elif q_fold:
                    if re.search(r"\b(?:siguiente|next|otra\s+pestana|avanza)\b", q_fold):
                        norm_act = "next"
                    elif re.search(r"\b(?:anterior|prev|previous|atras)\b", q_fold):
                        norm_act = "prev"
                    elif re.search(r"\b(?:nueva|new|abrir\s+pestana)\b", q_fold):
                        norm_act = "new"
                    elif re.search(r"\b(?:cierra|cerrar|close)\b", q_fold):
                        norm_act = "close"
                    elif re.search(r"\b(?:refresca|refrescar|recarga|recargar|refresh|reload|actualiza)\b", q_fold):
                        norm_act = "refresh"
                    elif re.search(r"\b(?:lista|listar|list|ver\s+pestanas|que\s+pestanas)\b", q_fold):
                        norm_act = "list"
                    elif re.match(r"^(?:https?://|www\.)", raw_query, flags=re.IGNORECASE):
                        norm_act = "new"
                        raw_url = raw_query
                        sub_args["url"] = raw_url
                    else:
                        norm_act = "goto"
                        cleaned_q = re.sub(
                            r"^(?:(?:cambia|ir|ve|pasa|volver|vuelve)\s+(?:a\s+)?(?:la\s+pesta[ñn]a\s+(?:de\s+)?)?|"
                            r"(?:la\s+)?pesta[ñn]a\s+(?:de\s+)?)",
                            "",
                            raw_query,
                            flags=re.IGNORECASE,
                        ).strip(" .,:;\"'")
                        raw_target = cleaned_q or raw_query
                else:
                    norm_act = "list"

            sub_args["action"] = norm_act
            if raw_url:
                sub_args["url"] = raw_url
            if norm_act == "goto":
                final_target = raw_target or raw_query
                if final_target:
                    sub_args["target"] = final_target
                    sub_args["tab_hint"] = final_target
            elif raw_target:
                sub_args["target"] = raw_target
                sub_args["tab_hint"] = raw_target
        elif target in ("open_chrome_profile_url", "open_browser_url"):
            raw_urls = sub_args.get("urls")
            if raw_urls is None and args.get("urls") is not None:
                raw_urls = args.get("urls")
            if isinstance(raw_urls, str) and raw_urls.strip():
                raw_str = raw_urls.strip()
                parsed_list: list[str] = []
                if raw_str.startswith("["):
                    try:
                        loaded = json.loads(raw_str)
                        if isinstance(loaded, list):
                            parsed_list = [str(u).strip() for u in loaded if str(u).strip()]
                    except Exception:
                        parsed_list = []
                if not parsed_list:
                    parsed_list = [u.strip() for u in re.split(r"[,;\n]+", raw_str) if u.strip()]
                if parsed_list:
                    sub_args["urls"] = parsed_list
            elif isinstance(raw_urls, (list, tuple)):
                clean_urls = [str(u).strip() for u in raw_urls if str(u).strip()]
                if clean_urls:
                    sub_args["urls"] = clean_urls
            for str_k in ("url_or_site", "url", "query", "profile_hint", "profile_directory"):
                if str(args.get(str_k) or "").strip() and not str(sub_args.get(str_k) or "").strip():
                    sub_args[str_k] = str(args[str_k]).strip()
            if target == "open_browser_url" and not str(sub_args.get("url") or "").strip():
                if str(sub_args.get("url_or_site") or "").strip():
                    sub_args["url"] = str(sub_args["url_or_site"]).strip()
                elif isinstance(sub_args.get("urls"), list) and sub_args["urls"]:
                    sub_args["url"] = sub_args["urls"][0]
            if target == "open_chrome_profile_url" and not str(sub_args.get("url_or_site") or "").strip():
                if str(sub_args.get("url") or "").strip():
                    sub_args["url_or_site"] = str(sub_args["url"]).strip()
                elif str(sub_args.get("query") or "").strip():
                    sub_args["url_or_site"] = str(sub_args["query"]).strip()
                elif isinstance(sub_args.get("urls"), list) and sub_args["urls"]:
                    sub_args["url_or_site"] = sub_args["urls"][0]
        return sub_args

    async def _dispatch_run_jarvis_tool(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("tool_name") or "").strip()
        if not target or target == "run_jarvis_tool":
            return {"ok": False, "error": "Falta especificar 'tool_name' válido."}
        sub_args = self._extract_run_jarvis_tool_args(target, args)
        res_sub = await self._run_voice_tool_body(target, sub_args)
        if isinstance(res_sub, dict) and str(res_sub.get("error") or "").startswith("Herramienta no reconocida:"):
            registry = getattr(self.runtime, "registry", None)
            if registry is not None and registry.get_spec(target) is not None:
                exec_res = await self._execute_via_executor(target, sub_args, task_id=f"voice_{target}")
                return self._coerce_executor_result(exec_res)
        return res_sub

    def _dispatch_change_voice(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "set").strip().lower()
        if action == "list":
            return {
                "ok": True,
                "current_voice": str(getattr(self.runtime.voice, "voice_name", "Kore")),
                "fallback_voice_name": str(getattr(self.runtime.voice, "fallback_voice_name", "Microsoft Sabina Desktop")),
                "current_mood": str(getattr(self.runtime.voice, "mood", "natural_expresiva")),
                "available_voices": [
                    {"id": vid, "label": vlabel, "gender": vgender}
                    for vid, vlabel, vgender in AVAILABLE_LIVE_VOICES
                ],
                "available_fallback_voices": [
                    {"id": vid, "label": vlabel, "gender": vgender}
                    for vid, vlabel, vgender in AVAILABLE_FALLBACK_VOICES
                ],
            }
        req_voice = str(args.get("voice_name") or "").strip()
        req_fb = str(args.get("fallback_voice_name") or "").strip()
        req_mood = str(args.get("mood") or "").strip()
        if req_mood and hasattr(self.runtime.voice, "set_mood"):
            chosen_mood = self.runtime.voice.set_mood(req_mood)
            ra = getattr(self.runtime, "realtime_adapter", None)
            if ra is not None and hasattr(ra, "set_user_locked_mood"):
                ra.set_user_locked_mood(True)
        else:
            chosen_mood = str(getattr(self.runtime.voice, "mood", "natural_expresiva"))
        chosen_fb = (
            self.runtime.voice.set_fallback_voice(req_fb)
            if req_fb and hasattr(self.runtime.voice, "set_fallback_voice")
            else str(getattr(self.runtime.voice, "fallback_voice_name", "Microsoft Sabina Desktop"))
        )
        chosen_voice = (
            self.switch_voice(req_voice)
            if req_voice
            else str(getattr(self.runtime.voice, "voice_name", "Kore"))
        )
        return {
            "ok": True,
            "voice_name": chosen_voice,
            "fallback_voice_name": chosen_fb,
            "voice_gender": str(getattr(self.runtime.voice, "voice_gender", "female")),
            "mood": chosen_mood,
        }

    async def _dispatch_mission(self, args: dict[str, Any]) -> dict[str, Any]:
        instruction = str(args.get("instruction") or "")
        inst_key = " ".join(instruction.strip().lower().split())
        recent_map = getattr(self, "_recent_mission_execs", None)
        now = time.monotonic()
        if isinstance(recent_map, dict) and inst_key:
            cached = recent_map.get(inst_key)
            if cached is not None and (now - cached[0]) < 5.0:
                dedup_res = dict(cached[1])
                dedup_res["deduplicated"] = True
                dedup_res["already_done_do_not_repeat"] = True
                return dedup_res
        task = await asyncio.to_thread(
            self.runtime.orchestrator.run_mission,
            UserRequest(text=instruction, source="voice", mode=self.runtime.session.mode),
        )
        ok_task = task.status.value == "succeeded"
        res_payload: dict[str, Any] = {
            "ok": ok_task,
            "task_id": task.task_id,
            "status": task.status.value,
            "already_done_do_not_repeat": ok_task,
            "response": task.response_text,
            "evidence": task.evidence,
            "pending_approval": task.pending_approval.approval_id if task.pending_approval else None,
        }
        if ok_task and any(
            isinstance(ev, dict) and ev.get("tool_name") in ("open_browser_url", "open_application", "open_or_focus_app")
            for ev in (task.evidence or [])
        ):
            now_done = time.monotonic()
            if isinstance(recent_map, dict) and inst_key:
                # Prune stale dedup entries so all-day operation stays bounded in memory
                for old_k in [k for k, (ts, _) in recent_map.items() if (now_done - ts) >= 10.0]:
                    recent_map.pop(old_k, None)
                recent_map[inst_key] = (now_done, dict(res_payload))
            self._suppress_screen_until = now_done + 2.2
        return res_payload

    async def _dispatch_browser_or_system_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "inspect_live_screen_detail":
            return await asyncio.to_thread(self._inspect_live_screen_hd, str(args.get("question") or ""))
        if name == "open_chrome_profile_url":
            raw_urls = args.get("urls")
            clean_urls = (
                [str(u).strip() for u in raw_urls if str(u).strip()]
                if isinstance(raw_urls, (list, tuple))
                else []
            )
            raw_target = str(
                args.get("url_or_site")
                or args.get("url")
                or args.get("query")
                or (clean_urls[0] if clean_urls else "https://www.google.com")
            )
            open_payload: dict[str, Any] = {
                "url": raw_target,
                "profile_hint": str(args.get("profile_hint") or ""),
            }
            if clean_urls:
                open_payload["urls"] = clean_urls
            tool_res = await self._execute_via_executor(
                "open_browser_url",
                open_payload,
                task_id="voice_chrome",
                step_id="s_open",
            )
            if tool_res.ok:
                self._suppress_screen_until = time.monotonic() + 2.2
            return {"ok": tool_res.ok, "output": tool_res.output, "verified": tool_res.verified}
        if name == "analyze_web_page_dom":
            wb_res = await self._execute_via_executor(
                "analyze_web_page",
                {"url": str(args.get("url") or "https://example.com")},
                task_id="voice_web",
                step_id="s_wb",
            )
            return {"ok": wb_res.ok, "output": wb_res.output}
        # control_laptop_system
        act = str(args.get("action") or "evaluate_laptop").strip().lower()
        tgt = str(args.get("target") or "").strip()
        dry_run = bool(args.get("dry_run", False))
        mapped_tool = "evaluate_laptop_health" if act == "evaluate_laptop" else "manage_background_apps"
        mapped_args = {"include_startup": True} if act == "evaluate_laptop" else {"action": act, "target": tgt, "dry_run": dry_run}
        sys_res = await self._execute_via_executor(
            mapped_tool,
            mapped_args,
            task_id=f"voice_sys_{act}",
            step_id="s_sys",
        )
        return self._coerce_executor_result(sys_res)

    async def _dispatch_trading_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "analyze_trading_market":
            from jarvis.tools.trading import fetch_market_analysis

            return await asyncio.to_thread(
                fetch_market_analysis,
                str(args.get("symbol") or "BTC-USD"),
                str(args.get("interval") or "1d"),
            )
        if name == "calculate_trading_risk":
            from jarvis.tools.trading import calculate_position_risk

            return await asyncio.to_thread(
                calculate_position_risk,
                float(args.get("capital") or 0),
                float(args.get("risk_percent") or 1.0),
                float(args.get("entry_price") or 0),
                float(args.get("stop_loss") or 0),
                float(args.get("take_profit") or 0.0),
            )
        if name == "run_trading_backtest":
            from jarvis.tools.trading import fetch_market_analysis, run_strategy_backtest

            def _bt() -> dict[str, Any]:
                sym = str(args.get("symbol") or "BTC-USD")
                mkt = fetch_market_analysis(sym, str(args.get("interval") or "1d"), "6mo")
                if not mkt.get("ok"):
                    return mkt
                out_bt = run_strategy_backtest(mkt["closes"])
                out_bt["symbol"] = mkt["symbol"]
                return out_bt

            return await asyncio.to_thread(_bt)
        if name == "paper_trade_action":
            pt_res = await self._execute_via_executor(
                "paper_trade_simulator",
                args,
                task_id="voice_paper",
                step_id="s_pt",
            )
            return {"ok": pt_res.ok, "output": pt_res.output}
        fin_res = await self._execute_via_executor(
            name,
            args,
            task_id=f"voice_{name}",
            step_id="s_fin",
        )
        return fin_res.output if isinstance(fin_res.output, dict) else {"ok": fin_res.ok, "output": fin_res.output}

    async def _dispatch_delegated_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "autonomous_inquiry_loop" and str(args.get("action") or "").strip().lower() == "start":
            self._inquiry_started_in_turn = True
        ledger = getattr(self.runtime.voice, "command_ledger", None)
        cmd_entry: dict[str, Any] | None = None
        prev_completed_target = ""
        if name == "open_or_focus_app":
            raw_targ = str(
                args.get("app_name")
                or args.get("app")
                or args.get("query")
                or args.get("name")
                or args.get("target")
                or ""
            ).strip()
            clean_targ = (_extract_clean_desktop_app_name(raw_targ) or raw_targ) if raw_targ else ""
            if clean_targ and str(args.get("app_name") or "").strip() != clean_targ:
                args = {**args, "app_name": clean_targ}
            if ledger is not None:
                prev_latest = ledger.latest_actionable()
                if prev_latest and prev_latest.get("status") == "completed":
                    prev_completed_target = str(prev_latest.get("target") or "")
                cmd_entry = ledger.register_command(
                    raw_text=f"abre {clean_targ}",
                    verb="abre",
                    target=clean_targ,
                    tool_name="open_or_focus_app",
                    status="executing",
                )
        vis_res = await self._execute_via_executor(name, args, task_id=f"voice_{name}", step_id="s_v")
        out_dict = self._coerce_executor_result(vis_res)
        if cmd_entry is not None and ledger is not None:
            if vis_res.ok and isinstance(out_dict, dict) and out_dict.get("ok"):
                ledger.mark_status(cmd_entry["command_id"], "completed", target=str(out_dict.get("app") or cmd_entry["target"]))
                if prev_completed_target and prev_completed_target.lower() != str(out_dict.get("app") or "").lower():
                    out_dict["previous_target_already_opened"] = prev_completed_target
            else:
                ledger.mark_status(cmd_entry["command_id"], "failed")
        return out_dict

    @staticmethod
    def _normalize_visual_goal(goal: str) -> str:
        folded = fold_accents(str(goal or ""))
        return " ".join(re.findall(r"[a-z0-9]+", folded))

    @classmethod
    def _is_similar_visual_goal(cls, goal_a: str, goal_b: str) -> bool:
        a = cls._normalize_visual_goal(goal_a)
        b = cls._normalize_visual_goal(goal_b)
        if not a and not b:
            return True
        if not a or not b:
            return False
        if a == b:
            return True
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        if len(shorter) >= 8 and shorter in longer:
            return True
        toks_a = set(a.split())
        toks_b = set(b.split())
        if not toks_a or not toks_b:
            return False
        overlap = len(toks_a & toks_b)
        union = len(toks_a | toks_b)
        if union > 0 and (overlap / union) >= 0.65:
            return True
        min_len = min(len(toks_a), len(toks_b))
        return min_len >= 3 and (overlap / min_len) >= 0.80

    _VISUAL_MEDIA_PLATFORMS: frozenset[str] = frozenset(
        {"youtube", "spotify", "soundcloud", "twitch", "netflix", "tiktok"}
    )
    _VISUAL_MEDIA_INTENT_RE = re.compile(
        r"\b(?:"
        r"play|music|musica|song|songs|cancion|canciones|video|videos|search|busca(?:r)?|"
        r"reproduc(?:e|ir)|pon(?:me|er)?|click|clic|watch|stream|listen|escuch(?:a|ar)|track|mix|results|resultados|"
        r"unmute|mute|volume|volumen|silencia(?:r)?|silencio|sonido|audio|"
        r"pausa(?:r)?|pause|resume|reanuda(?:r)?|activa(?:r)?|desactiva(?:r)?"
        r")\b",
        flags=re.IGNORECASE,
    )

    @staticmethod
    def _extract_visual_platform(goal: str, norm_url: str = "") -> str:
        if norm_url:
            candidate = norm_url if "://" in norm_url else f"https://{norm_url}"
            host = (urllib.parse.urlparse(candidate).hostname or "").lower().strip(".")
            if host.startswith("www."):
                host = host[4:]
            if host in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
                return "youtube"
            if "spotify.com" in host:
                return "spotify"
            if "soundcloud.com" in host:
                return "soundcloud"
            if "twitch.tv" in host:
                return "twitch"
            if "netflix.com" in host:
                return "netflix"
            if "tiktok.com" in host:
                return "tiktok"
            if "facebook.com" in host:
                return "facebook"
            if "instagram.com" in host:
                return "instagram"
            if host == "mail.google.com":
                return "gmail"
            if host in ("x.com", "twitter.com"):
                return "x"
        g_low = fold_accents(str(goal or ""))
        if re.search(r"\byou\s*tube\b", g_low):
            return "youtube"
        for plat in ("spotify", "soundcloud", "twitch", "netflix", "tiktok", "facebook", "instagram", "gmail"):
            if re.search(rf"\b{plat}\b", g_low):
                return plat
        return ""

    @classmethod
    def _is_same_platform_media_goal(
        cls,
        goal_a: str,
        url_a: str,
        goal_b: str,
        url_b: str,
    ) -> bool:
        plat_a = cls._extract_visual_platform(goal_a, url_a)
        plat_b = cls._extract_visual_platform(goal_b, url_b)
        if not plat_a or plat_a != plat_b or plat_a not in cls._VISUAL_MEDIA_PLATFORMS:
            return False
        return bool(
            cls._VISUAL_MEDIA_INTENT_RE.search(fold_accents(str(goal_a or "")))
            and cls._VISUAL_MEDIA_INTENT_RE.search(fold_accents(str(goal_b or "")))
        )

    @staticmethod
    def _normalize_visual_start_url(url: str) -> str:
        raw = str(url or "").strip()
        if not raw:
            return ""
        candidate = raw
        if "://" not in candidate:
            if "." in candidate and not any(ch.isspace() for ch in candidate):
                candidate = f"https://{candidate}"
            else:
                return candidate.lower().rstrip("/")
        parsed = urllib.parse.urlparse(candidate)
        scheme = (parsed.scheme or "https").lower()
        host = (parsed.hostname or "").lower().strip(".")
        if host.startswith("www."):
            host = host[4:]
        if not host:
            return raw.lower().rstrip("/")
        port_part = ""
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
            port_part = f":{port}"
        raw_path = urllib.parse.unquote(parsed.path or "")
        clean_path = re.sub(r"/+", "/", raw_path).rstrip("/")
        norm_path = urllib.parse.quote(clean_path, safe="/:@!$&'()*+,;=-._~") if clean_path else ""
        norm_query = ""
        if parsed.query:
            q_pairs = sorted(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
            norm_query = urllib.parse.urlencode(q_pairs, doseq=True)
        out = f"{scheme}://{host}{port_part}{norm_path}"
        if norm_query:
            out = f"{out}?{norm_query}"
        return out

    @staticmethod
    def _window_title_matches_url_host(title: str, url: str) -> bool:
        tl = str(title or "").strip().lower()
        if not tl or "chrome" not in tl:
            return False
        page_tl = re.sub(r"\s*[-–—]\s*google\s+chrome\s*$", "", tl).strip()
        if not page_tl:
            return False
        raw = str(url or "").strip()
        if not raw:
            return False
        candidate = raw if "://" in raw else f"https://{raw}"
        parsed = urllib.parse.urlparse(candidate)
        host = (parsed.hostname or "").lower().strip(".")
        if host.startswith("www."):
            host = host[4:]
        if not host:
            return False
        if host in page_tl:
            return True
        if host in ("x.com", "twitter.com"):
            return bool(
                "twitter" in page_tl
                or re.search(r"(?:^|[\s/|–—-])x(?:\s*[-–—/]|$)", page_tl)
            )
        aliases = LiveVoiceBridge._VISUAL_HOST_TITLE_ALIASES
        if host in aliases:
            return any(tok in page_tl for tok in aliases[host])
        parts = [p for p in host.split(".") if p]
        if len(parts) >= 2:
            base_domain = ".".join(parts[-2:])
            if base_domain != "google.com" and base_domain in aliases:
                return any(tok in page_tl for tok in aliases[base_domain])
        generic_tlds = {
            "com", "org", "net", "io", "ai", "co", "app", "dev", "www", "web",
            "mail", "m", "tv", "mx", "es", "ar", "pe", "cl", "uk", "br", "de", "fr",
        }
        meaningful = [p for p in parts if p not in generic_tlds]
        if meaningful:
            root_tok = max(meaningful, key=len)
            if len(root_tok) >= 4 and root_tok in page_tl:
                return True
        return False

    @classmethod
    def _is_mid_task_spoken_redirection(cls, text: str) -> bool:
        """Detects a genuine spoken mid-task redirection/correction while ignoring noise and casual/polite remarks."""
        clean = str(text or "").strip()
        if not clean or not cls._has_meaningful_speech_text(clean):
            return False
        if (
            _SKYDIVE_STOP_WORD_RE.search(clean)
            or _SKYDIVE_SILENCE_TURN_RE.search(clean)
            or _SKYDIVE_PAUSE_RE.search(clean)
            or _SKYDIVE_RESUME_RE.search(clean)
        ):
            return False
        if _SKYDIVE_REDIRECTION_RE.search(clean):
            return True
        folded = fold_accents(clean).lower()
        return bool(_SKYDIVE_ACTIONABLE_REDIRECT_CUE_RE.search(folded))

    @staticmethod
    def _infer_skydive_action_status(name: str, args: dict[str, Any]) -> str:
        """Maps an actionable Skydive tool call to an instant Spanish HUD status pill label."""
        tname = str(name or "").strip().lower()
        act = str(args.get("action") or "").strip().lower()
        mode = str(args.get("mode") or "").strip().lower()
        if tname == "guide_on_screen" or mode == "guide":
            return "Señalando…"
        if tname == "find_on_screen":
            return "Buscando en pantalla…"
        if tname == "research_and_prepare_solution":
            return "Investigando solución…"
        if act == "steer":
            return "Redirigiendo…"
        goal_f = fold_accents(str(args.get("goal") or args.get("query") or args.get("resume_note") or ""))
        if any(k in goal_f for k in ("soporte", "reclamacion", "reclamo", "reembolso", "devolucion", "ticket", "ayuda", "queja", "disputa")):
            return "Buscando soporte…"
        if any(k in goal_f for k in ("formulario", "llena ", "rellena ", "completa ", "campos", "datos del")):
            return "Llenando formulario…"
        return "Actuando…"

    def _emit_speculative_action_readiness(self, name: str, args: dict[str, Any]) -> str:
        """Immediately boosts screen-stream cadence and updates HUD status when an actionable Skydive task begins."""
        self._active_visual_boost_until = max(
            self._active_visual_boost_until,
            time.monotonic() + self.SCREEN_BOOST_WINDOW_S,
        )
        label = self._infer_skydive_action_status(name, args)
        bus = getattr(self.runtime, "event_bus", None)
        if bus is not None and hasattr(bus, "publish"):
            try:
                bus.publish("agent.skydive_bar", {"action": "status", "status": label})
            except Exception:
                pass
        return label

    def _capture_interrupted_visual_context(self, *, redirect_text: str = "") -> dict[str, Any] | None:
        """Snapshots active visual task goal, URL, window title, and partial steps_log summary so redirection preserves progress."""
        with self._visual_op_lock:
            prev_goal = (self._visual_op_raw_goal or self._visual_op_last_goal).strip()
            prev_url = (self._visual_op_last_url or self._visual_op_last_opened_url).strip()
            turn_seq = self._user_turn_seq
        if not prev_goal and not prev_url:
            return None
        try:
            win_title = str(get_foreground_window_title() or "").strip()
        except Exception:
            win_title = ""
        steps_summary: list[str] = []
        steps_completed = 0
        filled_fields: list[str] = []
        try:
            sess_path = self._visual_latest_session_path()
            if sess_path.is_file():
                saved = json.loads(sess_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    raw_log = saved.get("steps_log")
                    if isinstance(raw_log, list) and raw_log:
                        steps_completed = len(raw_log)
                        for st in raw_log[-6:]:
                            if not isinstance(st, dict):
                                continue
                            act = str(st.get("action") or "").strip()
                            lbl = str(
                                st.get("element_label")
                                or st.get("label")
                                or st.get("url")
                                or st.get("opened")
                                or st.get("text")
                                or ""
                            ).strip()[:40]
                            if act or lbl:
                                steps_summary.append(f"{act}:{lbl}" if (act and lbl) else (act or lbl))
                    raw_fields = saved.get("filled_fields")
                    if isinstance(raw_fields, list):
                        filled_fields = [str(f).strip()[:40] for f in raw_fields if str(f).strip()][:12]
        except Exception:
            pass
        ctx = {
            "previous_goal": prev_goal,
            "previous_url": prev_url,
            "window_title": win_title,
            "redirect_text": str(redirect_text or "").strip(),
            "steps_completed": steps_completed,
            "steps_log_summary": steps_summary,
            "filled_fields": filled_fields,
            "turn_seq": turn_seq,
            "ts": time.monotonic(),
        }
        with self._visual_op_lock:
            self._last_interrupted_visual_context = ctx
        return ctx

    async def _run_visual_operator_serialized(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        op_action = str(args.get("action") or "run").strip().lower()
        raw_goal = str(args.get("goal") or args.get("resume_note") or "").strip()
        norm_goal = self._normalize_visual_goal(raw_goal) or f"__action:{op_action}"
        raw_url = str(args.get("start_url") or args.get("url") or "").strip()
        norm_url = self._normalize_visual_start_url(raw_url)
        profile_hint = str(args.get("profile_hint") or "").strip()
        should_preempt = False
        should_check_strip_url = False
        my_run_id = 0
        my_preempt_gen = 0
        redirect_ctx: dict[str, Any] | None = None

        if op_action == "resume":
            self._visual_paused = False
            v_res = getattr(self.runtime, "voice", None)
            if v_res is not None and hasattr(v_res, "cognitive_state"):
                v_res.cognitive_state.update(paused=False)

        with self._visual_op_lock:
            now = time.monotonic()
            is_new_user_turn = (
                self._user_turn_seq > 0
                and self._visual_op_user_turn_seq != self._user_turn_seq
            )
            same_live_user_turn = (
                op_action == "run"
                and self._user_turn_seq > 0
                and self._visual_op_user_turn_seq == self._user_turn_seq
            )
            same_turn_or_untracked = not is_new_user_turn

            if self._visual_op_inflight:
                elapsed = now - self._visual_op_started_ts
                same_url_inflight = bool(
                    same_turn_or_untracked and norm_url and norm_url == self._visual_op_last_url
                )
                same_media_inflight = (
                    op_action == "run"
                    and same_turn_or_untracked
                    and elapsed <= self._VISUAL_DEDUP_WINDOW_S
                    and self._is_same_platform_media_goal(
                        raw_goal,
                        norm_url,
                        self._visual_op_last_goal,
                        self._visual_op_last_url,
                    )
                )
                if (
                    same_live_user_turn
                    or same_media_inflight
                    or (
                        same_turn_or_untracked
                        and elapsed <= self._VISUAL_DEDUP_WINDOW_S
                        and (
                            self._is_similar_visual_goal(norm_goal, self._visual_op_last_goal)
                            or same_url_inflight
                        )
                    )
                ):
                    return {
                        "ok": True,
                        "status": "already_running",
                        "deduplicated": True,
                        "summary_es": "Ya estoy ejecutando esa acción en pantalla en este momento.",
                    }
                should_preempt = True
                self._visual_op_preempt_gen += 1
                my_preempt_gen = self._visual_op_preempt_gen
                if self._visual_op_run_id > 0:
                    self._visual_op_cancelled_runs.add(self._visual_op_run_id)
            else:
                last_res = self._visual_op_last_result
                if (
                    op_action == "run"
                    and same_turn_or_untracked
                    and isinstance(last_res, dict)
                    and str(last_res.get("status") or "").strip().lower() == "completed"
                    and self._visual_op_finished_ts > 0.0
                ):
                    since_done = now - self._visual_op_finished_ts
                    same_url_done = bool(norm_url and norm_url == self._visual_op_last_url)
                    try:
                        steps_done = int(last_res.get("steps_completed") or 0)
                    except (TypeError, ValueError):
                        steps_done = 0
                    same_goal_with_steps = (
                        steps_done > 0
                        and self._is_similar_visual_goal(norm_goal, self._visual_op_last_goal)
                    )
                    same_media_done = self._is_same_platform_media_goal(
                        raw_goal,
                        norm_url,
                        self._visual_op_last_goal,
                        self._visual_op_last_url,
                    )
                    same_turn_post_done = (
                        self._user_turn_seq > 0
                        and self._visual_op_user_turn_seq == self._user_turn_seq
                        and since_done <= 8.0
                        and (same_url_done or same_goal_with_steps or same_media_done)
                    )
                    if (
                        since_done <= self._VISUAL_POST_DONE_DEDUP_WINDOW_S
                        and (same_url_done or same_goal_with_steps)
                    ) or same_turn_post_done:
                        return {
                            **last_res,
                            "deduplicated": True,
                            "already_done_do_not_repeat": True,
                        }

                if (
                    op_action == "run"
                    and norm_url
                    and not profile_hint
                    and norm_url == self._visual_op_last_opened_url
                    and self._visual_op_last_opened_ts > 0.0
                    and (now - self._visual_op_last_opened_ts) <= self._VISUAL_SAME_URL_STRIP_WINDOW_S
                ):
                    should_check_strip_url = True

                if (
                    op_action in ("run", "steer")
                    and isinstance(self._last_interrupted_visual_context, dict)
                    and (now - float(self._last_interrupted_visual_context.get("ts") or 0.0)) <= 20.0
                ):
                    redirect_ctx = dict(self._last_interrupted_visual_context)
                    self._last_interrupted_visual_context = None

                self._visual_op_run_id += 1
                my_run_id = self._visual_op_run_id
                self._visual_op_inflight = True
                self._visual_op_last_goal = norm_goal
                self._visual_op_raw_goal = raw_goal
                self._visual_op_last_url = norm_url
                self._visual_op_started_ts = now
                self._visual_op_user_turn_seq = self._user_turn_seq

        if should_preempt:
            redirect_ctx = self._capture_interrupted_visual_context(redirect_text=raw_goal)
            bus_pre = getattr(self.runtime, "event_bus", None)
            try:
                from jarvis.tools.visual_agent import trigger_visual_safety_stop

                trigger_visual_safety_stop()
            except Exception:
                pass
            if bus_pre is not None and hasattr(bus_pre, "publish"):
                try:
                    bus_pre.publish(
                        "agent.redirecting",
                        {
                            "status": "Redirigiendo…",
                            "redirect_text": raw_goal[:240],
                            "source": "visual_preempt",
                        },
                    )
                    bus_pre.publish("agent.skydive_bar", {"action": "status", "status": "Redirigiendo…"})
                except Exception:
                    pass
            deadline = time.monotonic() + self._VISUAL_PREEMPT_WAIT_S
            while time.monotonic() < deadline:
                with self._visual_op_lock:
                    if self._visual_op_preempt_gen != my_preempt_gen:
                        return {
                            "ok": True,
                            "status": "superseded",
                            "superseded": True,
                            "summary_es": "Instrucción reemplazada por una corrección más reciente.",
                        }
                    if not self._visual_op_inflight:
                        break
                await asyncio.sleep(0.015)
            with self._visual_op_lock:
                if self._visual_op_preempt_gen != my_preempt_gen:
                    return {
                        "ok": True,
                        "status": "superseded",
                        "superseded": True,
                        "summary_es": "Instrucción reemplazada por una corrección más reciente.",
                    }
                now_post = time.monotonic()
                if (
                    op_action == "run"
                    and norm_url
                    and not profile_hint
                    and norm_url == self._visual_op_last_opened_url
                    and self._visual_op_last_opened_ts > 0.0
                    and (now_post - self._visual_op_last_opened_ts) <= self._VISUAL_SAME_URL_STRIP_WINDOW_S
                ):
                    should_check_strip_url = True
                self._last_interrupted_visual_context = None
                self._visual_op_run_id += 1
                my_run_id = self._visual_op_run_id
                self._visual_op_inflight = True
                self._visual_op_last_goal = norm_goal
                self._visual_op_raw_goal = raw_goal
                self._visual_op_last_url = norm_url
                self._visual_op_started_ts = now_post
                self._visual_op_user_turn_seq = self._user_turn_seq

        dispatch_args = dict(args)
        if (
            redirect_ctx is not None
            and op_action in ("run", "steer")
            and not str(dispatch_args.get("resume_note") or "").strip()
        ):
            prev_g = str(redirect_ctx.get("previous_goal") or "").strip()
            prev_w = str(redirect_ctx.get("window_title") or "").strip()
            prev_u = str(redirect_ctx.get("previous_url") or "").strip()
            prev_steps = list(redirect_ctx.get("steps_log_summary") or [])
            same_or_no_url = (not norm_url) or (norm_url == prev_u)
            if prev_g and same_or_no_url and not str(dispatch_args.get("target_app") or "").strip():
                if not self._is_similar_visual_goal(norm_goal, prev_g):
                    note = f"Redirección en vivo sobre tarea previa ('{prev_g[:140]}')"
                    if prev_w:
                        note += f" en ventana '{prev_w[:80]}'"
                    if prev_steps:
                        note += f". Pasos previos completados: {', '.join(prev_steps[:5])}"
                    note += ". Continúa desde el estado actual de la pantalla sin reiniciar desde cero."
                    dispatch_args["resume_note"] = note
                    if not norm_url:
                        dispatch_args.setdefault("focus_browser", True)
        stripped_start_url = False
        if should_check_strip_url:
            try:
                fg_title = str(get_foreground_window_title() or "")
            except Exception:
                fg_title = ""
            if self._window_title_matches_url_host(fg_title, norm_url):
                dispatch_args.pop("start_url", None)
                dispatch_args.pop("url", None)
                dispatch_args["focus_browser"] = True
                stripped_start_url = True

        res: dict[str, Any] | None = None
        try:
            res = await self._dispatch_delegated_tool(name, dispatch_args)
            return res
        finally:
            finished_now = time.monotonic()
            opened_norm_url = ""
            if isinstance(res, dict):
                res_status = str(res.get("status") or "").strip().lower()
                if norm_url and not stripped_start_url and (
                    res.get("ok")
                    or res_status
                    in ("completed", "yielded_to_user", "unverified", "in_progress", "awaiting_user_input", "stopped_by_user")
                ):
                    opened_norm_url = norm_url
                steps_log = res.get("steps_log")
                if isinstance(steps_log, list):
                    for st in reversed(steps_log):
                        if isinstance(st, dict) and str(st.get("action") or "").strip().lower() == "open_url":
                            st_url = self._normalize_visual_start_url(
                                str(st.get("url") or st.get("opened") or "")
                            )
                            if st_url:
                                opened_norm_url = st_url
                                break
                if res.get("ok"):
                    suppress_s = 0.35 if self._is_skydive_silent() else 1.8
                    self._suppress_screen_until = max(
                        self._suppress_screen_until,
                        finished_now + suppress_s,
                    )
            with self._visual_op_lock:
                if opened_norm_url:
                    self._visual_op_last_opened_url = opened_norm_url
                    self._visual_op_last_opened_ts = finished_now
                if self._visual_op_run_id == my_run_id:
                    self._visual_op_inflight = False
                    self._visual_op_finished_ts = finished_now
                    self._visual_op_last_result = dict(res) if isinstance(res, dict) else None

    async def _run_voice_tool_body(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        adapter = getattr(self.runtime, "realtime_adapter", None)
        resilience = getattr(adapter, "resilience", None) if adapter is not None else None
        if resilience is not None and name != "realtime_behavior_adaptation" and resilience.is_circuit_open(name):
            return {
                "ok": False,
                "circuit_open": True,
                "error": f"Circuito de resiliencia abierto temporalmente para '{name}' tras fallos repetidos.",
            }
        if name in self._VISUAL_BOOST_TOOLS:
            self._emit_speculative_action_readiness(name, args)
        elif name == "run_jarvis_tool":
            inner_tool = str(args.get("tool_name") or "").strip()
            if inner_tool in self._VISUAL_BOOST_TOOLS:
                self._emit_speculative_action_readiness(inner_tool, args)
        if name == "run_jarvis_tool":
            return await self._dispatch_run_jarvis_tool(args)
        if name == "change_jarvis_voice":
            return self._dispatch_change_voice(args)
        if name == "execute_jarvis_mission":
            return await self._dispatch_mission(args)
        if name in self._BROWSER_OR_SYSTEM_TOOLS:
            return await self._dispatch_browser_or_system_tool(name, args)
        if name in self._TRADING_DIRECT_TOOLS or name in self._FINANCE_EXECUTOR_TOOLS:
            return await self._dispatch_trading_tool(name, args)
        if name in self._FAST_SYNC_EXECUTOR_TOOLS:
            fast_res = await self._execute_via_executor(
                name,
                args,
                task_id=f"voice_fast_{name}",
                step_id="s_fast",
                sync_fast=True,
            )
            return self._coerce_executor_result(fast_res)
        if name in ("operate_screen_and_web", "guide_on_screen", "find_on_screen", "interact_with_screen"):
            raw_tapp = str(args.get("target_app") or "").strip()
            if raw_tapp and not str(args.get("start_url") or args.get("url") or "").strip():
                goal_txt = str(
                    args.get("goal")
                    or args.get("query")
                    or args.get("target_description")
                    or ""
                ).strip()
                sanitized_tapp = _normalize_visual_target_app(
                    raw_tapp,
                    goal=goal_txt,
                    active_window_title=self._get_effective_active_window_title(),
                    user_utterance=self._last_user_utterance,
                )
                if sanitized_tapp != raw_tapp:
                    args = {**args, "target_app": sanitized_tapp}
        if name == "operate_screen_and_web":
            v_obj = getattr(self.runtime, "voice", None)
            if v_obj is not None:
                if not str(args.get("speed") or "").strip():
                    args = {**args, "speed": str(getattr(v_obj, "skydive_speed", "turbo") or "turbo")}
                op_act_pre = str(args.get("action") or "run").strip().lower()
                if (
                    op_act_pre == "run"
                    and not str(args.get("mode") or "").strip()
                    and str(getattr(v_obj, "skydive_action_mode", "act") or "act").lower() == "guide"
                ):
                    goal_low = str(args.get("goal") or "").lower()
                    if not any(w in goal_low for w in ("clic", "click", "abre", "reproduce", "pon ", "pausa", "escribe", "envía", "envia", "desliza", "scroll", "hazlo")):
                        args = {**args, "mode": "guide"}
            op_action = str(args.get("action") or "run").strip().lower()
            if op_action in self._VISUAL_ACTIVE_ACTIONS:
                return await self._run_visual_operator_serialized(name, args)
        if name in self._DELEGATED_EXECUTOR_TOOLS:
            return await self._dispatch_delegated_tool(name, args)
        return {"error": f"Herramienta no reconocida: {name}"}

    async def _execute_single_voice_call(self, call: Any) -> types.FunctionResponse:
        args = dict(call.args) if call.args else {}
        sub_target = str(args.get("tool_name") or "").strip() if call.name == "run_jarvis_tool" else ""
        if call.name == "operate_screen_and_web" or sub_target == "operate_screen_and_web":
            timeout_s = 75.0
        elif (
            call.name
            in (
                "autonomous_web_self_learn",
                "synthesize_scientific_research",
                "evolve_new_capability",
                "send_whatsapp_voice_note",
                "generate_document",
                "find_on_screen",
                "research_and_prepare_solution",
            )
            or sub_target in ("find_on_screen", "research_and_prepare_solution")
        ):
            timeout_s = 45.0
        else:
            timeout_s = 25.0
        t0 = time.perf_counter()
        try:
            res = await asyncio.wait_for(self._run_voice_tool_body(str(call.name), args), timeout=timeout_s)
        except asyncio.TimeoutError:
            res = {"ok": False, "error": f"Tiempo de espera agotado en {call.name}"}
        except Exception as exc:
            res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            telemetry = getattr(self.runtime.voice, "latency_telemetry", None)
            if telemetry is not None:
                try:
                    telemetry.record("tool_exec_ms", elapsed_ms)
                except Exception:
                    pass

        adapter = getattr(self.runtime, "realtime_adapter", None)
        resilience = getattr(adapter, "resilience", None) if adapter is not None else None
        if resilience is not None and not (isinstance(res, dict) and res.get("circuit_open")):
            tool_ok = isinstance(res, dict) and bool(res.get("ok", True)) and not bool(res.get("error"))
            err_msg = str(res.get("error") or "") if isinstance(res, dict) else ""
            try:
                resilience.record_tool_outcome(str(call.name), tool_ok, error=err_msg)
            except Exception:
                pass

        fr_kwargs: dict[str, Any] = {
            "id": getattr(call, "id", None),
            "name": call.name,
            "response": {"result": res},
        }
        if "extended-thinking" not in self.model and hasattr(types, "FunctionResponseScheduling"):
            # Nunca interrumpir una frase que JARVIS está pronunciando; encolar para cuando quede libre.
            fr_kwargs["scheduling"] = types.FunctionResponseScheduling.WHEN_IDLE
        return types.FunctionResponse(**fr_kwargs)

    @staticmethod
    def _summarize_bg_research(res: dict[str, Any]) -> str:
        if not isinstance(res, dict):
            return str(res)[:700]
        if res.get("learned_summary_es"):
            return str(res["learned_summary_es"])[:700]
        if res.get("evolution_summary_es"):
            return str(res["evolution_summary_es"])[:700]
        if res.get("synthesis_markdown"):
            return str(res["synthesis_markdown"])[:700]
        if res.get("error"):
            return f"Error: {res['error']}"[:700]
        return json.dumps(res, ensure_ascii=False)[:700]

    def _is_model_speaking(self, *, grace_s: float = 0.75) -> bool:
        if self._model_turn_active:
            return True
        gate = getattr(self.runtime.voice, "gate", None)
        if gate is not None and bool(getattr(gate, "is_speaking", False)):
            return True
        with self._buf_lock:
            if len(self._audio_buf) > 0:
                return True
        if self._last_model_audio_ts > 0.0 and (time.monotonic() - self._last_model_audio_ts) < grace_s:
            return True
        return False

    async def _wait_until_turn_idle(
        self,
        session: Any,
        *,
        max_wait_s: float = 18.0,
        grace_s: float = 0.75,
        poll_s: float = 0.12,
    ) -> bool:
        deadline = time.monotonic() + max_wait_s
        user_wait_deadline = time.monotonic() + min(1.8, max_wait_s)
        while self.running and self._session is session and time.monotonic() < deadline:
            model_busy = self._is_model_speaking(grace_s=grace_s)
            user_busy = self._pending_user_speech_since is not None and time.monotonic() < user_wait_deadline
            if not model_busy and not user_busy:
                return True
            await asyncio.sleep(poll_s)
        return bool(self.running and self._session is session)

    async def _run_background_voice_research(
        self,
        session: Any,
        send_lock: asyncio.Lock,
        call: Any,
        target_desc: str,
        dispatch_ts: float = 0.0,
    ) -> None:
        bus = getattr(self.runtime, "event_bus", None)
        latest = {"detail": ""}
        sub_id = None
        if bus is not None and hasattr(bus, "subscribe"):
            def _on_prog(_topic: str, payload: dict[str, Any]) -> None:
                d = str((payload or {}).get("detail") or "").strip()
                if d:
                    latest["detail"] = d

            try:
                sub_id = bus.subscribe("agent.research_progress", _on_prog)
            except Exception:
                sub_id = None

        exec_task = asyncio.create_task(
            asyncio.wait_for(self._run_voice_tool_body(str(call.name), dict(call.args or {})), timeout=45.0)
        )
        try:
            done_ack, _ = await asyncio.wait({exec_task}, timeout=1.1)
            if (
                not done_ack
                and self.running
                and self._session is session
                and self._last_model_audio_ts < dispatch_ts
                and not self._is_model_speaking(grace_s=1.0)
            ):
                try:
                    async with send_lock:
                        await session.send_realtime_input(
                            text=(
                                f"[CONFIRMA AHORA EN VOZ ALTA]: Di en máximo 5 palabras "
                                f"'Ya me encargo de {target_desc}' y quédate investigando en silencio hasta terminar."
                            )
                        )
                except Exception:
                    pass

            # Esperar silenciosamente a que termine toda la investigación antes de anunciar resultados completos.
            try:
                res = await exec_task
            except asyncio.TimeoutError:
                res = {"ok": False, "error": f"Tiempo de espera agotado en {call.name}"}
            except Exception as exc:
                res = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}

            summary_txt = self._summarize_bg_research(res)
            if self.running and self._session is session:
                if self._bg_announce_lock is None:
                    self._bg_announce_lock = asyncio.Lock()
                async with self._bg_announce_lock:
                    ready = await self._wait_until_turn_idle(session, max_wait_s=20.0, grace_s=1.2)
                    if ready:
                        async with send_lock:
                            await session.send_realtime_input(
                                text=(
                                    f"[INVESTIGACIÓN COMPLETADA EN TU NAVEGADOR APARTE ({call.name})]: {summary_txt}. "
                                    "Cuéntale ahora al usuario de forma natural y clara qué descubriste."
                                )
                            )
        except asyncio.CancelledError:
            exec_task.cancel()
        except Exception:
            pass
        finally:
            if bus is not None and sub_id is not None and hasattr(bus, "unsubscribe"):
                try:
                    bus.unsubscribe(sub_id)
                except Exception:
                    pass

    async def _handle_tool_batch(self, session: Any, send_lock: asyncio.Lock, calls: list[Any]) -> None:
        self._active_tool_calls += len(calls)
        self._first_unanswered_speech_ts = None
        self._pending_user_speech_since = None
        try:
            async_research_calls: list[Any] = []
            regular_calls: list[Any] = []
            for fc in calls:
                c_name = str(getattr(fc, "name", ""))
                c_args = dict(getattr(fc, "args", None) or {})
                c_act = str(c_args.get("action") or "").lower()
                inq_act = c_act or "status"
                inq_mode = str(c_args.get("mode") or "").lower()
                is_async_inquiry = c_name == "autonomous_inquiry_loop" and (
                    inq_act in ("run_web_loop", "run_window_loop")
                    or (inq_act in ("start", "approve") and inq_mode in ("window_chat", "web_cloud"))
                )
                is_proposal_or_control_web = c_name == "autonomous_web_self_learn" and (
                    c_act in ("propose", "reject") or bool(c_args.get("propose_only", False))
                )
                is_async_research = (
                    c_name in self._ASYNC_NARRATED_RESEARCH_TOOLS
                    and c_name != "autonomous_inquiry_loop"
                    and not is_proposal_or_control_web
                    and not (
                        c_name == "evolve_new_capability"
                        and (c_act or "evolve") in ("list", "rollback")
                    )
                ) or is_async_inquiry
                if is_async_research:
                    async_research_calls.append(fc)
                else:
                    regular_calls.append(fc)

            all_responses: list[types.FunctionResponse] = []
            dispatch_ts = time.monotonic()
            for fc in async_research_calls:
                c_args = dict(getattr(fc, "args", None) or {})
                target_desc = str(
                    c_args.get("topic_hint")
                    or c_args.get("goal")
                    or c_args.get("query_or_topic")
                    or c_args.get("topic")
                    or c_args.get("instruction")
                    or "temas de frontera elegidos por iniciativa propia"
                ).strip() or "temas de frontera elegidos por iniciativa propia"
                bg_task = asyncio.create_task(
                    self._run_background_voice_research(session, send_lock, fc, target_desc, dispatch_ts=dispatch_ts)
                )
                self._bg_research_tasks.add(bg_task)
                bg_task.add_done_callback(self._bg_research_tasks.discard)
                fr_kw: dict[str, Any] = {
                    "id": getattr(fc, "id", None),
                    "name": fc.name,
                    "response": {
                        "result": {
                            "ok": True,
                            "status": "investigando_en_segundo_plano",
                            "browser": "navegador_web_aislado_propio",
                            "target": target_desc,
                            "speak_immediately": (
                                f"Confirma brevemente en máximo 5 palabras solo si aún no hablaste sobre '{target_desc}'; "
                                "investiga en silencio y entrega la respuesta completa al terminar sin cortarte."
                            ),
                        }
                    },
                }
                if "extended-thinking" not in self.model and hasattr(types, "FunctionResponseScheduling"):
                    fr_kw["scheduling"] = types.FunctionResponseScheduling.WHEN_IDLE
                all_responses.append(types.FunctionResponse(**fr_kw))

            if regular_calls:
                for fc in regular_calls:
                    fc_name = str(getattr(fc, "name", "") or "")
                    fc_args = dict(getattr(fc, "args", None) or {})
                    if fc_name in self._VISUAL_BOOST_TOOLS:
                        self._emit_speculative_action_readiness(fc_name, fc_args)
                    elif fc_name == "run_jarvis_tool":
                        sub_t = str(fc_args.get("tool_name") or "").strip()
                        if sub_t in self._VISUAL_BOOST_TOOLS:
                            self._emit_speculative_action_readiness(sub_t, fc_args)
                reg_responses = await asyncio.gather(*(self._execute_single_voice_call(fc) for fc in regular_calls))
                all_responses.extend(reg_responses)

            async with send_lock:
                await session.send_tool_response(function_responses=all_responses)
            if (
                regular_calls
                and self.running
                and self._session is session
                and any(
                    (
                        str(getattr(fc, "name", ""))
                        in (
                            "operate_screen_and_web",
                            "guide_on_screen",
                            "find_on_screen",
                            "research_and_prepare_solution",
                            "open_or_focus_app",
                            "control_chrome_tabs",
                        )
                        or (
                            str(getattr(fc, "name", "")) == "run_jarvis_tool"
                            and str((getattr(fc, "args", None) or {}).get("tool_name") or "").strip()
                            in (
                                "operate_screen_and_web",
                                "guide_on_screen",
                                "find_on_screen",
                                "research_and_prepare_solution",
                                "open_or_focus_app",
                                "control_chrome_tabs",
                            )
                        )
                    )
                    for fc in regular_calls
                )
            ):
                try:
                    await self._push_fresh_screen_frame_now(session, send_lock)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            now_after_tool = time.monotonic()
            self._last_tool_finished_ts = now_after_tool
            self._first_unanswered_speech_ts = None
            self._pending_user_speech_since = now_after_tool
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger = getattr(self.runtime, "logger", None)
            if logger is not None:
                logger.warning(f"Error enviando respuesta de herramienta en LiveVoiceBridge: {type(exc).__name__}: {str(exc)[:180]}")
        finally:
            self._active_tool_calls = max(0, self._active_tool_calls - len(calls))

    async def _handle_tool_call(self, session: Any, send_lock: asyncio.Lock, call: Any) -> None:
        await self._handle_tool_batch(session, send_lock, [call])

    def _schedule_inquiry_followup(
        self,
        session: Any,
        send_lock: asyncio.Lock,
        step_res: dict[str, Any],
    ) -> None:
        async def _push_followup() -> None:
            ready = await self._wait_until_turn_idle(session, max_wait_s=16.0, grace_s=0.9)
            if not ready:
                return
            if step_res.get("should_continue") and step_res.get("next_question"):
                turn_num = int(step_res.get("turn") or 1)
                partner = str(step_res.get("target_partner") or "ChatGPT")
                insight = str(step_res.get("learned_insight") or "")[:180]
                next_q = str(step_res["next_question"])
                prompt = (
                    f"[BUCLE DE CONSULTA AUTÓNOMA · TURNO {turn_num}]: Ya guardaste en memoria lo aprendido ('{insight}'). "
                    f"Si aún no lanzaste la siguiente pregunta al cerrar tu frase anterior, pregúntale ahora en voz alta a {partner}: "
                    f"\"{next_q}\" y sigue profundizando hasta que el usuario diga 'detente'."
                )
            elif step_res.get("stopped_reason"):
                reason = str(step_res["stopped_reason"])
                prompt = (
                    f"[BUCLE DE CONSULTA AUTÓNOMA FINALIZADO]: {reason}. "
                    "Informa brevemente al usuario en español que detuviste el bucle y qué aprendiste."
                )
            else:
                return
            try:
                async with send_lock:
                    await session.send_realtime_input(text=prompt)
            except Exception:
                pass

        t = asyncio.create_task(_push_followup())
        self._bg_research_tasks.add(t)
        t.add_done_callback(self._bg_research_tasks.discard)

    def _submit_io(
        self,
        label: str,
        fn: Any,
        *args: Any,
        **kwargs: Any,
    ) -> concurrent.futures.Future[Any] | None:
        pool = getattr(self, "_io_pool", None)
        if pool is None:
            return None
        profiler = getattr(getattr(self.runtime, "voice", None), "async_profiler", None)

        def _timed_run() -> Any:
            t0 = time.perf_counter()
            ok = True
            try:
                return fn(*args, **kwargs)
            except Exception:
                ok = False
                raise
            finally:
                if profiler is not None:
                    profiler.record_offloaded_io(label, (time.perf_counter() - t0) * 1000.0, ok=ok)

        try:
            fut = pool.submit(_timed_run)
        except RuntimeError:
            return None
        pending = getattr(self, "_pending_io_futures", None)
        if pending is not None:
            pending.add(fut)
            fut.add_done_callback(pending.discard)
        return fut

    async def _monitor_event_loop_lag(
        self,
        *,
        interval_s: float = 0.25,
        max_ticks: int | None = None,
    ) -> None:
        loop = asyncio.get_running_loop()
        evt = self._stop_evt or asyncio.Event()
        profiler = getattr(getattr(self.runtime, "voice", None), "async_profiler", None)
        ticks = 0
        try:
            while self.running and (max_ticks is None or ticks < max_ticks):
                step_s = max(0.02, float(interval_s))
                t_expected = loop.time() + step_s
                try:
                    await asyncio.wait_for(evt.wait(), timeout=step_s)
                    return
                except asyncio.TimeoutError:
                    pass
                lag_ms = max(0.0, (loop.time() - t_expected) * 1000.0)
                if profiler is not None:
                    profiler.record_loop_lag(lag_ms)
                ticks += 1
        except asyncio.CancelledError:
            return

    def _persist_voice_buffers(self, in_buf: list[str], out_buf: list[str]) -> None:
        u_txt = "".join(in_buf).strip()
        j_txt = "".join(out_buf).strip()
        in_buf.clear()
        out_buf.clear()
        bus = getattr(self.runtime, "event_bus", None)
        store = getattr(self.runtime, "store", None)
        voice = getattr(self.runtime, "voice", None)
        cur_voice = str(getattr(voice, "voice_name", "Kore") or "Kore")
        offload_loop = self._loop is not None and self._loop.is_running()

        def _write_turn(role: str, speaker: str, content: str) -> None:
            try:
                store.append_conversation_turn(
                    role=role,
                    speaker=speaker,
                    content=content,
                    channel="voice",
                )
            except Exception:
                pass

        if u_txt:
            if bus is not None:
                bus.publish("voice.transcript", {"speaker": "Tú", "text": u_txt})
            if store is not None:
                if not (offload_loop and self._submit_io("store.append_conversation_turn", _write_turn, "user", "Tú", u_txt) is not None):
                    _write_turn("user", "Tú", u_txt)
        if j_txt:
            silent_now = self._is_skydive_silent()
            if silent_now:
                self._publish_skydive_bar_text(j_txt, streaming=False)
            if bus is not None:
                bus.publish(
                    "voice.transcript",
                    {
                        "speaker": "NOVA",
                        "text": j_txt,
                        "voice_source": "skydive_text" if silent_now else "live",
                        "voice_name": cur_voice,
                        "voice_label": "Skydive · Solo texto" if silent_now else f"Voz en vivo · {cur_voice}",
                    },
                )
            if store is not None:
                if not (offload_loop and self._submit_io("store.append_conversation_turn", _write_turn, "assistant", "NOVA", j_txt) is not None):
                    _write_turn("assistant", "NOVA", j_txt)

    async def _receive_loop(self, session: Any, send_lock: asyncio.Lock) -> None:
        in_buf: list[str] = []
        out_buf: list[str] = []
        is_ext_thinking = "extended-thinking" in self.model
        turn_toggled_silent: bool | None = None
        user_turn_bumped = False
        redirect_stop_sent_for_turn = False
        silence_sent_for_turn = False
        visual_cue_pushed_for_turn = False
        last_tool_turn_u_txt = ""
        prev_in_ts = 0.0

        try:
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
                            self._model_thinking = True
                            self._pending_user_speech_since = None
                            self.runtime.event_bus.publish("agent.thinking", {"active": True})
                        elif ist_u.endswith("IDLE"):
                            self._model_thinking = False
                            self.runtime.event_bus.publish("agent.thinking", {"active": False})
                            self.runtime.event_bus.publish("agent.cursor", {"state": "idle"})

                    sru = getattr(msg, "session_resumption_update", None)
                    if sru and getattr(sru, "resumable", True) and getattr(sru, "new_handle", None):
                        self._resume_handle = str(sru.new_handle)
                        self._save_persisted_resume_handle(self._resume_handle)

                    go_away = getattr(msg, "go_away", None)
                    if go_away is not None:
                        self._go_away_received = True
                        logger = getattr(self.runtime, "logger", None)
                        if logger is not None:
                            logger.info(
                                "GoAway recibido en Gemini Live; reconectando sesión de forma transparente",
                                extra={
                                    "extra_data": {
                                        "time_left": str(getattr(go_away, "time_left", "")),
                                        "has_handle": bool(self._resume_handle),
                                    }
                                },
                            )
                        self._persist_voice_buffers(in_buf, out_buf)
                        return

                    sc = msg.server_content
                    if sc:
                        if sc.interrupted is True:
                            self._model_turn_active = False
                            self._model_thinking = False
                            self._pending_user_speech_since = None
                            self._first_unanswered_speech_ts = None
                            self._suppress_playback_until = 0.0
                            turn_toggled_silent = None
                            user_turn_bumped = False
                            redirect_stop_sent_for_turn = False
                            silence_sent_for_turn = False
                            visual_cue_pushed_for_turn = False
                            self.interrupt_audio()
                            self._persist_voice_buffers(in_buf, out_buf)

                        if sc.model_turn and sc.model_turn.parts:
                            suppressing = self._suppress_playback_until > 0.0 and time.monotonic() < self._suppress_playback_until
                            if not suppressing:
                                self._model_turn_active = True
                            if not is_ext_thinking:
                                self._model_thinking = False
                            self._pending_user_speech_since = None
                            self._first_unanswered_speech_ts = None
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    if not suppressing:
                                        self._last_model_audio_ts = time.monotonic()
                                    self._greeting_spoken = True
                                    self._greeting_pending_since = None
                                    self.enqueue_pcm(part.inline_data.data)
                                elif getattr(part, "text", None) and self._is_skydive_silent():
                                    self._greeting_spoken = True
                                    self._greeting_pending_since = None
                                    out_buf.append(str(part.text))
                                    self._publish_skydive_bar_text("".join(out_buf), streaming=True)

                        if sc.input_transcription and sc.input_transcription.text:
                            chunk_txt = str(sc.input_transcription.text)
                            in_buf.append(chunk_txt)
                            now_in = time.monotonic()
                            gap_s = (now_in - prev_in_ts) if prev_in_ts > 0.0 else 999.0
                            prev_in_ts = now_in
                            with self._visual_op_lock:
                                op_active_now = bool(self._visual_op_inflight)
                                op_started_now = float(self._visual_op_started_ts or 0.0)
                            if gap_s >= 1.25 or (
                                op_active_now
                                and op_started_now > 0.0
                                and (now_in - op_started_now) >= 0.35
                                and not redirect_stop_sent_for_turn
                            ):
                                user_turn_bumped = False
                            if not user_turn_bumped and self._has_meaningful_speech_text(chunk_txt):
                                with self._visual_op_lock:
                                    self._user_turn_seq += 1
                                user_turn_bumped = True
                                redirect_stop_sent_for_turn = False
                                silence_sent_for_turn = False
                                visual_cue_pushed_for_turn = False
                            if self._suppress_playback_until > 0.0 and (now_in - self._last_user_audio_ts) >= 0.12:
                                self._suppress_playback_until = 0.0
                            self._last_user_audio_ts = now_in
                            listen_mode = str(getattr(getattr(self.runtime, "voice", None), "listen_mode", "continuous") or "continuous").lower()
                            acc_raw = "".join(in_buf).strip()
                            if acc_raw:
                                self._last_user_utterance = acc_raw
                            if not visual_cue_pushed_for_turn and acc_raw:
                                if self._maybe_trigger_visual_cue_boost(acc_raw, duration_s=18.0):
                                    visual_cue_pushed_for_turn = True
                            acc_low = acc_raw.lower()
                            toggle = detect_skydive_silent_voice_toggle(acc_low)
                            if toggle is not None and toggle != turn_toggled_silent and toggle != self._is_skydive_silent():
                                turn_toggled_silent = toggle
                                self.set_skydive_silent_mode(toggle, source="voice_instant")
                            if self._is_skydive_silent() and acc_low:
                                bus_in = getattr(self.runtime, "event_bus", None)
                                if bus_in is not None:
                                    try:
                                        bus_in.publish("agent.skydive_bar", {"action": "user", "text": acc_raw[-90:]})
                                    except Exception:
                                        pass
                            v_cog = getattr(getattr(self.runtime, "voice", None), "cognitive_state", None)
                            paused_now = bool(self._visual_paused or (v_cog is not None and bool(getattr(v_cog, "paused", False))))
                            # Strict 4-state separation:
                            # 1) Callar -> audio ONLY (never cancels visual/orchestrator tasks or flips silent mode)
                            if not silence_sent_for_turn and _SKYDIVE_SILENCE_TURN_RE.search(acc_raw):
                                silence_sent_for_turn = True
                                self._handle_silence_turn(source="voice_instant")
                            # 2) Cancelar -> hard stop all active work (visual + orchestrator + audio + held inputs)
                            elif not redirect_stop_sent_for_turn and (
                                (
                                    (op_active_now or paused_now or self._active_tool_calls > 0)
                                    and _SKYDIVE_STOP_WORD_RE.search(acc_raw)
                                )
                                or _SKYDIVE_STOP_WORD_RE.match(acc_raw)
                            ):
                                redirect_stop_sent_for_turn = True
                                self._cancel_all_active_work(source="voice_instant", publish_bar_text=False)
                            # 3) Pausar -> freeze active visual op cleanly with can_resume=True + "Pausado"
                            elif (
                                op_active_now
                                and not paused_now
                                and not redirect_stop_sent_for_turn
                                and _SKYDIVE_PAUSE_RE.search(acc_raw)
                            ):
                                redirect_stop_sent_for_turn = True
                                self._pause_active_visual_op(source="voice_instant")
                            # 4) Reanudar -> unpause cleanly when paused
                            elif paused_now and _SKYDIVE_RESUME_RE.search(acc_raw):
                                self._resume_paused_visual_op(source="voice_instant")
                            # 5) Corregir -> silent preemption + agent.redirecting (NEVER agent.safety_stop)
                            elif (
                                op_active_now
                                and user_turn_bumped
                                and not redirect_stop_sent_for_turn
                                and self._is_mid_task_spoken_redirection(acc_raw)
                            ):
                                redirect_stop_sent_for_turn = True
                                self._trigger_visual_redirect(redirect_text=acc_raw, source="voice_instant")
                            wake_satisfied = listen_mode != "wakeword" or ("nova" in acc_low or "jarvis" in acc_low)
                            if (
                                self._has_meaningful_speech_text(chunk_txt)
                                and wake_satisfied
                                and self._active_tool_calls == 0
                                and not self._active_tool_tasks
                                and not self._is_voice_muted_or_paused()
                            ):
                                self._pending_user_speech_since = now_in
                                if self._first_unanswered_speech_ts is None:
                                    self._first_unanswered_speech_ts = now_in

                        if sc.output_transcription and sc.output_transcription.text:
                            if not is_ext_thinking:
                                self._model_thinking = False
                            self._greeting_spoken = True
                            self._greeting_pending_since = None
                            self._pending_user_speech_since = None
                            self._first_unanswered_speech_ts = None
                            out_buf.append(sc.output_transcription.text)
                            if self._is_skydive_silent():
                                self._publish_skydive_bar_text("".join(out_buf), streaming=True)
                            coord = getattr(self.runtime.voice, "output_coordinator", None)
                            dedup = getattr(self.runtime.voice, "deduplicator", None)
                            if coord is not None and dedup is not None and coord.is_live_repeating_fallback("".join(out_buf), deduplicator=dedup):
                                self.interrupt_audio(suppress_old_turn_s=0.8)
                                out_buf.clear()

                        if sc.turn_complete:
                            self._model_turn_active = False
                            if not is_ext_thinking:
                                self._model_thinking = False
                            self._pending_user_speech_since = None
                            self._first_unanswered_speech_ts = None
                            self._suppress_playback_until = 0.0
                            turn_toggled_silent = None
                            user_turn_bumped = False
                            redirect_stop_sent_for_turn = False
                            silence_sent_for_turn = False
                            visual_cue_pushed_for_turn = False
                            self.flush_turn_audio()
                            coord = getattr(self.runtime.voice, "output_coordinator", None)
                            if coord is not None:
                                coord.end_output("live")
                            turn_u_txt = "".join(in_buf).strip() or last_tool_turn_u_txt
                            last_tool_turn_u_txt = ""
                            self._persist_voice_buffers(in_buf, out_buf)
                            ra = getattr(self.runtime, "realtime_adapter", None)
                            if turn_u_txt and ra is not None:
                                def _safe_observe(txt: str = turn_u_txt) -> None:
                                    try:
                                        ra.observe_interaction(txt, channel="voice")
                                    except Exception:
                                        pass

                                if self._submit_io("realtime_adapter.observe_interaction", _safe_observe) is None:
                                    _safe_observe()
                            was_inquiry_start = self._inquiry_started_in_turn
                            self._inquiry_started_in_turn = False
                            inq = getattr(self.runtime, "inquiry_engine", None)
                            if (
                                not was_inquiry_start
                                and turn_u_txt
                                and inq is not None
                                and bool(getattr(inq, "active", False))
                                and str(getattr(inq, "mode", "")) == "voice_dialogue"
                            ):
                                step_res = inq.process_external_reply(turn_u_txt, source_label=inq.target_partner)
                                if step_res.get("should_continue") or step_res.get("stopped_reason"):
                                    self._schedule_inquiry_followup(session, send_lock, step_res)

                    if msg.tool_call and msg.tool_call.function_calls:
                        self._model_thinking = False
                        self._pending_user_speech_since = None
                        self._first_unanswered_speech_ts = None
                        user_turn_bumped = False
                        redirect_stop_sent_for_turn = False
                        silence_sent_for_turn = False
                        if in_buf:
                            last_tool_turn_u_txt = "".join(in_buf).strip()
                            self._persist_voice_buffers(in_buf, [])
                        tool_task = asyncio.create_task(
                            self._handle_tool_batch(session, send_lock, list(msg.tool_call.function_calls)),
                            name="voice_tool_batch",
                        )
                        self._active_tool_tasks.add(tool_task)
                        tool_task.add_done_callback(self._active_tool_tasks.discard)

                if not got_message:
                    break
        finally:
            if "".join(in_buf).strip() and not "".join(out_buf).strip():
                self._resume_handle = None
                self._save_persisted_resume_handle(None)
            self._persist_voice_buffers(in_buf, out_buf)
