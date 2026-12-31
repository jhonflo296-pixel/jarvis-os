from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import httpx

from jarvis.core.interfaces import SecretStore
from jarvis.memory.indexing import fold_accents
from jarvis.memory.learning import parse_learning_instruction
from jarvis.observability.metrics import MetricsRegistry
from jarvis.tools.google_flow_anime import parse_anime_request_params, parse_cinema_request_params

CREATE_NO_WINDOW = 0x08000000

OPENCODE_CLI_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
    Path.home() / ".opencode" / "bin" / "opencode.exe",
    Path.home() / ".local" / "bin" / "opencode.exe",
]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _is_port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, port)) == 0
    except Exception:
        return False


def _extract_retry_after_s(resp: Any) -> float | None:
    headers = getattr(resp, "headers", None)
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        if val > 0:
            return min(10.0, val)
    except Exception:
        return None
    return None


def _build_http_error_result(resp: Any) -> dict[str, Any]:
    code = int(getattr(resp, "status_code", 0) or 0)
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            err_obj = body.get("error")
            if isinstance(err_obj, dict):
                parts = [str(err_obj.get("status") or "").strip(), str(err_obj.get("message") or "").strip()]
                detail = " ".join(p for p in parts if p)[:140]
            elif isinstance(err_obj, str):
                detail = err_obj.strip()[:140]
    except Exception:
        txt = str(getattr(resp, "text", "") or "").strip()
        if txt:
            detail = txt[:140]
    err_msg = f"HTTP {code}: {detail}" if detail else f"HTTP {code}"
    out: dict[str, Any] = {"ok": False, "status_code": code, "error": err_msg}
    retry_after = _extract_retry_after_s(resp)
    if retry_after is not None:
        out["retry_after_s"] = retry_after
    return out


@dataclass(frozen=True)
class _ClauseContext:
    goal_text: str
    unquoted_raw: str
    unquoted_low: str
    non_url_low: str
    folded_unquoted: str
    folded_non_url: str
    step_prefix: str
    clean_goal_text: str = ""
    negated_categories: frozenset[str] = frozenset()


_MARKET_SYMBOLS: tuple[str, ...] = (
    "BTC",
    "ETH",
    "SOL",
    "NVDA",
    "AAPL",
    "MSFT",
    "TSLA",
    "ORO",
    "EURUSD",
    "SP500",
)
_MARKET_SYMBOLS_WITH_GOLD: tuple[str, ...] = (
    "BTC",
    "ETH",
    "SOL",
    "NVDA",
    "AAPL",
    "MSFT",
    "TSLA",
    "ORO",
    "GOLD",
    "EURUSD",
    "SP500",
)
_CHART_SYMBOLS: tuple[str, ...] = (
    "tesla",
    "apple",
    "nvidia",
    "amazon",
    "microsoft",
    "google",
    "meta",
    "bitcoin",
    "btc",
    "eth",
    "sol",
    "oro",
    "gold",
    "nvda",
    "aapl",
    "tsla",
    "msft",
)
_APP_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("notepad", "notepad"),
    ("bloc de notas", "bloc de notas"),
    ("calc", "calc"),
    ("calculadora", "calc"),
    ("chrome", "chrome"),
    ("edge", "edge"),
    ("explorer", "explorer"),
    ("explorador", "explorador"),
    ("code", "code"),
    ("comet", "comet"),
)
_SOCIAL_PLATFORMS: tuple[str, ...] = (
    "whatsapp",
    "messenger",
    "facebook",
    "instagram",
    "telegram",
    "twitter",
    "discord",
    "linkedin",
    "tiktok",
)
_WINDOWS_PANEL_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("administrador de tareas", "administrador de tareas"),
    ("gestor de tareas", "gestor de tareas"),
    ("task manager", "task manager"),
    ("taskmgr", "taskmgr"),
    ("panel de control", "panel de control"),
    ("monitor de recursos", "monitor de recursos"),
    ("configuracion de windows", "configuración de windows"),
    ("administrador de dispositivos", "administrador de dispositivos"),
    ("informacion del sistema", "información del sistema"),
)
_INVESTMENT_CONTEXT_CUES: tuple[str, ...] = (
    "inversion",
    "invertir",
    "financier",
    "comprar",
    "vender",
    "acciones",
    "cripto",
    "mercado",
    "bolsa",
    "portafolio",
    "cartera",
    "btc",
    "eth",
    "sol",
    "nvda",
    "aapl",
    "msft",
    "tsla",
    "oro",
    "gold",
    "eurusd",
    "sp500",
)
_VAN_FINANCIAL_CUES: tuple[str, ...] = (
    "calcula",
    "evalua",
    "tasa",
    "descuento",
    "inversion",
    "capital",
    "rentabilidad",
    "financier",
    "proyecto",
    "costo",
    "ganancia",
    "interes",
    "valor actual",
    "flujo",
    "tir",
)

# Precompiled hot regexes for <1ms deterministic clause planning (including under coverage tracing)
_QUOTE_SPAN_RE = re.compile(r"['\"][^'\"]*['\"]")
_QUOTED_CAPTURE_RE = re.compile(r"['\"]([^'\"]+)['\"]")
_URL_STRIP_RE = re.compile(r"https?://\S+|\bwww\.\S+")
_EMAIL_RE = re.compile(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+")
_HTTP_URL_RE = re.compile(r"https?://[^\s'\",;]+", flags=re.IGNORECASE)
_WWW_URL_RE = re.compile(r"\bwww\.[a-z0-9\-]+(?:\.[a-z]{2,})+(?:/[^\s'\",;]*)?", flags=re.IGNORECASE)
_NON_SPLIT_HEAD_RE = re.compile(r"^[¿¡\s]*(?:por\s+favor[,\s]+)?(?:(?:nova|jarvis)[,\s]+)?")
_SOCIAL_VERB_RE = re.compile(r"\b(?:escribe\w*|escribir|manda\w*|envia\w*|dile\w*|pon|ponle)\b")
_SOCIAL_SEND_RE = re.compile(r"\b(?:envia\w*|manda\w*)\b")
_LEARN_VERB_RE = re.compile(r"\b(?:aprende|capta)\b")
_MEET_SAL_RE = re.compile(r"\bsal\b")
_GF_OPEN_VERB_RE = re.compile(r"\b(?:abre|abrir|entra)\b|\bve\s+a\b")
_GF_SHOT_NUM_RE = re.compile(r"plano\s*(\d+)")
_GF_CINEMA_VERB_RE = re.compile(r"\b(?:genera|crea|haz|produce|dirige|automatiza|piensa|disena|planifica)\b")
_GF_CINEMA_NOUN_RE = re.compile(r"\b(?:video|videos|pelicula|cortometraje|corto|escena|trailer|comercial|secuencia)\b")
_GF_ANIME_HINT_RE = re.compile(r"\b(?:anime|sakuga|shonen|shinkai|ghibli|seinen|kyoani)\b")
_GF_MOVIE_ANIME_PHRASE_RE = re.compile(
    r"\b(?:estilo\s+anime|un\s+anime|una\s+pelicula|un\s+cortometraje|pelicula\s+de\s+anime|pelicula\s+anime|video\s+estilo\s+anime)\b"
)
_GF_VIDEO_DURATION_HINT_RE = re.compile(
    r"\b(?:video|videos|corto|cortometraje|pelicula|trailer|clip)\b"
    r"(?:[^.,;!?]{0,40})\b(?:"
    r"(?:\d+(?:[.,]\d+)?|un|uno|una|dos|tres|cuatro|cinco)\s*(?:minuto|minutos|min|segundo|segundos|seg)\b"
    r"|\d+\s*s\b"
    r"|medio\s+minuto\b"
    r"|minuto\s+y\s+medio\b"
    r")"
)
_GF_VIDEO_REQUEST_VERB_RE = re.compile(
    r"\b(?:quiero|hazme|haz|hacer|crea|creame|crear|genera|generame|generar|"
    r"produce|producir|dirige|dirigir|prepara|armame|arma|disena|planifica|necesito)\b"
)
_GF_NUMERIC_MINUTE_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:minuto|minutos|min)\b")
_GF_WORD_MINUTE_HALF_RE = re.compile(r"\b(?:un\s+)?minuto\s+y\s+medio\b", flags=re.IGNORECASE)
_GF_WORD_HALF_MINUTE_RE = re.compile(r"\bmedio\s+minuto\b", flags=re.IGNORECASE)
_GF_WORD_ONE_MINUTE_RE = re.compile(r"\bun\s+minuto\b", flags=re.IGNORECASE)
_GF_WORD_MINUTES_MAP_RE = re.compile(r"\b(dos|tres|cuatro|cinco)\s+minutos\b", flags=re.IGNORECASE)
_GF_NATURAL_LEAD_VERB_RE = re.compile(
    r"^(\s*(?:por\s+favor\s+)?(?:(?:nova|jarvis)[,\s]+)?)(?:quiero|hazme|creame|generame|armame|necesito)\s+",
    flags=re.IGNORECASE,
)
_SPANISH_MINUTES_WORDS: dict[str, int] = {"dos": 2, "tres": 3, "cuatro": 4, "cinco": 5}
_ORGANIZE_VERB_RE = re.compile(r"\b(?:organiza|organizar)\b")
_OPEN_DOC_VERB_RE = re.compile(r"\b(?:abre|abrir|abreme|muestrame)\b")
_OPEN_DOC_EXCLUDE_RE = re.compile(r"\b(?:genera|crea|escribe|haz|redacta|elabora|carpeta)\b")
_DOC_EXT_RE = re.compile(r"\.(?:txt|pdf|docx|md)\b", flags=re.IGNORECASE)
_GEN_DOC_VERB_RE = re.compile(r"\b(?:escribe|escribir|genera|generar|crea|crear|haz|hacer|redacta|redactar|elabora|elaborar)\b")
_DELETE_VERB_RE = re.compile(r"\b(?:elimina|eliminar|borra|borrar)\b")
_WRITE_FILE_VERB_RE = re.compile(r"\b(?:crea|crear|escribe|escribir|resumen|resumenes|archivo|archivos)\b")
_ADB_WORD_RE = re.compile(r"\badb\b")
_CLOSE_APP_VERB_RE = re.compile(r"\b(?:desactiva|desactivar|inhabilita|inhabilitar|deten|detener|cierra|cerrar)\b")
_CLOSE_APP_TARGET_HINT_RE = re.compile(r"\b(?:cierra|cerrar|deten|detener|desactiva|desactivar)\s+(?:el\s+|la\s+)?[a-z0-9_.\-]{2,}")
_CLOSE_APP_EXTRACT_RE = re.compile(
    r"\b(?:desactiva|desactivar|inhabilita|inhabilitar|det[eé]n|detener|cierra|cerrar)"
    r"(?:,\s*por\s+favor\s*,?\s*|\s+por\s+favor\s+|\s+)"
    r"(?:el\s+|la\s+|la\s+app\s+|el\s+proceso\s+)?"
    r"([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,35}?)(?=\s+(?:del\s+inicio|en\s+segundo\s+plano|en\s+el\s+inicio|de\s+segundo\s+plano|$))",
    flags=re.IGNORECASE,
)
_HW_WORD_RE = re.compile(r"\b(?:cpu|ram|disco)\b")
_VAN_UPPER_RE = re.compile(r"\bVAN\b")
_VAN_LOWER_RE = re.compile(r"\bvan\b")
_TIR_WORD_RE = re.compile(r"\btir\b")
_NAV_VERB_RE = re.compile(r"\b(?:abre|abrir|abreme|entra|muestrame|llevame)\b|\b(?:ve|ir)\s+a\b")
_ANALYZE_VERB_RE = re.compile(r"\banaliza\b")
_MARKET_WORD_RE = re.compile(r"\b(?:btc|eth|rsi|macd)\b")
_OPEN_APP_VERB_RE = re.compile(r"\b(?:abre|abrir|abreme|ejecuta|inicia|enfoca)\b")
_DESKTOP_OPEN_VERB_RE = re.compile(
    r"\b(?:abre|abrir|abreme|ejecuta|ejecutar|inicia|iniciar|enfoca|enfocar|lanza|lanzar|muestrame|mostrar|pasa\s+a)\b"
)
_NEGATED_BROWSER_RE = re.compile(
    r"\b(?:"
    r"sin\s+(?:(?:abrir|usar|entrar\s+(?:a|en))\s+)?(?:el\s+)?(?:navegador(?:\s+(?:web|(?:google\s+)?chrome))?|(?:google\s+)?chrome)"
    r"|(?:y\s+)?no\s+(?:(?:(?:la|lo|se)\s+)?(?:abras?|ejecutes?|abra|ejecute)\s+)?(?:(?:en|dentro\s+de(?:l)?)\s+)?(?:el\s+)?(?:navegador(?:\s+(?:web|(?:google\s+)?chrome))?|(?:google\s+)?chrome)"
    r"|(?:y\s+)?no\s+abras?\s+(?:el\s+)?(?:navegador(?:\s+(?:web|(?:google\s+)?chrome))?|(?:google\s+)?chrome)"
    r"|(?:en\s+(?:vez|lugar)\s+de)\s+(?:(?:abrir|usar)\s+)?(?:el\s+)?(?:navegador(?:\s+(?:web|(?:google\s+)?chrome))?|(?:google\s+)?chrome)"
    r"|fuera\s+de(?:l)?\s+(?:navegador(?:\s+(?:web|(?:google\s+)?chrome))?|(?:google\s+)?chrome)"
    r")\b",
    flags=re.IGNORECASE,
)
_DESKTOP_APP_INTENT_RE = re.compile(
    r"\(\s*(?:app|aplicaci[oó]n|escritorio|desktop|ventana\s+independiente)[^)]*\)"
    r"|\b(?:"
    r"aplicaci[oó]n\s+de\s+escritorio"
    r"|app\s+de\s+escritorio"
    r"|aplicativo|acceso\s+directo"
    r"|(?:en|de|del|desde)\s+(?:(?:el|mi|tu)\s+)?escritorio(?:\s+de\s+windows)?"
    r"|en\s+escritorio"
    r"|men[uú]\s+(?:de\s+)?inicio"
    r"|(?:como\s+)?ventana\s+independiente"
    r"|(?:fijad[oa]|anclad[oa])\s+en\s+(?:la\s+)?barra\s+de\s+tareas"
    r"|la\s+aplicaci[oó]n(?:\s+de)?"
    r"|la\s+app(?:\s+de)?"
    r"|el\s+programa(?:\s+de)?"
    r"|codex"
    r")\b",
    flags=re.IGNORECASE,
)
_EXPLICIT_WEB_INTENT_RE = re.compile(
    r"https?://|\bwww\."
    r"|\b(?:"
    r"p[aá]gina\s+web|sitio\s+web|aplicaci[oó]n\s+web|app\s+web|"
    r"en\s+(?:google\s+)?chrome|en\s+(?:el\s+|mi\s+|tu\s+)?navegador|"
    r"en\s+(?:una|la)\s+pesta[ñn]a|en\s+(?:mi|tu)\s+perfil|perfil\s+(?:de\s+)?chrome"
    r")\b",
    flags=re.IGNORECASE,
)
_TASKBAR_SETTINGS_HEAD_RE = re.compile(
    r"\b(?:abre|abrir|abreme|inicia|ejecuta|enfoca)\s+"
    r"(?!(?:la\s+)?barra\s+de\s+tareas\b|(?:los\s+)?ajustes\b|(?:la\s+)?configuracion\b|el\s+estado\b)",
)
_BARE_OPEN_TARGET_RE = re.compile(
    r"^(?:por\s+favor\s+)?(?:abre|abrir|[aá]breme|enfoca|inicia|ejecuta|lanza|mu[eé]strame)\s+"
    r"(?:la\s+carpeta|el\s+directorio|la\s+app(?:\s+de\s+escritorio)?|la\s+aplicaci[oó]n(?:\s+de\s+escritorio)?|el\s+aplicativo|el\s+programa)?\s*$",
    flags=re.IGNORECASE,
)
_FALLBACK_APP_EXTRACT_RE = re.compile(
    r"\b(?:abre|abrir|[aá]breme|enfoca|inicia|ejecuta)\s+"
    r"(?:(?:la\s+)?carpeta\s+|(?:el\s+)?directorio\s+|(?:el|la|los|las)\s+(?:app\s+|aplicaci[oó]n\s+|programa\s+)?|mi\s+)?"
    r"([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,40})",
    flags=re.IGNORECASE,
)
_DESKTOP_LEAD_FILLER_RE = re.compile(
    r"^[¿¡\s]*(?:"
    r"(?:por\s+favor|nova|jarvis|ya|oye|oiga|a\s+ver|entonces|bueno|pues|ok(?:ay)?|vale|listo|ahora)"
    r"[\s,;:]+"
    r")*"
    r"(?:(?:solo|s[oó]lo|solamente|[uú]nicamente)\s+)?",
    flags=re.IGNORECASE,
)
_STRIP_LEAD_BEFORE_OPEN_RE = re.compile(
    r"^[¿¡\s]*(?:"
    r"(?:por\s+favor|nova|jarvis|ya|oye|oiga|a\s+ver|entonces|bueno|pues|ok(?:ay)?|vale|listo|ahora)"
    r"[\s,;:]+"
    r")+"
    r"(?=(?:(?:solo|s[oó]lo|solamente|[uú]nicamente)\s+)?"
    r"(?:abre|abrir|[aá]breme|enfoca|enfocar|inicia|iniciar|ejecuta|ejecutar|lanza|lanzar|mu[eé]strame|pasa\s+a|ve\s+a|entra\s+(?:a|en))\b)",
    flags=re.IGNORECASE,
)
_DESKTOP_KNOWN_FOLDER_RE = re.compile(
    r"^(?:(?:abre|abrir|[aá]breme|enfoca|enfocar|inicia|iniciar|ejecuta|ejecutar|lanza|lanzar|mu[eé]strame)\s+)?"
    r"(?:(?:la\s+)?carpeta\s+(?:de\s+|del\s+)?|(?:el\s+)?directorio\s+(?:de\s+|del\s+)?|(?:el|la)\s+)?"
    r"(escritorio|desktop|descargas|downloads|documentos|documents|im[aá]genes|imagenes|pictures|m[uú]sica|musica|music|v[ií]deos|videos)"
    r"(?:\s+(?:por\s+favor|ahora\s+mismo|de\s+inmediato))?[.\s,;:?!\"']*$",
    flags=re.IGNORECASE,
)
_DESKTOP_VISUAL_WORD_RE = re.compile(r"\b(?:cursor|clic|click|automatiza\w*|opera\w*)\b", flags=re.IGNORECASE)
_DESKTOP_VISUAL_PREAMBLE_RE = re.compile(
    r"^(?:usa(?:ndo)?\s+(?:tu|el)\s+(?:propio\s+)?cursor(?:\s+para\s+\S+)?\s*(?:en|dentro\s+de|sobre)?\s*|"
    r"automatiza(?:r)?\s+(?:en|dentro\s+de|sobre)\s+|"
    r"opera(?:r)?\s+(?:en|dentro\s+de|sobre)\s+)",
    flags=re.IGNORECASE,
)
_DESKTOP_VISUAL_APP_ANCHOR_RE = re.compile(
    r"\b(?:en|dentro\s+de|sobre)\s+(?=(?:la\s+)?(?:app|aplicaci[oó]n)|(?:el\s+)?aplicativo|(?:el\s+)?programa|(?:una?\s+)?ventana\s+independiente|codex\b)",
    flags=re.IGNORECASE,
)
_DESKTOP_OPEN_VERB_HEAD_RE = re.compile(
    r"^(?:abre|abrir|[aá]breme|enfoca|enfocar|inicia|iniciar|ejecuta|ejecutar|lanza|lanzar|mu[eé]strame|pasa\s+a|ve\s+a|entra\s+(?:a|en))\s+",
    flags=re.IGNORECASE,
)
_DESKTOP_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:la\s+)?carpeta\s+(?:de\s+|del\s+)?"
    r"|(?:el\s+)?directorio\s+(?:de\s+|del\s+)?"
    r"|(?:la\s+)?(?:app|aplicaci[oó]n)\s+(?:de\s+(?:(?:mi|tu|el)\s+)?escritorio|independiente|nativa|local)(?:\s+(?:llamad[oa]|de))?\s+"
    r"|(?:el\s+)?aplicativo(?:\s+(?:de\s+escritorio|independiente|nativo|local))?(?:\s+(?:llamad[oa]|de))?\s+"
    r"|(?:la\s+)?(?:app|aplicaci[oó]n)(?:\s+(?:llamad[oa]|de))?\s+"
    r"|(?:el\s+)?acceso\s+directo(?:\s+(?:llamad[oa]|de|del|a))?\s+"
    r"|(?:el\s+)?(?:programa|software)(?:\s+(?:llamad[oa]|de))?\s+"
    r"|(?:una?\s+)?ventana(?:\s+independiente)?(?:\s+de)?\s+"
    r"|(?:el|la|los|las|mi|tu)\s+"
    r")",
    flags=re.IGNORECASE,
)
_DESKTOP_BARE_DESCRIPTOR_RE = re.compile(
    r"^(?:"
    r"(?:la\s+)?carpeta(?:\s+de)?|"
    r"(?:el\s+)?directorio(?:\s+de)?|"
    r"(?:la\s+)?(?:app|aplicaci[oó]n)(?:\s+de\s+escritorio)?(?:\s+de)?|"
    r"(?:el\s+)?aplicativo(?:\s+de)?|"
    r"(?:el\s+)?programa(?:\s+de)?|"
    r"(?:una?\s+)?ventana(?:\s+independiente)?"
    r")\s*$",
    flags=re.IGNORECASE,
)
_DESKTOP_PAREN_QUALIFIER_RE = re.compile(
    r"\s*\([^)]*\b(?:"
    r"app(?:\s+de\s+escritorio)?|aplicaci[oó]n(?:\s+de\s+escritorio)?|aplicativo|"
    r"escritorio(?:\s+de\s+windows)?|desktop|ventana\s+independiente|"
    r"men[uú]\s+(?:de\s+)?inicio|barra\s+de\s+tareas|windows(?:\s+(?:11|10))?|"
    r"sin\s+(?:abrir\s+|usar\s+)?(?:google\s+)?chrome|no\s+(?:en\s+)?(?:el\s+)?(?:navegador|chrome)"
    r")\b[^)]*\)",
    flags=re.IGNORECASE,
)
_DESKTOP_TAIL_RE = re.compile(
    r"(?:"
    r"\s*,?\s*(?:de\s+(?:manera|modo|forma)\s+que|para\s+que)\b.*"
    r"|\s*,?\s*(?:como|en)\s+(?:una?\s+)?ventana\s+independiente\b.*"
    r"|\s*,?\s*(?:que\s+(?:aparece|est[aá]|se\s+encuentra)\s+)?(?:desde|en)\s+(?:el\s+)?men[uú]\s+(?:de\s+)?inicio\b.*"
    r"|\s*,?\s*(?:que\s+(?:est[aá]|aparece|se\s+encuentra)\s+)?(?:fijad[oa]|anclad[oa])\s+en\s+(?:la\s+)?barra\s+de\s+tareas\b.*"
    r"|\s*,?\s*(?:desde|en|de)\s+(?:la\s+)?barra\s+de\s+tareas\b.*"
    r"|\s*,?\s*(?:(?:que\s+)?(?:aparece|est[aá]|se\s+encuentra|tengo|tienes|veo|ves)\s+)?(?:desde|en|de|del)\s+(?:(?:el|mi|tu)\s+)?escritorio(?:\s+de\s+windows)?\b.*"
    r"|\s*,?\s*(?:en|de|para)\s+windows(?:\s+(?:11|10))?\b.*"
    r"|\s*,?\s*(?:(?:pero|aunque|y)\s+)?(?:sin\s+(?:abrir|usar|entrar|escribir|guardar|crear|generar|modificar|editar|cambiar|borrar|eliminar|tocar|ejecutar|hacer|enviar|mandar|pulsar|presionar|calcular|operar|teclear|clicar|cliquear|mirar|observar|capturar)\b|no\s+(?:en|dentro|abras?|escribas?|guardes?|crees?|generes?|modifiques?|edites?|cambies?|borres?|elimines?|toques?|ejecutes?|hagas?|env[ií]es?|mandes?|pulses?|presiones?|calcules?|operes?|teclees?|cliques?|cliquees?|mires?|observes?|captures?)\b|y\s+no\b|en\s+(?:vez|lugar)\s+de\b|fuera\s+de(?:l)?\s+(?:navegador|chrome)\b).*"
    r"|\s+\bpara\s+(?:[a-záéíóúñ]{1,}(?:ar|er|ir)(?:se|lo|la|le|me|te|nos)?)\b.*"
    r"|\s*,?\s*(?:por\s+favor|ahora\s+mismo|de\s+inmediato|al\s+instante)\b.*"
    r")$",
    flags=re.IGNORECASE,
)
_DESKTOP_NON_TARGET_HEAD_RE = re.compile(
    r"^(?:haz|dar|dale|cliquear|clickea|presiona|pulsa|usa|automatiza)\b",
    flags=re.IGNORECASE,
)
_DESKTOP_BROWSER_NAMES = frozenset({"chrome", "google chrome", "navegador", "el navegador"})


def _extract_clean_desktop_app_name(goal_text: str) -> str:
    """Extracts a clean Windows desktop app or known-folder name from natural Spanish commands."""
    raw = _DESKTOP_LEAD_FILLER_RE.sub("", (goal_text or "").strip()).strip()
    if not raw:
        return ""

    m_folder = _DESKTOP_KNOWN_FOLDER_RE.match(raw)
    if m_folder:
        return m_folder.group(1).strip()

    if _DESKTOP_VISUAL_PREAMBLE_RE.match(raw) or _DESKTOP_VISUAL_WORD_RE.search(raw):
        m_anchor = _DESKTOP_VISUAL_APP_ANCHOR_RE.search(raw)
        if m_anchor:
            raw = raw[m_anchor.end() :].strip()
        else:
            raw = _DESKTOP_VISUAL_PREAMBLE_RE.sub("", raw).strip()

    raw = _DESKTOP_OPEN_VERB_HEAD_RE.sub("", raw).strip()
    if not raw or _DESKTOP_BARE_DESCRIPTOR_RE.match(raw.rstrip(" .,:;\"'?!")):
        return ""

    cleaned = _DESKTOP_PAREN_QUALIFIER_RE.sub("", raw).strip()
    cleaned = _DESKTOP_PREFIX_RE.sub("", cleaned).strip()
    if not cleaned or _DESKTOP_BARE_DESCRIPTOR_RE.match(cleaned.rstrip(" .,:;\"'?!")):
        return ""

    cleaned = _DESKTOP_TAIL_RE.sub("", cleaned)
    cleaned = _DESKTOP_PAREN_QUALIFIER_RE.sub("", cleaned).strip(" .,:;\"'?!")
    if not cleaned or _DESKTOP_BARE_DESCRIPTOR_RE.match(cleaned):
        return ""

    cleaned2 = _DESKTOP_PREFIX_RE.sub("", cleaned).strip(" .,:;\"'?!")
    if not cleaned2 or _DESKTOP_BARE_DESCRIPTOR_RE.match(cleaned2):
        return ""
    # Both the local planner and Live tool dispatch use Windows' final normalizer.
    from jarvis.tools.windows_control import normalize_desktop_app_query

    return normalize_desktop_app_query(cleaned2)
_RAG_WORD_RE = re.compile(r"\brag\b")
_VISUAL_RESUME_RE = re.compile(
    r"\b(?:ya\s+inicie\s+sesion|ya\s+puse\s+mis\s+datos|ya\s+ingrese|"
    r"ya\s+(?:resolvi|complete)\s+el\s+captcha|continua\s+con\s+la\s+tarea|"
    r"continua\s+la\s+tarea|sigue\s+con\s+la\s+tarea|continua\s+enlazando|continua\s+registrandote)\b"
)
_VISUAL_SCROLL_RE = re.compile(
    r"\b(?:desliza\w*|desplaza\w*|haz\s+scroll|hacer\s+scroll|scrollea\w*|scroll\s+(?:hacia\s+)?(?:arriba|abajo|en\b)|"
    r"baja\s+(?:la\s+lista|la\s+pagina|mas\s+abajo|hacia\s+abajo)|"
    r"sube\s+(?:la\s+lista|la\s+pagina|mas\s+arriba|hacia\s+arriba))\b"
)
_MEDIA_PLAY_PLATFORMS_PATTERN = (
    r"youtube\s+music|youtube|spotify|soundcloud|twitch|tiktok|netflix|facebook"
)
_VISUAL_MEDIA_PLAY_RE = re.compile(
    r"\b(?:"
    r"pon(?:me|er)?\s+(?:(?:un|una|unos|unas|algo\s+de)\s+)?(?:m[uú]sica|canci[oó]n|canciones|video|v[ií]deo|videos|v[ií]deos|pista|audio|playlist|mix|pel[ií]cula|serie|stream|directo|[aá]lbum|podcast|lo-?fi|jazz|rock|pop)\b"
    r"|pon(?:me|er)?\s+(?!un\s+mensaje\b|un\s+comentario\b|el\s+mensaje\b|la\s+publicaci[oó]n\b)[^.,;!?]{2,60}\s+en\s+(?:"
    + _MEDIA_PLAY_PLATFORMS_PATTERN
    + r")\b"
    r"|reproduc(?:e|ir)\b"
    r"|escuch(?:a|ar)\s+(?:(?:(?:un|una|algo\s+de)\s+)?(?:m[uú]sica|canci[oó]n|playlist|mix|podcast|lo-?fi|jazz)|[^.,;!?]{2,40}\s+en\s+(?:"
    + _MEDIA_PLAY_PLATFORMS_PATTERN
    + r"))\b"
    r")",
    flags=re.IGNORECASE,
)
_MEDIA_FOLLOWUP_PLAY_CLAUSE_RE = re.compile(
    r"^\s*(?:pon(?:me|er)?|reproduc(?:e|ir)|escuch(?:a|ar))\s+\S+",
    flags=re.IGNORECASE,
)
_SOCIAL_EXPLICIT_MSG_RE = re.compile(
    r"\b(?:escribe\w*|escribir|manda\w*|envia\w*|dile\w*|ponle|mensaje|comentario|publicacion)\b",
    flags=re.IGNORECASE,
)
_VISUAL_MEDIA_PAUSE_RE = re.compile(
    r"\b(?:"
    r"pausa(?:r)?\s+(?:el\s+v[ií]deo|el\s+video|los\s+v[ií]deos|los\s+videos|la\s+m[uú]sica|la\s+canci[oó]n|la\s+reproducci[oó]n)"
    r"|p[aá]usal[oa]s?"
    r"|despausa(?:r)?(?:\s+(?:el\s+v[ií]deo|el\s+video|la\s+m[uú]sica))?"
    r"|reanuda(?:r)?\s+(?:el\s+v[ií]deo|el\s+video|la\s+m[uú]sica|la\s+canci[oó]n)"
    r")\b",
    flags=re.IGNORECASE,
)
_YT_SEARCH_LEAD_RE = re.compile(
    r"^(?:por\s+favor[,\s]+)?(?:(?:nova|jarvis)[,\s]+)?"
    r"(?:(?:abre|abrir|[aá]breme)\s+(?:google\s+)?chrome\s*(?:[,;]\s*|y\s+(?:luego\s+|despu[eé]s\s+)?)?)?"
    r"(?:(?:abre|abrir|[aá]breme|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a)\s+youtube\s+(?:(?:y\s+(?:luego\s+|despu[eé]s\s+)?)|(?:[;,]\s*(?:luego\s+|despu[eé]s\s+)?))?)?"
    r"(?:busca\s+y\s+reproduce|pon(?:me|er)?|reproduc(?:e|ir))\s+",
    flags=re.IGNORECASE,
)
_YT_SEARCH_TRAIL_RE = re.compile(
    r"\s+(?:en|de|por|desde)\s+(?:mi\s+)?(?:youtube|el\s+navegador|google\s+chrome|chrome)\b.*$",
    flags=re.IGNORECASE,
)
_MEDIA_SEARCH_LEAD_RE = re.compile(
    r"^(?:por\s+favor[,\s]+)?(?:(?:nova|jarvis)[,\s]+)?"
    r"(?:(?:abre|abrir|[aá]breme)\s+(?:google\s+)?chrome\s*(?:[,;]\s*|y\s+(?:luego\s+|despu[eé]s\s+)?)?)?"
    r"(?:(?:abre|abrir|[aá]breme|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a)\s+"
    r"(?:youtube\s+music|youtube|spotify|soundcloud|twitch|tiktok|netflix|facebook)\s+"
    r"(?:(?:y\s+(?:luego\s+|despu[eé]s\s+)?)|(?:[;,]\s*(?:luego\s+|despu[eé]s\s+)?))?)?"
    r"(?:busca\s+y\s+reproduc(?:e|ir)|pon(?:me|er)?|reproduc(?:e|ir)|escuch(?:a|ar))\s+",
    flags=re.IGNORECASE,
)
_MEDIA_SEARCH_TRAIL_RE = re.compile(
    r"\s+(?:en|de|por|desde)\s+(?:mi\s+)?"
    r"(?:youtube\s+music|youtube|spotify|soundcloud|twitch|tiktok|netflix|facebook|el\s+navegador|google\s+chrome|chrome)\b.*$",
    flags=re.IGNORECASE,
)
_YT_GENERIC_MUSIC_RE = re.compile(
    r"^(?:una?\s+)?(?:m[uú]sica|canci[oó]n|video|v[ií]deo)?\s*(?:cualquiera|random|aleatori[ao]|algo(?:\s+de\s+m[uú]sica)?)(?:\s+random)?$",
    flags=re.IGNORECASE,
)
_STANDALONE_X_SITE_RE = re.compile(
    r"(?:(?:\b(?:abre|abrir|[aá]breme|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|ir\s+a|en|y)\s+|,\s*))"
    r"(x)"
    r"(?=$|[\s,;!?)\"']|\.(?!\w))(?!\s*(?:[=+\-*/\d]|minutos?|segundos?|horas?|veces\b|por\b))",
    flags=re.IGNORECASE,
)
_WEB_OR_OPEN_INTENT_FOR_X_RE = re.compile(
    r"\b(?:abre|abrir|[aá]breme|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|ir\s+a|"
    r"navega\s+a|chrome|navegador|pesta[ñn]a|sitio|p[aá]gina|perfil|red\s+social|twitter)\b",
    flags=re.IGNORECASE,
)


def _build_youtube_search_url(goal_text: str) -> str:
    """Builds a direct YouTube search URL for spoken music/video play commands."""
    cleaned = _YT_SEARCH_LEAD_RE.sub("", (goal_text or "").strip()).strip()
    cleaned = _YT_SEARCH_TRAIL_RE.sub("", cleaned).strip(" .,:;\"'¿?¡!")
    cleaned = re.sub(r"^(?:una?|el|la|los|las|algo\s+de)\s+", "", cleaned, flags=re.IGNORECASE).strip(" .,:;\"'")
    if not cleaned or _YT_GENERIC_MUSIC_RE.match(cleaned):
        cleaned = "música relajante mix"
    return "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(cleaned)


def _extract_platform_media_query(goal_text: str, *, default_music: str = "música relajante mix") -> str:
    cleaned = _MEDIA_SEARCH_LEAD_RE.sub("", (goal_text or "").strip()).strip()
    cleaned = _MEDIA_SEARCH_TRAIL_RE.sub("", cleaned).strip(" .,:;\"'¿?¡!")
    cleaned = re.sub(r"^(?:una?|unos|unas|el|la|los|las|algo\s+de)\s+", "", cleaned, flags=re.IGNORECASE).strip(" .,:;\"'")
    if not cleaned or _YT_GENERIC_MUSIC_RE.match(cleaned):
        return default_music
    return cleaned


def _build_platform_media_url(goal_text: str) -> str | None:
    """Builds a direct search URL for spoken media play commands across YouTube, Spotify, SoundCloud, Twitch, Netflix, TikTok, and Facebook."""
    folded = fold_accents((goal_text or "").lower())
    if not folded:
        return None
    if re.search(r"\byoutube\s+music\b", folded):
        q = _extract_platform_media_query(goal_text)
        return "https://music.youtube.com/search?q=" + urllib.parse.quote_plus(q)
    if re.search(r"\byoutube\b", folded):
        return _build_youtube_search_url(goal_text)
    if re.search(r"\bspotify\b", folded):
        q = _extract_platform_media_query(goal_text)
        return "https://open.spotify.com/search/" + urllib.parse.quote(q, safe="")
    if re.search(r"\bsoundcloud\b", folded):
        q = _extract_platform_media_query(goal_text)
        return "https://soundcloud.com/search?q=" + urllib.parse.quote_plus(q)
    if re.search(r"\btwitch\b", folded):
        q = _extract_platform_media_query(goal_text, default_music="")
        return ("https://www.twitch.tv/search?term=" + urllib.parse.quote_plus(q)) if q else "https://www.twitch.tv"
    if re.search(r"\bnetflix\b", folded):
        q = _extract_platform_media_query(goal_text, default_music="")
        return ("https://www.netflix.com/search?q=" + urllib.parse.quote_plus(q)) if q else "https://www.netflix.com"
    if re.search(r"\btik\s*tok\b", folded):
        q = _extract_platform_media_query(goal_text, default_music="")
        return ("https://www.tiktok.com/search?q=" + urllib.parse.quote_plus(q)) if q else "https://www.tiktok.com"
    if re.search(r"\bfacebook\b", folded):
        q = _extract_platform_media_query(goal_text, default_music="")
        return ("https://www.facebook.com/search/videos/?q=" + urllib.parse.quote_plus(q)) if q else "https://www.facebook.com/watch"
    return None
_VISUAL_WEB_AUTO_RE = re.compile(
    r"\b(?:enlaza\w*|vincula\w*|registrate|registrarte|registrarse|crea\s+una\s+cuenta|crear\s+cuenta|"
    r"(?:llena|rellena|completa)\s+el\s+formulario|configura\s+(?:el\s+)?dns|"
    r"automatiza\w*\s+en|usa\s+(?:tu|el)\s+(?:propio\s+)?cursor(?:\s+(?:para|en|dentro\s+de|sobre))\b|"
    r"desliza\w*|desplaza\w*|haz\s+scroll|hacer\s+scroll|scrollea\w*|scroll\s+(?:hacia\s+)?(?:arriba|abajo|en\b)|"
    r"baja\s+la\s+lista|sube\s+la\s+lista|"
    r"(?:mira|mirar|revisa|revisar|verifica|verificar|checa|checar|comprueba|comprobar|consulta|consultar|cuenta|contar)\s+"
    r"(?:si\s+tengo\s+(?:(?:un|una|algun\w*|mis?)\s+)?|si\s+hay\s+(?:(?:un|una|algun\w*)\s+)?|"
    r"cuant[ao]s?\s+|las?\s+|los?\s+|mis?\s+|en\s+mi\s+|en\s+el\s+|en\s+la\s+|qu[eé]\s+)"
    r"(?:suscripci[oó]n\w*|correo\w*|bandeja\w*|cuenta\w*|perfil\w*|pagos?|facturaci[oó]n|configuraci[oó]n|"
    r"pedidos?|plan(?:es)?|membres[ií]a\w*|elementos?|mensajes?|"
    r"portal|panel|facebook|youtube|instagram|gmail|netflix|amazon|cloudflare|spotify|discord|mercadolibre|mercado\s+libre|paypal|pagina|sitio))"
)
_VISUAL_SUPPORT_CLAIM_RE = re.compile(
    r"\b(?:"
    r"(?:haz|hacer|presenta(?:r)?|pon(?:er)?|abre|abrir|inicia(?:r)?|envia(?:r)?|registra(?:r)?|ingresa(?:r)?|crea(?:r)?|genera(?:r)?)\s+"
    r"(?:una?\s+|un\s+|el\s+|la\s+)?(?:reclamaci[oó]n|reclamo|queja|disputa|reembolso|devoluci[oó]n|"
    r"ticket(?:\s+de\s+soporte)?|solicitud\s+de\s+(?:soporte|reembolso|ayuda|devoluci[oó]n)|caso\s+de\s+soporte)"
    r"|(?:pide|pedir|solicita(?:r)?)\s+(?:una?\s+|un\s+)?(?:reembolso|devoluci[oó]n|ayuda|soporte|reclamo|reclamaci[oó]n)"
    r"|(?:ve|ir|entra(?:r)?|abre|abrir|navega(?:r)?|llevame)\s+(?:al?\s+|a\s+la\s+)?(?:soporte|centro\s+de\s+ayuda|atenci[oó]n\s+al\s+cliente|ayuda\s+y\s+soporte|libro\s+de\s+reclamaciones|reclamos)\b"
    r"|(?:soporte\s+(?:t[eé]cnico\s+)?de|ayuda\s+de|reclamaci[oó]n\s+en|reclamo\s+en|ticket\s+(?:de\s+soporte\s+)?en|reembolso\s+en|queja\s+en)\s+[a-z0-9]"
    r"|(?:cancela(?:r)?|dar\s+de\s+baja)\s+(?:mi\s+|la\s+)?(?:suscripci[oó]n|membres[ií]a|plan|pedido|compra|orden)\b"
    r")",
    flags=re.IGNORECASE,
)
_VISUAL_FORM_FILL_RE = re.compile(
    r"\b(?:"
    r"(?:llena(?:r)?|rellena(?:r)?|completa(?:r)?)\s+(?:(?:el|la|este|esta|un|una|los|las|mis?)\s+)?"
    r"(?:formulario|datos(?:\s+del\s+\w+)?|campos?|reclamo|reclamaci[oó]n|solicitud|registro|encuesta|ticket|ficha|perfil)"
    r"|(?:env[ií]a(?:r)?|manda(?:r)?)\s+(?:el|este)\s+(?:formulario|reclamo|reclamaci[oó]n|ticket)"
    r")\b",
    flags=re.IGNORECASE,
)
_VISUAL_DESKTOP_MANIP_RE = re.compile(
    r"\b(?:abre|abrir|[aá]breme|enfoca|enfocar|pasa\s+a|cambia\s+a|ve\s+a)\s+"
    r"(?:el\s+|la\s+|la\s+app\s+(?:de\s+)?|la\s+aplicaci[oó]n\s+(?:de\s+)?)?"
    r"(excel|word|powerpoint|outlook|notepad|bloc\s+de\s+notas|libreoffice|calc|obs|photoshop|figma|vscode|visual\s+studio\s+code|cursor|codex|chatgpt|claude|slack|teams|zoom|notion|spotify)\b"
    r".{0,40}\by\s+(?:ordena|filtra|selecciona|edita|cambia|llena|rellena|completa|formatea|copia|pega|guarda|exporta|calcula|agrega|inserta|busca|revisa|actualiza|crea|borra)\b",
    flags=re.IGNORECASE,
)
_SUPPORT_PORTAL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("mercado libre", "https://www.mercadolibre.com/ayuda"),
    ("mercadolibre", "https://www.mercadolibre.com/ayuda"),
    ("mercado pago", "https://www.mercadopago.com/ayuda"),
    ("mercadopago", "https://www.mercadopago.com/ayuda"),
    ("paypal", "https://www.paypal.com/cshelp/contact-us"),
    ("amazon", "https://www.amazon.com/gp/help/customer/display.html"),
    ("youtube", "https://support.google.com/youtube"),
    ("gmail", "https://support.google.com/mail"),
    ("google", "https://support.google.com/"),
    ("facebook", "https://www.facebook.com/help/"),
    ("meta", "https://www.facebook.com/help/"),
    ("instagram", "https://help.instagram.com/"),
    ("whatsapp", "https://faq.whatsapp.com/"),
    ("netflix", "https://help.netflix.com/"),
    ("spotify", "https://support.spotify.com/"),
    ("apple", "https://support.apple.com/"),
    ("microsoft", "https://support.microsoft.com/"),
    ("openai", "https://help.openai.com/"),
    ("chatgpt", "https://help.openai.com/"),
    ("steam", "https://help.steampowered.com/"),
    ("uber", "https://help.uber.com/"),
    ("rappi", "https://www.rappi.com/ayuda"),
    ("cloudflare", "https://dash.cloudflare.com/?to=/:account/support"),
    ("namecheap", "https://www.namecheap.com/support/"),
    ("hostinger", "https://www.hostinger.com/support"),
    ("discord", "https://support.discord.com/"),
    ("twitter", "https://help.x.com/"),
    ("x.com", "https://help.x.com/"),
    ("stripe", "https://support.stripe.com/"),
    ("github", "https://support.github.com/"),
    ("vercel", "https://vercel.com/help"),
    ("movistar", "https://www.movistar.com.pe/atencion-al-cliente"),
    ("claro", "https://www.claro.com.pe/atencion-al-cliente/"),
    ("entel", "https://www.entel.pe/ayuda-y-soporte/"),
    ("bcp", "https://www.viabcp.com/ayuda-bcp"),
    ("bbva", "https://www.bbva.pe/personas/atencion-al-cliente.html"),
    ("interbank", "https://interbank.pe/centro-de-ayuda"),
    ("aliexpress", "https://helpcenter.aliexpress.com/"),
    ("shein", "https://www.shein.com/contact-us.html"),
    ("temu", "https://www.temu.com/support-center.html"),
    ("booking", "https://www.booking.com/content/contact-us.html"),
    ("airbnb", "https://www.airbnb.com/help"),
)
_SUPPORT_PORTAL_MAP: dict[str, str] = dict(_SUPPORT_PORTAL_PATTERNS)
_SUPPORT_PORTAL_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(k) for k, _ in sorted(_SUPPORT_PORTAL_PATTERNS, key=lambda kv: len(kv[0]), reverse=True))
    + r")\b"
)


def resolve_support_portal_url(goal_text: str) -> str | None:
    """Resolves official HTTPS support/help portal URL when a goal requests support, claims, refunds, or tickets."""
    folded = fold_accents((goal_text or "").lower())
    if not folded:
        return None
    if not (_VISUAL_SUPPORT_CLAIM_RE.search(folded) or _VISUAL_FORM_FILL_RE.search(folded)):
        return None
    m = _SUPPORT_PORTAL_RE.search(folded)
    if not m:
        return None
    return _SUPPORT_PORTAL_MAP.get(m.group(0))


_PORTAL_INSPECT_RE = re.compile(
    r"\b(?:mira|mirar|revisa|revisar|verifica|verificar|checa|checar|comprueba|comprobar|consulta|consultar|ver|cuenta|contar)\s+"
    r"(?:si\s+tengo\s+(?:(?:un|una|algun\w*|mis?)\s+)?|si\s+hay\s+(?:(?:un|una|algun\w*)\s+)?|"
    r"cuant[ao]s?\s+|las?\s+|los?\s+|qu[eé]\s+|mis?\s+|en\s+mi\s+|en\s+el\s+|en\s+la\s+)"
    r"(?:suscripci[oó]n\w*|correo\w*|bandeja\w*|cuenta\w*|perfil\w*|pagos?|facturaci[oó]n|configuraci[oó]n|pedidos?|plan(?:es)?|membres[ií]a\w*|elementos?)",
    flags=re.IGNORECASE,
)
_PORTAL_TITLE_HINT_RE = re.compile(
    r"\b(facebook|youtube\s+music|youtube|instagram|messenger|whatsapp|gmail|correo|netflix|amazon|cloudflare|yunamo|spotify|soundcloud|twitch|tiktok|discord|mercadolibre|mercado\s+libre|mercadopago|vercel|github|paypal|stripe|movistar|claro|entel|bcp|bbva|interbank|uber|rappi|steam)\b",
    flags=re.IGNORECASE,
)
_EXPLICIT_OPEN_SITE_VERB_RE = re.compile(r"\b(?:abre|abrir|ve\s+a|navega\s+a)\b", flags=re.IGNORECASE)
_SKYDIVE_ESCALATE_FILLER_WORDS = frozenset(
    {
        "por",
        "favor",
        "ahora",
        "ya",
        "puedes",
        "tu",
        "mejor",
        "dale",
        "anda",
        "eso",
        "esto",
        "ahi",
        "aqui",
        "un",
        "una",
        "el",
        "la",
        "de",
        "en",
        "a",
        "y",
        "ver",
        "que",
        "lo",
        "me",
    }
)


def _is_bare_skydive_escalation(folded_unquoted: str) -> bool:
    """Returns True for bare 'hazlo por mí' style escalation, False when a full new task follows."""
    stripped = _SKYDIVE_ESCALATE_RE.sub(" ", folded_unquoted or "")
    rem = [tok for tok in re.findall(r"[a-z0-9]+", stripped) if tok not in _SKYDIVE_ESCALATE_FILLER_WORDS]
    return len(rem) <= 1
_VISUAL_CLICK_RE = re.compile(
    r"\b(?:(?:haz|dar|dale)\s+(?:un\s+)?clics?|cliquear|clickea|presiona|pulsa)\b"
)
_VISUAL_CLICK_TARGET_RE = re.compile(
    r"\b(?:haz\s+clics?\s+en|dale\s+clics?\s+(?:a|en)|dar\s+clics?\s+(?:a|en)|"
    r"cliquear\s+(?:en\s+)?|clickea\s+(?:en\s+)?|presiona\s+(?:el\s+bot[oó]n\s+)?|pulsa\s+(?:el\s+bot[oó]n\s+)?)"
    r"(.{2,80})",
    flags=re.IGNORECASE,
)
_VISUAL_EXCLUDE_RE = re.compile(
    r"\b(?:busca\s+en\s+(?:la\s+)?(?:web|internet)|buscar\s+en\s+(?:la\s+)?(?:web|internet)|"
    r"investiga\s+en\s+(?:la\s+)?(?:web|internet)|revisa\s+en\s+(?:la\s+)?(?:web|internet)|"
    r"verifica\s+en\s+internet|averigua\s+en\s+internet|"
    r"monografia|articulo|ensayo|tesis|en\s+(?:pdf|word|docx|txt)|genera\s+un\s+informe|"
    r"borra|borrar|elimina|eliminar|cambia\s+(?:el\s+)?grafico|"
    r"cambia\s+de\s+pestana|otra\s+pestana|siguiente\s+pestana|pestana\s+anterior|"
    r"barra\s+de\s+tareas|administrador\s+de\s+tareas|segundo\s+plano|inicio\s+automatico|"
    r"evalua\s+(?:mi|la)\s+laptop)\b"
)
_VISUAL_MULTI_STEP_CUE_RE = re.compile(r"\b(?:y\s+(?:crea|llena|completa|configura|enlaza|vincula|entra|pulsa|escribe|selecciona))\b")
_SKYDIVE_CLEAR_GUIDE_RE = re.compile(
    r"\b(?:limpia(?:r)?|borra(?:r)?|quita(?:r)?|oculta(?:r)?|elimina(?:r)?|desactiva(?:r)?)\s+"
    r"(?:(?:las?|los?|el|mis?|esas?|esos?|estas?|estos?|todas?\s+las?|todos?\s+los?)\s+)?"
    r"(?:gu[ií]as?(?:\s+visuales?)?|flechas?|anotaci[oó]n(?:es)?|marcas?|se[ñn]ales?|dibujos?|trazos?|c[ií]rculos?|etiquetas?|"
    r"(?:notas?|textos?)\s+(?:flotantes?|(?:de|en|sobre)\s+(?:la\s+|mi\s+)?pantalla))\b"
    r"|\b(?:limpia(?:r)?|borra(?:r)?)\s+(?:la\s+)?(?:pantalla|pizarra)\b"
    r"|\b(?:clear|remove|hide|erase|dismiss)\s+(?:all\s+)?(?:the\s+)?(?:screen\s+)?(?:marks?|annotations?|screen\s+notes?|drawings?|guides?|highlights?|circles?|arrows?|labels?|whiteboard)\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_RELEASE_MOUSE_RE = re.compile(
    r"\b(?:suelta|soltar|libera|liberar|deja|dejar)\s+(?:el\s+)?(?:mouse|rat[oó]n|cursor)\b"
    r"|\b(?:det[eé]n|detener|para|parar|frena|frenar)\s+(?:el\s+)?(?:cursor|mouse|rat[oó]n|control\s+visual)\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_ESCALATE_RE = re.compile(
    r"\b(?:hazlo\s+(?:t[uú]\s+)?por\s+m[ií]|hazlo\s+t[uú]|cl[ií]calo\s+t[uú]|click[eé]alo\s+t[uú]|"
    r"dale\s+clic\s+t[uú]|ejec[uú]talo\s+t[uú]|haz\s+el\s+clic\s+t[uú]|"
    r"mejor\s+hazlo\s+t[uú]|toma\s+el\s+control\s+y\s+hazlo)\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_STEER_RE = re.compile(
    r"\b(?:cambia(?:r)?\s+el\s+objetivo(?:\s+a)?|mejor\s+haz\s+en\s+pantalla|"
    r"redirige\s+(?:el\s+)?(?:objetivo|control\s+visual)(?:\s+a)?|"
    r"nuevo\s+objetivo\s+en\s+pantalla)\b",
    flags=re.IGNORECASE,
)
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
_SKYDIVE_GUIDANCE_TASK_CUE_RE = re.compile(
    r"\b(?:para\s+ubicar|para\s+se[ñn]alar|para\s+mostrar|mu[eé]strame\s+d[oó]nde|"
    r"d[oó]nde\s+est[aá]|d[oó]nde\s+hago\s+clic|se[ñn]ala\s+en\s+pantalla|resalta\s+el\s+bot[oó]n)\b",
    flags=re.IGNORECASE,
)
_SKYDIVE_GUIDE_RE = re.compile(
    r"\b(?:mu[eé]strame\s+d[oó]nde|ens[eé][ñn]ame\s+d[oó]nde|ind[ií]came\s+d[oó]nde|"
    r"d[oó]nde\s+(?:hago\s+clic|dar\s+clic|presiono|pulso|tengo\s+que\s+clicar|debo\s+clicar|est[aá]\s+el\s+bot[oó]n)|"
    r"se[ñn]ala(?:r|me)?\s+en\s+(?:la\s+)?pantalla|gu[ií]ame\s+en\s+(?:la\s+)?pantalla|"
    r"resalta(?:r|me)?\s+(?:el\s+bot[oó]n|la\s+opci[oó]n|el\s+campo|el\s+enlace|en\s+pantalla)|"
    r"modo\s+skydive)\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_WHERE_IS_ES_RE = re.compile(
    r"\b(?:donde\s+estan?|en\s+que\s+(?:parte|lado)\s+estan?)\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_UI_TARGET_CUE_ES_RE = re.compile(
    r"\b(?:botones?|boton|iconos?|barras?|menus?|opciones?|opcion|campos?|cuadros?|casillas?|"
    r"pestanas?|enlaces?|links?|secciones?|seccion|paneles?|panel|interruptores?|interruptor|"
    r"switch|checkbox|selector|desplegable|buscador|busqueda|configuracion|ajustes?|preferencias?|"
    r"guardar|enviar|imprimir|cerrar|compartir|descargar|exportar|importar|eliminar|borrar|"
    r"aceptar|cancelar|continuar|siguiente|atras|perfil|cuenta|ayuda|soporte|notificaciones|"
    r"historial|marcadores|extensiones|herramientas|pantalla|aqui|esta\s+ventana|"
    r"nueva|nuevo|conversacion|conversaciones|chat|chats|inicio|crear|buscar|entrar|salir|"
    r"correo|correos|mensaje|mensajes|proyecto|proyectos|carpeta|carpetas|texto|palabra|"
    r"titulo|nombre|tema|modo|filtros?|lista|tabla|tarjeta|avatar|usuario|ajustes)\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_FILE_PATH_EXCLUDE_RE = re.compile(
    r"\.(?:txt|md|pdf|docx|doc|csv|json|py|log|xml|yaml|yml|ini|cfg|exe|zip)\b"
    r"|\bel\s+archivo\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_EXPLICIT_SHOW_ES_RE = re.compile(
    r"(?:"
    r"\b(?:senala(?:r|me|lo|la)?)\s+(?:donde\b|en\b|con\b|el\b|la\b|los\b|las\b|ese\b|esa\b|[a-z0-9])"
    r"|\b(?:muestrame|muestra|ensename|indicame)\s+(?:con\s+una?\s+(?:flecha|circulo|ovalo|etiqueta|marca|cuadro|recuadro)|en\s+(?:la\s+)?pantalla)"
    r"|\b(?:marca(?:r|me|lo|la)?)\s+(?:con\s+una?\s+(?:circulo|ovalo|flecha|etiqueta|cuadro|recuadro)|en\s+(?:la\s+)?pantalla|(?:el|la|los|las|ese|esa)\s+(?:boton|icono|menu|barra|campo|opcion|pestana|enlace|elemento|cuadro|panel|interruptor|texto)|(?:nueva|nuevo)\s+[a-z0-9]{2,}|(?!(?:un|una|mi|tu|su|el\s+numero|como|un\s+numero|por\s+telefono)\b)[a-z0-9]{2,})"
    r"|\b(?:rodea(?:r|me|lo|la)?|encierra(?:me|lo|la)?|encerrar)\s+(?:con\s+un\s+circulo|en\s+un\s+circulo|(?:el|la|ese|esa)\s+\w+|[^.,;!?]{2,40}\s+(?:en|con)\s+un\s+circulo)"
    r"|\b(?:apunta(?:r|me)?)\s+(?:con\s+una\s+flecha|hacia|al\b|a\s+la\b|en\s+(?:la\s+)?pantalla)"
    r"|\b(?:pon|poner|ponme|coloca(?:r)?|agrega(?:r)?|dibuja(?:r)?)\s+(?:una?\s+)?(?:etiqueta|flecha|circulo|ovalo|marca|anotacion|recuadro|cuadro|rotulo)\s+(?:en|sobre|alrededor\s+de|apuntando\s+a|hacia|para|a)\b"
    r"|\b(?:rotula(?:r|me)?|etiqueta(?:r)?)\s+(?:el|la|ese|esa|en\s+(?:la\s+)?pantalla)\b"
    r"|\b(?:resalta(?:r|me)?)\s+(?:el|la|ese|esa|en\s+(?:la\s+)?pantalla)\b"
    r")",
    flags=re.IGNORECASE,
)
_GUIDANCE_WHERE_IS_EN_RE = re.compile(
    r"\bwhere\s+(?:is|are)\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_UI_TARGET_CUE_EN_RE = re.compile(
    r"\b(?:buttons?|icons?|bars?|menus?|tabs?|fields?|inputs?|boxes?|links?|options?|panels?|"
    r"switch(?:es)?|toggles?|checkbox(?:es)?|dropdowns?|search|settings|preferences|"
    r"save|send|print|share|download|export|delete|close|help|profile|account|file|"
    r"on\s+(?:the\s+)?screen|here)\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_EXPLICIT_SHOW_EN_RE = re.compile(
    r"(?:"
    r"\bshow\s+me\s+where\b"
    r"|\bpoint(?:\s+with\s+an?(?:\s+[a-z]+)?\s+arrow)?\s+(?:to|at|out)\b"
    r"|\b(?:draw\s+an?\s+(?:circle|oval|arrow|box|label)|circle\s+(?:around|the))\b"
    r"|\b(?:put|place|add)\s+an?\s+(?:label|tag|circle|arrow|box|mark)\s+(?:on|at|around|pointing\s+to)\b"
    r"|\b(?:mark|highlight|annotate|label)\s+(?:the\s+)?(?:[a-z0-9_\-]+\s+){0,4}"
    r"(?:button|icon|bar|menu|tab|field|input|link|option|settings|save|send|print|file|on\s+(?:the\s+)?screen)\b"
    r")",
    flags=re.IGNORECASE,
)
_GUIDANCE_SHOW_EXCLUDE_RE = re.compile(
    r"\b(?:busca\s+en\s+(?:la\s+)?(?:web|internet)|buscar\s+en\s+(?:la\s+)?(?:web|internet)|"
    r"investiga\s+en\s+(?:la\s+)?(?:web|internet)|revisa\s+en\s+(?:la\s+)?(?:web|internet)|"
    r"verifica\s+en\s+internet|averigua\s+en\s+internet|"
    r"monografia|articulo|ensayo|tesis|en\s+(?:pdf|word|docx|txt)|genera\s+un\s+informe|"
    r"(?:en|usa|usar|utiliza|abre|abrir)\s+(?:el\s+|la\s+)?(?:paint|mspaint|photoshop|figma|blender|gimp|illustrator|canva)|"
    r"(?:des)?marca(?:r)?\s+(?:las?\s+)?casillas?)\b",
    flags=re.IGNORECASE,
)
_GUIDANCE_SHAPE_EXPLICIT_ARROW_RE = re.compile(r"\b(?:flechas?|arrows?)\b", flags=re.IGNORECASE)
_GUIDANCE_SHAPE_EXPLICIT_LABEL_RE = re.compile(r"\b(?:etiquetas?|rotul(?:a|ar|ame|os?)|labels?|tags?)\b", flags=re.IGNORECASE)
_GUIDANCE_SHAPE_EXPLICIT_CIRCLE_RE = re.compile(r"\b(?:circulos?|ovalos?|circles?|ovals?)\b", flags=re.IGNORECASE)
_GUIDANCE_SHAPE_EXPLICIT_BOX_RE = re.compile(r"\b(?:recuadros?|cuadros?|rectangulos?|box(?:es)?)\b", flags=re.IGNORECASE)
_GUIDANCE_SHAPE_VERB_CIRCLE_RE = re.compile(r"\b(?:rode(?:a|ar|ame)|encierr(?:a|ame)|encerrar)\b", flags=re.IGNORECASE)
_GUIDANCE_SHAPE_VERB_ARROW_RE = re.compile(r"\b(?:apunt(?:a|ar|ame|ando)|point(?:ing)?\s+(?:to|at|out))\b", flags=re.IGNORECASE)
_GUIDANCE_MARK_COLOR_RE = re.compile(
    r"(?:\b(?:con\s+(?:una?\s+)?(?:circulo|flecha|etiqueta|marca|anotacion|cuadro|recuadro|trazo|color)\s+|en\s+color\s+)"
    r"(rojo|roja|azul|verde|amarillo|amarilla|cian|cyan|naranja|morado|morada|blanco|blanca|"
    r"red|blue|green|yellow|orange|purple|white)\b)"
    r"|(?:\bwith\s+an?\s+(red|blue|green|yellow|cyan|orange|purple|white)\s+(?:circle|arrow|label|box|mark)\b)",
    flags=re.IGNORECASE,
)
_ALL_QUOTE_SPAN_RE = re.compile(r"['\"][^'\"]*['\"]|«[^»]*»|“[^”]*”")
_SCREEN_NOTE_APP_EXCLUDE_RE = re.compile(
    r"\b(?:"
    r"bloc\s+de\s+notas|notepad|word|excel|powerpoint|libreoffice|"
    r"whatsapp|messenger|telegram|discord|slack|instagram|facebook|twitter|"
    r"paint|mspaint|photoshop|figma|blender|gimp|canva|"
    r"chrome|google\s+chrome|navegador|archivo|documento|carpeta|"
    r"campo(?:\s+de)?|casilla|buscador|formulario|chat|correo|email"
    r")\b",
    flags=re.IGNORECASE,
)
_NOTE_NOUN = r"(?:(?:una?|la|el)\s+)?(?:anotaci[oó]n(?:\s+de\s+texto)?|nota|texto|mensaje|cartel|aviso)\b"
_NOTE_LOCATION = r"(?:en|sobre)\s+(?:(?:la|mi|esta)\s+)?(?:pantalla|pizarra)\b"
_SCREEN_NOTE_LOC_FIRST_RE = re.compile(
    r"^(?:"
    r"(?:muestra|mu[eé]strame|mostrar|pon|poner|ponme|coloca|colocar|a[nñ]ade|agrega|crea|"
    r"escribe|escribir|escr[ií]beme|anota|anotar|an[oó]tame)\s+"
    rf"(?:{_NOTE_NOUN}\s+(?:flotante\b(?:\s+{_NOTE_LOCATION})?|{_NOTE_LOCATION})"
    rf"|{_NOTE_LOCATION}\s+{_NOTE_NOUN})"
    rf"|(?:escribe|escribir|escr[ií]beme|anota|anotar|an[oó]tame)\s+{_NOTE_LOCATION}"
    rf"|(?:pon|poner|ponme|coloca|colocar|muestra|mostrar)\s+{_NOTE_LOCATION}"
    r"(?=\s*(?:que\s+diga\b|diciendo\b|[:«\"'“]))"
    r"|(?:write|put\s+(?:a\s+)?(?:text|note)|annotate)\s+"
    r"(?:(?:a\s+)?(?:text|note)\s+)?"
    r"(?:on\s+(?:the\s+|my\s+)?(?:screen|whiteboard))"
    r")"
    r"(?:\s+en\s+color\s+(?:rojo|roja|azul|verde|amarillo|amarilla|cian|cyan|naranja|morado|morada|blanco|blanca|negro|negra))?"
    r"(?P<intro>\s*(?:que\s+diga|diciendo|con\s+(?:el\s+)?texto|saying|that\s+says)\b)?"
    r"(?P<sep>[\s:,\-–—]*)"
    r"(?P<body>\S.*)$",
    flags=re.IGNORECASE,
)
_SCREEN_NOTE_TEXT_FIRST_RE = re.compile(
    r"^(?:"
    r"(?:escribe|escribir|escr[ií]beme|anota|anotar|an[oó]tame)\s+"
    r"(?:(?:(?:el|un)\s+texto|(?:la|una)\s+nota)\s+)?"
    r"|(?:pon|poner|ponme|coloca|colocar|muestra|mostrar)\s+(?:(?:el|un)\s+texto|(?:la|una)\s+(?:nota|anotaci[oó]n))\s+"
    r"|(?:pon|poner|ponme|coloca|colocar|muestra|mostrar)\s+(?=[«\"'“])"
    r"|(?:write|put)\s+"
    r")"
    r"(?P<body>.+?)\s+"
    r"(?:(?:en|sobre)\s+(?:la\s+|mi\s+|esta\s+)?(?:pantalla|pizarra)|on\s+(?:the\s+|my\s+)?(?:screen|whiteboard))"
    r"(?:\s+(?:en\s+color\s+(?:rojo|roja|azul|verde|amarillo|amarilla|cian|cyan|naranja|morado|morada|blanco|blanca|negro|negra)|por\s+favor))*"
    r"[\s.!?]*$",
    flags=re.IGNORECASE,
)
_SCREEN_NOTE_BODY_TAIL_RE = re.compile(
    r"(?:\s+(?:en\s+color\s+(?:rojo|roja|azul|verde|amarillo|amarilla|cian|cyan|naranja|morado|morada|blanco|blanca|negro|negra)|por\s+favor))+$",
    flags=re.IGNORECASE,
)


def _clean_screen_note_body(raw_body: str) -> str:
    """Strips outer quote pairs and polite/color suffixes from direct on-screen note text."""
    body = (raw_body or "").strip()
    if not body:
        return ""
    body = _SCREEN_NOTE_BODY_TAIL_RE.sub("", body).strip()
    was_quoted = False
    for open_q, close_q in (("«", "»"), ("“", "”"), ('"', '"'), ("'", "'")):
        if len(body) >= 2 and body[0] == open_q and body[-1] == close_q:
            body = body[1:-1].strip()
            was_quoted = True
            break
    if not was_quoted:
        body = body.strip(" :,-–—").rstrip(".")
        body = body.strip()
    return body


def _parse_direct_screen_note_request(clean_text: str, f_unq: str) -> tuple[str, str] | None:
    """Detects explicit direct on-screen writing ('escribe en la pantalla ...') and returns `(note_text, color)`."""
    stripped = _DESKTOP_LEAD_FILLER_RE.sub("", (clean_text or "").strip()).strip()
    if not stripped:
        return None
    m = _SCREEN_NOTE_LOC_FIRST_RE.match(stripped) or _SCREEN_NOTE_TEXT_FIRST_RE.match(stripped)
    if not m:
        return None
    # In an explicit note, text after a colon or "que diga" is data, even if it names an app.
    if m.re is _SCREEN_NOTE_LOC_FIRST_RE and (m["intro"] or ":" in m["sep"]):
        f_unq = fold_accents(stripped[:m.start("body")].lower())
    elif _SCREEN_NOTE_APP_EXCLUDE_RE.search(f_unq):
        return None
    note_text = _clean_screen_note_body(m.group("body"))
    if not note_text:
        return None
    m_col = _GUIDANCE_MARK_COLOR_RE.search(f_unq)
    color = (m_col.group(1) or m_col.group(2) or "").strip().lower() if m_col else ""
    return note_text, color


def infer_guidance_preferred_shape(folded_text: str) -> str:
    """Infers canonical whiteboard annotation shape ('circle'|'arrow'|'label'|'box') from folded text."""
    f = (folded_text or "").strip().lower()
    if not f:
        return "circle"
    if _GUIDANCE_SHAPE_EXPLICIT_ARROW_RE.search(f):
        return "arrow"
    if _GUIDANCE_SHAPE_EXPLICIT_LABEL_RE.search(f):
        return "label"
    if _GUIDANCE_SHAPE_EXPLICIT_CIRCLE_RE.search(f):
        return "circle"
    if _GUIDANCE_SHAPE_EXPLICIT_BOX_RE.search(f):
        return "box"
    if _GUIDANCE_SHAPE_VERB_CIRCLE_RE.search(f):
        return "circle"
    if _GUIDANCE_SHAPE_VERB_ARROW_RE.search(f):
        return "arrow"
    return "circle"


@lru_cache(maxsize=256)
def _parse_screen_guidance_cached(text: str) -> tuple[str, str, str, str, str] | None:
    """Cached zero-LLM detector returning `(action, goal, preferred_shape, color, note_text)` or `None`."""
    raw = (text or "").strip()
    if not raw or is_pure_consultation_request(raw):
        return None
    clean_text, neg_cats = _strip_negated_action_clauses_cached(raw)
    if "any_action" in neg_cats:
        return None
    unq = _ALL_QUOTE_SPAN_RE.sub(" ", clean_text) if any(ch in clean_text for ch in ("'", '"', "«", "“")) else clean_text
    f_unq = fold_accents(unq.lower())
    if not f_unq.strip(" .,:;!?¿¡"):
        return None

    # Do not execute a command embedded in a screen note, e.g. "Anota en pantalla: borra las marcas".
    if not {"screen", "write"}.intersection(neg_cats):
        note_match = _parse_direct_screen_note_request(clean_text or raw, f_unq)
        if note_match is not None:
            note_text, note_color = note_match
            return ("show", (clean_text or raw).strip(), "note", note_color, note_text)

    # Clear-marks requests (0 LLM round-trips; allowed even if other words appear)
    if _SKYDIVE_CLEAR_GUIDE_RE.search(f_unq):
        return ("clear", "", "", "", "")

    # 2. Screen negation strictly blocks showing/capturing screen guidance
    if "screen" in neg_cats:
        return None
    if _GUIDANCE_SHOW_EXCLUDE_RE.search(f_unq):
        return None
    if _SKYDIVE_SILENT_OFF_RE.search(f_unq):
        return None
    if _SKYDIVE_SILENT_ON_RE.search(f_unq) and not _SKYDIVE_GUIDANCE_TASK_CUE_RE.search(f_unq):
        return None

    matched_show = (
        bool(_SKYDIVE_GUIDE_RE.search(f_unq))
        or bool(_GUIDANCE_EXPLICIT_SHOW_ES_RE.search(f_unq))
        or bool(_GUIDANCE_EXPLICIT_SHOW_EN_RE.search(f_unq))
        or (
            bool(_GUIDANCE_WHERE_IS_ES_RE.search(f_unq))
            and bool(_GUIDANCE_UI_TARGET_CUE_ES_RE.search(f_unq))
            and not bool(_GUIDANCE_FILE_PATH_EXCLUDE_RE.search(f_unq))
        )
        or (
            bool(_GUIDANCE_WHERE_IS_EN_RE.search(f_unq))
            and bool(_GUIDANCE_UI_TARGET_CUE_EN_RE.search(f_unq))
            and not bool(_GUIDANCE_FILE_PATH_EXCLUDE_RE.search(f_unq))
        )
    )
    if not matched_show:
        return None

    # Preserve visual screen-reading Q&A (e.g. "Mira la pantalla y dime qué texto aparece en el botón rojo...")
    if _LIVE_SCREEN_INSPECT_RE.search(f_unq) and not (
        _GUIDANCE_WHERE_IS_ES_RE.search(f_unq)
        or _GUIDANCE_WHERE_IS_EN_RE.search(f_unq)
        or _GUIDANCE_EXPLICIT_SHOW_ES_RE.search(f_unq)
        or _GUIDANCE_EXPLICIT_SHOW_EN_RE.search(f_unq)
        or _SKYDIVE_GUIDE_RE.search(f_unq)
    ):
        return None

    shape = infer_guidance_preferred_shape(f_unq)
    m_col = _GUIDANCE_MARK_COLOR_RE.search(f_unq)
    color = (m_col.group(1) or m_col.group(2) or "").strip().lower() if m_col else ""
    effective_goal = (clean_text or raw).strip()
    return ("show", effective_goal, shape, color, "")


def parse_screen_guidance_request(text: str) -> dict[str, Any] | None:
    """Deterministic zero-LLM parser for read-only on-screen whiteboard guidance (`show` or `clear`)."""
    parsed = _parse_screen_guidance_cached(text or "")
    if parsed is None:
        return None
    action, goal, shape, color, note_text = parsed
    if action == "clear":
        return {"action": "clear"}
    args: dict[str, Any] = {
        "action": "show",
        "goal": goal,
        "preferred_shape": shape or "circle",
    }
    if note_text:
        args["text"] = note_text
    if color:
        args["color"] = color
    return args
_RESEARCH_EXPLICIT_HOWTO_ACT_RE = re.compile(
    r"\b(?:investiga(?:r)?|averigua(?:r)?|busca(?:r)?|consulta(?:r)?)\b"
    r"(?:.{0,120}?)"
    r"\b(?:c[oó]mo\s+|pasos?\s+para\s+|la\s+forma\s+de\s+|soluci[oó]n\s+(?:de|para)\s+|por\s+qu[eé]\s+|este\s+error\b|el\s+error\b)"
    r"(?:.{0,160}?)"
    r"\by\s+(?:luego\s+|despu[eé]s\s+)?"
    r"(?:hazlo|haz\s+eso|apl[ií]calo|config[uú]ralo|ejec[uú]talo|resu[eé]lvelo|soluci[oó]nalo|"
    r"vinc[uú]lalo|con[eé]ctalo|enl[aá]zalo|int[eé]gralo|inst[aá]lalo|arr[eé]glalo|rep[aá]ralo|"
    r"aplica(?:r)?|configura(?:r)?|ejecuta(?:r)?|resuelve(?:r)?|soluciona(?:r)?)\b",
    flags=re.IGNORECASE,
)
_RESEARCH_TROUBLESHOOT_RE = re.compile(
    r"\b(?:resuelve|resolver|soluciona|solucionar|arregla|arreglar|repara|reparar)\s+"
    r"(?:este\s+|ese\s+|el\s+|mi\s+)?(?:error|fallo|bug|problema(?:\s+t[eé]cnico)?)\b",
    flags=re.IGNORECASE,
)
_RESEARCH_LINK_INTEGRATE_RE = re.compile(
    r"(?<!c[oó]mo\s)\b(?:vincula(?:r)?|enlaza(?:r)?|conecta(?:r)?|integra(?:r)?)\s+"
    r"[^\.,;!?]{2,60}?\s+con\s+[^\.,;!?]{2,60}",
    flags=re.IGNORECASE,
)
_RESEARCH_HOWTO_QUESTION_PREFIX_RE = re.compile(
    r"\bc[oó]mo\s+(?:puedo\s+|se\s+puede\s+)?(?:vincula(?:r)?|enlaza(?:r)?|conecta(?:r)?|integra(?:r)?)\b",
    flags=re.IGNORECASE,
)
_RESEARCH_THEN_ACT_RE = re.compile(
    "(?:"
    + _RESEARCH_EXPLICIT_HOWTO_ACT_RE.pattern
    + "|"
    + _RESEARCH_TROUBLESHOOT_RE.pattern
    + "|"
    + _RESEARCH_LINK_INTEGRATE_RE.pattern
    + ")",
    flags=re.IGNORECASE,
)
_RESEARCH_DOMAIN_LINK_CUE_RE = re.compile(
    r"\b(?:dominio|dns|nameservers?|servidores?\s+de\s+nombres?)\b",
    flags=re.IGNORECASE,
)
_RESEARCH_OPEN_CHROME_RE = re.compile(
    r"\b(?:"
    r"(?:en\s+|con\s+|usando\s+|abriendo\s+)?(?:google\s+)?chrome"
    r"|en\s+(?:el\s+|mi\s+)?navegador"
    r"|para\s+ver(?:lo|la)?|que\s+(?:yo\s+)?vea|quiero\s+ver(?:lo|la)?"
    r"|mu[eé]strame\s+(?:la\s+)?(?:b[uú]squeda|documentaci[oó]n|gu[ií]a)"
    r"|abre\s+(?:la\s+)?(?:documentaci[oó]n|gu[ií]a|p[aá]gina)"
    r")\b",
    flags=re.IGNORECASE,
)
_RESEARCH_DOC_EXCLUDE_RE = re.compile(
    r"\b(?:monografia|articulo|ensayo|tesis|en\s+(?:pdf|word|docx|txt)|genera\s+un\s+informe)\b",
    flags=re.IGNORECASE,
)
_RESEARCH_QUERY_LEAD_RE = re.compile(
    r"^[¿¡\s]*(?:por\s+favor[,\s]+)?(?:(?:nova|jarvis)[,\s]+)?"
    r"(?:investiga(?:r)?|averigua(?:r)?|busca(?:r)?|consulta(?:r)?)\s+"
    r"(?:(?:en\s+(?:(?:la\s+)?(?:web|internet)|(?:google\s+)?chrome|(?:el\s+|mi\s+)?navegador))\s+)?",
    flags=re.IGNORECASE,
)
_RESEARCH_QUERY_TAIL_ACT_RE = re.compile(
    r"\s*,?\s*\by\s+(?:luego\s+|despu[eé]s\s+)?"
    r"(?:hazlo|haz\s+eso|apl[ií]calo|config[uú]ralo|ejec[uú]talo|resu[eé]lvelo|soluci[oó]nalo|"
    r"vinc[uú]lalo|con[eé]ctalo|enl[aá]zalo|int[eé]gralo|inst[aá]lalo|arr[eé]glalo|rep[aá]ralo|"
    r"aplica(?:r)?|configura(?:r)?|ejecuta(?:r)?|resuelve(?:r)?|soluciona(?:r)?)\s*[.!?]*$",
    flags=re.IGNORECASE,
)
_RESEARCH_DESKTOP_TARGET_RE = re.compile(
    r"\b(?:(?:la\s+)?(?:app|aplicaci[oó]n)\s+de\s+escritorio(?:\s+de)?|"
    r"(?:el\s+)?aplicativo(?:\s+de\s+escritorio)?(?:\s+de)?|"
    r"(?:la\s+)?(?:app|aplicaci[oó]n)\s+de|"
    r"(?:el\s+)?programa\s+de)\s+"
    r"([A-ZÁÉÍÓÚÑa-záéíóúñ0-9][A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{1,36}?)"
    r"(?=$|[.,;!?]|\s+(?:y|con|para|en|sin|desde|por)\b)",
    flags=re.IGNORECASE,
)
_RESEARCH_LINK_SUBJECT_RE = re.compile(
    r"\b(?:vincula(?:r)?|enlaza(?:r)?|conecta(?:r)?|integra(?:r)?)\s+"
    r"(?:(?:el|la|mi)\s+)?"
    r"([A-ZÁÉÍÓÚÑa-záéíóúñ0-9][A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{1,36}?)\s+con\b",
    flags=re.IGNORECASE,
)
_RESEARCH_ERROR_APP_RE = re.compile(
    r"\b(?:error|fallo|bug|problema(?:\s+t[eé]cnico)?)\s+(?:en|de)\s+"
    r"(?:(?:la\s+)?(?:app|aplicaci[oó]n)\s+(?:de\s+escritorio\s+)?(?:de\s+)?)?"
    r"([A-ZÁÉÍÓÚÑa-záéíóúñ0-9][A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{1,36}?)"
    r"(?=$|[.,;!?]|\s+(?:y|para|por)\b)",
    flags=re.IGNORECASE,
)
_RESEARCH_GENERIC_APP_WORDS = frozenset(
    {
        "mi app",
        "la app",
        "mi aplicacion",
        "mi aplicación",
        "la aplicacion",
        "la aplicación",
        "aplicacion",
        "aplicación",
        "app",
        "pantalla",
        "mi pc",
        "la pc",
        "windows",
        "chrome",
        "google chrome",
        "navegador",
        "el navegador",
        "internet",
        "la web",
        "web",
        "sistema",
        "el sistema",
        "mi cuenta",
        "cuenta",
        "escritorio",
    }
)
_FIND_ON_SCREEN_RE = re.compile(
    r"(?:"
    r"\b(?:sube|subir|baja|bajar)(?:\s+(?:m[aá]s\s+)?(?:arriba|abajo))?\s+(?:y\s+(?:luego\s+)?)?(?:busca|buscar|encuentra|encontrar|ubica|ubicar)\b"
    r"|\b(?:busca|buscar|encuentra|encontrar|ubica|ubicar)\b"
    r"(?=.*\b(?:en\s+(?:la\s+|esta\s+|mi\s+)?pantalla|en\s+pantalla|en\s+(?:la\s+)?barra\s+lateral|"
    r"en\s+(?:el\s+)?(?:men[uú]|panel)\s+(?:izquierdo|derecho|lateral|central)|en\s+el\s+centro|en\s+esta\s+ventana|aqu[ií])\b)"
    r"|\b(?:en\s+(?:la\s+|esta\s+|mi\s+)?pantalla|en\s+pantalla|en\s+(?:la\s+)?barra\s+lateral|"
    r"en\s+(?:el\s+)?(?:men[uú]|panel)\s+(?:izquierdo|derecho|lateral|central))\b.{0,24}?"
    r"\b(?:busca|buscar|encuentra|encontrar|ubica|ubicar)\b"
    r")",
    flags=re.IGNORECASE,
)
_FIND_DIR_UP_RE = re.compile(r"\b(?:sube|subir|hacia\s+arriba|m[aá]s\s+arriba|arriba)\b", flags=re.IGNORECASE)
_FIND_DIR_DOWN_RE = re.compile(r"\b(?:baja|bajar|hacia\s+abajo|m[aá]s\s+abajo|abajo)\b", flags=re.IGNORECASE)
_FIND_REGION_SIDEBAR_RE = re.compile(
    r"\b(?:barra\s+lateral|sidebar|men[uú]\s+izquierdo|panel\s+lateral)\b",
    flags=re.IGNORECASE,
)
_FIND_REGION_LEFT_RE = re.compile(
    r"\b(?:panel\s+izquierdo|lado\s+izquierdo|a\s+la\s+izquierda|izquierda)\b",
    flags=re.IGNORECASE,
)
_FIND_REGION_RIGHT_RE = re.compile(
    r"\b(?:panel\s+derecho|men[uú]\s+derecho|lado\s+derecho|a\s+la\s+derecha|derecha)\b",
    flags=re.IGNORECASE,
)
_FIND_REGION_CENTER_RE = re.compile(
    r"\b(?:en\s+el\s+centro|panel\s+central|centro)\b",
    flags=re.IGNORECASE,
)
_FIND_CLICK_CUE_RE = re.compile(
    r"\b(?:selecci[oó]na(?:r|lo|la)?|[aá]bre(?:lo|la)?|abrir(?:lo|la)?|"
    r"(?:haz|dar|dale)\s+(?:un\s+)?clics?|cl[ií]c(?:a|ea|kea)(?:lo|la)?|cliquear|"
    r"presi[oó]na(?:r|lo|la)?|p[uú]lsa(?:r|lo|la)?)\b",
    flags=re.IGNORECASE,
)
_FIND_QUERY_LEAD_RE = re.compile(
    r"^[¿¡\s]*(?:por\s+favor[,\s]+)?(?:(?:nova|jarvis)[,\s]+)?"
    r"(?:(?:(?:sube|subir|baja|bajar)(?:\s+(?:m[aá]s\s+)?(?:arriba|abajo))?\s*(?:y\s+(?:luego\s+)?)?)|"
    r"(?:en\s+(?:la\s+|esta\s+|mi\s+)?(?:pantalla|barra\s+lateral|ventana)|en\s+pantalla|"
    r"en\s+(?:el\s+)?(?:men[uú]|panel)\s+(?:izquierdo|derecho|lateral|central)|en\s+el\s+centro)\s*,?\s*)*"
    r"(?:busca|buscar|encuentra|encontrar|ubica|ubicar)\s+",
    flags=re.IGNORECASE,
)
_FIND_QUERY_INLINE_LOC_RE = re.compile(
    r"^(?:en\s+(?:la\s+|esta\s+|mi\s+)?(?:pantalla|barra\s+lateral|ventana)|en\s+pantalla|"
    r"en\s+(?:el\s+)?(?:men[uú]|panel)\s+(?:izquierdo|derecho|lateral|central)|en\s+el\s+centro)\s+",
    flags=re.IGNORECASE,
)
_FIND_QUERY_TAIL_CLICK_RE = re.compile(
    r"\s*(?:,\s*|\s+y\s+(?:luego\s+)?)?"
    r"(?:(?:haz|dar|dale)\s+(?:un\s+)?clics?(?:\s+(?:en\s+[eé]l|en\s+ella|ah[ií]|encima))?|"
    r"cl[ií]c(?:a|ea|kea)(?:lo|la)?|cliquear|selecci[oó]na(?:r|lo|la)?|"
    r"[aá]bre(?:lo|la)?|abrir(?:lo|la)?|presi[oó]na(?:r|lo|la)?|p[uú]lsa(?:r|lo|la)?)\s*[.!?]*$",
    flags=re.IGNORECASE,
)
_FIND_QUERY_TAIL_LOC_RE = re.compile(
    r"\s*(?:,\s*|\s+)"
    r"(?:en\s+(?:la\s+|esta\s+|mi\s+)?(?:pantalla|barra\s+lateral|ventana)|en\s+pantalla|"
    r"en\s+(?:el\s+)?(?:men[uú]|panel)\s+(?:izquierdo|derecho|lateral|central)|en\s+el\s+centro|"
    r"aqu[ií]|(?:m[aá]s\s+)?(?:arriba|abajo)|por\s+favor)\s*[.!?]*$",
    flags=re.IGNORECASE,
)
_FIND_QUERY_UI_NOUN_RE = re.compile(
    r"^(?:(?:el|la|los|las|un|una)\s+)?"
    r"(?:opci[oó]n(?:\s+de)?|bot[oó]n(?:\s+de)?|chat(?:\s+de)?|conversaci[oó]n(?:\s+de)?|"
    r"elemento(?:\s+de)?|campo(?:\s+de)?|enlace(?:\s+de)?|secci[oó]n(?:\s+de)?|"
    r"pesta[ñn]a(?:\s+de)?|men[uú](?:\s+de)?|[ií]cono(?:\s+de)?|texto(?:\s+de)?|apartado(?:\s+de)?)\s+",
    flags=re.IGNORECASE,
)


def _extract_research_query(goal_text: str) -> str:
    cleaned = _RESEARCH_QUERY_LEAD_RE.sub("", (goal_text or "").strip()).strip()
    cleaned = _RESEARCH_QUERY_TAIL_ACT_RE.sub("", cleaned).strip(" .,:;\"'¿?¡!")
    return cleaned or (goal_text or "").strip()


def _extract_research_target_app(goal_text: str, f_unq_no_neg: str, *, has_desktop_cue: bool) -> str:
    raw = (goal_text or "").strip()
    if not raw:
        return ""
    m_desk = _RESEARCH_DESKTOP_TARGET_RE.search(raw)
    if m_desk:
        cand = m_desk.group(1).strip(" .,:;\"'")
        if cand and fold_accents(cand.lower()) not in _RESEARCH_GENERIC_APP_WORDS:
            return cand
    if has_desktop_cue:
        m_subj = _RESEARCH_LINK_SUBJECT_RE.search(raw)
        if m_subj:
            cand = m_subj.group(1).strip(" .,:;\"'")
            if cand and fold_accents(cand.lower()) not in _RESEARCH_GENERIC_APP_WORDS:
                return cand
    m_err = _RESEARCH_ERROR_APP_RE.search(raw)
    if m_err:
        cand = m_err.group(1).strip(" .,:;\"'")
        if cand and fold_accents(cand.lower()) not in _RESEARCH_GENERIC_APP_WORDS:
            return cand
    return ""


def _parse_find_on_screen_args(goal_text: str, f_unq: str) -> dict[str, Any]:
    direction = "auto"
    if _FIND_DIR_UP_RE.search(f_unq):
        direction = "up"
    elif _FIND_DIR_DOWN_RE.search(f_unq):
        direction = "down"

    region = "auto"
    if _FIND_REGION_SIDEBAR_RE.search(f_unq):
        region = "sidebar"
    elif _FIND_REGION_LEFT_RE.search(f_unq):
        region = "left"
    elif _FIND_REGION_RIGHT_RE.search(f_unq):
        region = "right"
    elif _FIND_REGION_CENTER_RE.search(f_unq):
        region = "center"

    click_when_found = bool(_FIND_CLICK_CUE_RE.search(f_unq))

    m_quoted = _QUOTED_CAPTURE_RE.search(goal_text or "")
    if m_quoted and m_quoted.group(1).strip():
        query = m_quoted.group(1).strip()
    else:
        q = _FIND_QUERY_LEAD_RE.sub("", (goal_text or "").strip()).strip()
        q = _FIND_QUERY_INLINE_LOC_RE.sub("", q).strip()
        for _ in range(4):
            prev = q
            q = _FIND_QUERY_TAIL_CLICK_RE.sub("", q).strip(" .,:;\"'¿?¡!")
            q = _FIND_QUERY_TAIL_LOC_RE.sub("", q).strip(" .,:;\"'¿?¡!")
            if q == prev:
                break
        q_unwrapped = _FIND_QUERY_UI_NOUN_RE.sub("", q).strip(" .,:;\"'¿?¡!")
        query = q_unwrapped if q_unwrapped else (q or (goal_text or "").strip())

    return {
        "query": query,
        "direction": direction,
        "region": region,
        "click_when_found": click_when_found,
        "highlight": True,
    }
_APP_CANDIDATE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"\b{re.escape(pattern)}\b"), canonical) for pattern, canonical in _APP_CANDIDATES
)
_MARKET_SYMBOL_RE_CACHE: dict[tuple[str, ...], tuple[re.Pattern[str], dict[str, str]]] = {
    syms: (
        re.compile(r"\b(" + "|".join(re.escape(s.lower()) for s in syms) + r")\b"),
        {s.lower(): s for s in syms},
    )
    for syms in (_MARKET_SYMBOLS, _MARKET_SYMBOLS_WITH_GOLD, _CHART_SYMBOLS)
}

# Deterministic Spanish negated-action clause stripper & consultation/advisory detector
_NEG_WRITE_VERB_PAT = (
    r"(?:escrib(?:ir|as?|es|e)|guard(?:ar|es?|a)|cre(?:ar|es?|a)|gener(?:ar|es?|a)|"
    r"redact(?:ar|es?|a)|elabor(?:ar|es?|a)|modifi(?:car|ques?|que)|edit(?:ar|es?|a)|"
    r"cambi(?:ar|es?|a)|anot(?:ar|es?|a)|sobrescrib(?:ir|as?|a)|actuali(?:zar|ces?|ce))"
)
_NEG_TOUCH_VERB_PAT = (
    r"to(?:car|ques?|que)\s+(?:nada(?:\s+m[aá]s)?|"
    r"(?:(?:ning[uú]n|ningun[oa]s?|el|la|los|las|mis?|tus?|este|esta|ese|esa)\s+)*"
    r"(?:archivos?|documentos?|notas?|cambios?|ajustes?|configuraci[oó]n|sistema|pc|nada))"
)
_NEG_DELETE_VERB_PAT = r"(?:borr(?:ar|es?|a)|elimin(?:ar|es?|a)|quit(?:ar|es?|a)|suprim(?:ir|as?|a))"
_NEG_SEND_VERB_PAT = r"(?:env[ií](?:ar|es?|a)|mand(?:ar|es?|a)|publi(?:car|ques?|que))"
_NEG_UI_OPERATE_VERB_PAT = (
    r"(?:puls(?:ar|es?|a)|presion(?:ar|es?|a)|cliqu(?:ear|ees?|ee)|clic(?:ar|ques?|que)|"
    r"hac(?:er|as?|a)\s+(?:un\s+)?clics?|hag(?:as?|a)\s+(?:un\s+)?clics?|"
    r"calcul(?:ar|es?|a)|oper(?:ar|es?|a)|tecl(?:ear|ees?|ee)|apret(?:ar|es?|a)|apriet(?:es?|a)|"
    r"multiplic(?:ar|ques?|que)|sum(?:ar|es?|a)|rest(?:ar|es?|a)|divid(?:ir|as?|a))"
)
_NEG_SCREEN_VERB_PAT = (
    r"(?:"
    r"(?:mir(?:ar|es?|a)|observ(?:ar|es?|a)|analic(?:es?|e)|analiz(?:ar|a)|ve(?:r|as?|a)|le(?:er|as?|a))\s+"
    r"(?:(?:la|mi|esta|tu|ning[uú]n|ningun[oa]s?|una?)\s+)*"
    r"(?:pantalla(?:\s+actual)?|capturas?(?:\s+de\s+pantalla)?|texto(?:\s+en\s+pantalla)?|ventana)"
    r"|captur(?:ar|es?|a)(?:\s+(?:nada(?:\s+m[aá]s)?|(?:la|mi|esta|tu)\s+pantalla(?:\s+actual)?|pantalla|im[aá]genes?|fotos?))?"
    r"|(?:se[ñn]al(?:ar|es?|a)|marc(?:ar|ques?|que)|dibuj(?:ar|es?|a)|resalt(?:ar|es?|a))\s+"
    r"(?:nada(?:\s+m[aá]s)?|(?:(?:ning[uú]n\w*|las?|los?|una?)\s+)*(?:marcas?|anotaciones?|dibujos?|flechas?|c[ií]rculos?|elementos?|botones?)|en\s+(?:la\s+|mi\s+)?pantalla)"
    r")"
)
_NEG_EXEC_VERB_PAT = (
    r"(?:ejecut(?:ar|es?|a)(?:\s+(?:acciones?|nada(?:\s+m[aá]s)?|ning[uú]n\w*(?:\s+acci[oó]n)?|comandos?|herramientas?|cambios?))?|"
    r"(?:reali(?:zar|ces?|ce)|hac(?:er)|hag(?:as?|a))\s+"
    r"(?:nada(?:\s+m[aá]s)?|ning[uú]n\w*(?:\s+(?:acci[oó]n|cambio))?|acciones?|cambios?|modificaciones?))"
)
_NEG_OPEN_DOC_PAT = (
    r"abr(?:ir|as?|a)\s+(?:(?:ning[uú]n|ningun[oa]s?|un[oa]?s?|el|la|los|las|mis?|tus?|ese|esa|este|esta)\s+)?"
    r"(?:archivos?|documentos?|notas?|textos?)"
)
_NEG_OPEN_BROWSER_CHAIN_PAT = (
    r"(?:abr(?:ir|as?|a)|us(?:ar|es?|a))\s+(?:el\s+|mi\s+|tu\s+)?"
    r"(?:navegador(?:\s+(?:web|(?:google\s+)?chrome))?|(?:google\s+)?chrome)"
)
_NEG_OBJ_PAT = (
    r"(?:"
    r"\s+(?:nada(?:\s+m[aá]s)?|ning[uú]n|ningun[oa]s?|cambios?|acciones?|herramientas?|comandos?|"
    r"archivos?|documentos?|notas?|mensajes?|correos?|texto|contenido|datos?|cosas?|ajustes?|configuraci[oó]n|"
    r"bot[oó]n(?:es)?|teclas?|n[uú]meros?|operaci[oó]n(?:es)?|c[aá]lculos?|pantalla|capturas?(?:\s+de\s+pantalla)?|im[aá]genes?)"
    r"|\s+(?:(?:el|la|los|las|un|una|unos|unas|este|esta|ese|esa|mi|mis|tu|tus|ning[uú]n|ningun[oa]s?)\s+)+"
    r"(?:archivos?|documentos?|notas?|mensajes?|correos?|cambios?|acciones?|herramientas?|comandos?|texto|contenido|datos?|ajustes?|configuraci[oó]n|"
    r"bot[oó]n(?:es)?|teclas?|n[uú]meros?|operaci[oó]n(?:es)?|c[aá]lculos?|pantalla|capturas?(?:\s+de\s+pantalla)?|im[aá]genes?)"
    r"(?:\s+(?:['\"][^'\"]+['\"]|[\w.\-]+\.(?:txt|md|pdf|docx|doc|csv|json|py|log|xml|yaml|yml|ini|cfg)))?"
    r"|\s+(?:en\s+(?:[eé]l|ella|disco|el\s+workspace|mi\s+pc|la\s+pc|el\s+archivo|el\s+documento|(?:la\s+|mi\s+)?pantalla)|aqu[ií]|ah[ií]|all[ií])"
    r"|\s+['\"][^'\"]+['\"]"
    r"|\s+[\w.\-]+\.(?:txt|md|pdf|docx|doc|csv|json|py|log|xml|yaml|yml|ini|cfg)\b"
    r")*"
)
_NEG_ACTION_ATOM_PAT = (
    r"(?:(?:me|te|lo|la|los|las|le|les|se)\s+)?"
    r"(?:"
    + _NEG_SCREEN_VERB_PAT
    + "|"
    + _NEG_OPEN_DOC_PAT
    + "|"
    + _NEG_TOUCH_VERB_PAT
    + "|"
    + _NEG_EXEC_VERB_PAT
    + "|"
    + _NEG_WRITE_VERB_PAT
    + "|"
    + _NEG_UI_OPERATE_VERB_PAT
    + "|"
    + _NEG_DELETE_VERB_PAT
    + "|"
    + _NEG_SEND_VERB_PAT
    + r")"
    + _NEG_OBJ_PAT
)
_NEG_CHAIN_ATOM_PAT = (
    r"(?:(?:me|te|lo|la|los|las|le|les|se)\s+)?"
    r"(?:"
    + _NEG_SCREEN_VERB_PAT
    + "|"
    + _NEG_OPEN_BROWSER_CHAIN_PAT
    + "|"
    + _NEG_OPEN_DOC_PAT
    + "|"
    + _NEG_TOUCH_VERB_PAT
    + "|"
    + _NEG_EXEC_VERB_PAT
    + "|"
    + _NEG_WRITE_VERB_PAT
    + "|"
    + _NEG_UI_OPERATE_VERB_PAT
    + "|"
    + _NEG_DELETE_VERB_PAT
    + "|"
    + _NEG_SEND_VERB_PAT
    + r")"
    + _NEG_OBJ_PAT
)
_NEGATED_ACTION_CLAUSE_RE = re.compile(
    r"(?:[,;]\s*(?:(?:pero|aunque|y)\s+)?|\s+(?:pero|aunque|y)\s+|\s+)?"
    r"\b(?:sin|no|ni)\s+"
    + _NEG_ACTION_ATOM_PAT
    + r"(?:(?:\s*,\s*|\s+ni\s+)"
    + _NEG_CHAIN_ATOM_PAT
    + r")*",
    flags=re.IGNORECASE,
)
_NEG_CAT_WRITE_RE = re.compile(
    r"\b(?:escrib|guard|cre(?:ar|es?|a)|gener|redact|elabor|modifi|edit|cambi|anot|sobrescrib|actuali|toc|toq|hac(?:er|as?)\s+cambios?|hag(?:as?|a)\s+cambios?)",
    flags=re.IGNORECASE,
)
_NEG_CAT_MODIFY_RE = re.compile(
    r"\b(?:modifi|edit|cambi|toc|toq|actuali|sobrescrib|hac(?:er|as?)\s+cambios?|hag(?:as?|a)\s+cambios?)",
    flags=re.IGNORECASE,
)
_NEG_CAT_SAVE_RE = re.compile(r"\bguard", flags=re.IGNORECASE)
_NEG_CAT_DELETE_RE = re.compile(r"\b(?:borr|elimin|quit|suprim)", flags=re.IGNORECASE)
_NEG_CAT_SEND_RE = re.compile(r"\b(?:envi|mand|publi)", flags=re.IGNORECASE)
_NEG_CAT_UI_OPERATE_RE = re.compile(
    r"\b(?:puls|presion|cliqu|clic(?:ar|ques?|que)?|calcul|oper(?:ar|es?|a)|tecl|apret|apriet|multiplic|sum(?:ar|es?|a)|rest(?:ar|es?|a)|divid)",
    flags=re.IGNORECASE,
)
_NEG_CAT_SCREEN_RE = re.compile(
    r"\b(?:pantalla|captur|senal(?:ar|es?|a)|marc(?:ar|ques?|que)|dibuj|resalt)",
    flags=re.IGNORECASE,
)
_NEG_CAT_OPEN_DOC_RE = re.compile(
    r"\babr(?:ir|as?|a)\s+(?:(?:ningun\w*|un[oa]?s?|el|la|los|las|mis?|tus?|ese|esa|este|esta)\s+)?(?:archivos?|documentos?|notas?|textos?)\b",
    flags=re.IGNORECASE,
)
_NEG_CAT_BROWSER_RE = re.compile(r"\b(?:chrome|navegador)\b", flags=re.IGNORECASE)
_NEG_CAT_ANY_ACTION_RE = re.compile(
    r"\b(?:ejecut(?:ar|es?|a)(?:\s+(?:acciones?|nada|ningun\w*|comandos?|herramientas?))?|"
    r"reali(?:zar|ces?|ce)\s+(?:acciones?|nada|ningun\w*)|"
    r"(?:hacer|hagas?|haga)\s+(?:nada|acciones?|ningun\w*\s+accion))\b",
    flags=re.IGNORECASE,
)
_EXPLICIT_READONLY_CONSULTATION_RE = re.compile(
    r"\b(?:"
    r"(?:solo|solamente|unicamente)\s+(?:responde|contesta|dime|explica(?:me)?|comenta|opina|aconseja(?:me)?)\b"
    r"|responde\s+sin\s+(?:cambiar|modificar|tocar|ejecutar|hacer)\s+(?:nada|cambios?|acciones?)\b"
    r"|(?:no\s+ejecutes|sin\s+ejecutar)\s+(?:acciones?|nada|ningun\w*)\b"
    r"|(?:no\s+realices|sin\s+realizar)\s+(?:acciones?|nada|cambios?)\b"
    r"|(?:no\s+hagas|sin\s+hacer)\s+(?:nada|acciones?)\b"
    r")",
    flags=re.IGNORECASE,
)
_SOFT_NO_CHANGE_RE = re.compile(
    r"\b(?:sin\s+(?:cambiar|modificar|tocar)\s+nada|no\s+(?:cambies|modifiques|toques)\s+nada|"
    r"sin\s+hacer\s+cambios?|no\s+hagas\s+cambios?)\b",
    flags=re.IGNORECASE,
)
_SELF_INTROSPECTION_CONSULTATION_RE = re.compile(
    r"(?:"
    r"\bque\s+capacidades\s+y\s+configuracion\b"
    r"|\bque\s+(?:capacidades|funciones|funcionalidades|herramientas|configuracion|opciones|modos?|limites?|limitaciones)\b"
    r".{0,50}\b(?:tienes|posees|soportas|ofreces|incluyes|usas|manejas)\b"
    r"|\bcomo\s+(?:funciona(?:s)?|opera(?:s)?|trabaja(?:s)?)\s+"
    r"(?:tu\s+|el\s+)?(?:modo|sistema|voz|vision|pantalla|arquitectura|control|asistente|para\s+ver|para\s+hablar|para\s+controlar)\b"
    r"|\bcomo\s+funcionas\b"
    r"|\bque\s+(?:ajustes?|cambios?|mejoras?|configuracion(?:es)?)\s+(?:recomiendas?|sugieres?|propones?|aconsejas?)\b"
    r"|\bque\s+(?:falta|te\s+falta|se\s+puede\s+mejorar|podrias?\s+mejorar|necesitas?\s+para\s+(?:mejorar|acercarte))\b"
    r"|^[¿¡\s]*(?:por\s+favor[,\s]+)?(?:(?:nova|jarvis)[,\s]+)?explica(?:me)?\s+(?:como|que|por\s+que|cual\w*)\b"
    r")",
    flags=re.IGNORECASE,
)
_AFFIRMATIVE_ACTION_OVERRIDE_RE = re.compile(
    r"\b(?:abre|abrir|abreme|ejecuta|inicia|enfoca|lanza|"
    r"busca\s+en\s+(?:la\s+)?(?:web|internet)|investiga\s+en\s+(?:la\s+)?(?:web|internet)|"
    r"ves\s+en\s+(?:mi\s+|la\s+)?pantalla|que\s+estas\s+viendo|que\s+tengo\s+en\s+la\s+pantalla|"
    r"(?:analiza|mira|observa|captura|lee)\s+(?:la\s+|mi\s+|esta\s+)?pantalla|"
    r"senala(?:me)?\s+(?:donde|el|la|en\s+pantalla)|muestrame\s+(?:donde|con\s+una?\s+(?:flecha|circulo|etiqueta))|"
    r"donde\s+esta\s+(?:el\s+(?:boton|icono|menu|campo)|la\s+(?:barra|opcion|pestana)|guardar|configuracion)|"
    r"marca\s+con\s+una?\s+(?:circulo|flecha|etiqueta)|pon\s+una\s+etiqueta|"
    r"usa\s+(?:la\s+)?(?:calculadora|bloc\s+de\s+notas|notepad)|"
    r"que\s+sabes\s+sobre|que\s+aprendiste|que\s+has\s+aprendido)\b",
    flags=re.IGNORECASE,
)
_LIVE_SCREEN_INSPECT_RE = re.compile(
    r"\b(?:"
    r"ves\s+(?:aqui\s+)?en\s+(?:mi\s+|la\s+)?pantalla"
    r"|que\s+estas\s+viendo"
    r"|mi\s+pantalla"
    r"|(?:analiza|mira|observa|revisa|captura|lee|inspecciona)\s+(?:lo\s+que\s+(?:dice|hay|aparece)\s+(?:en\s+)?)?(?:la\s+|esta\s+|mi\s+)?pantalla(?:\s+actual)?"
    r"|captura\s+de\s+pantalla"
    r"|que\s+(?:hay|aparece|dice|se\s+ve|texto\s+(?:hay|aparece|dice|tiene))\s+(?:en\s+)?(?:la\s+|esta\s+|mi\s+)?pantalla"
    r"|que\s+dice\s+la\s+pantalla"
    r"|(?:lee|leer|(?:dime\s+)?que\s+(?:texto\s+(?:aparece|dice|hay|tiene)|dice|aparece))\s+"
    r"(?:(?:el\s+texto\s+(?:de|del|en)|en|de|del|tiene)\s+)?(?:el\s+|la\s+|ese\s+|esa\s+)?"
    r"(?:boton|barra(?:\s+superior|\s+inferior|\s+lateral)?|parte\s+(?:superior|inferior)|esquina\s+(?:superior|inferior)|encabezado|etiqueta|icono|titulo\s+de\s+la\s+ventana)"
    r")\b",
    flags=re.IGNORECASE,
)

# Deterministic desktop app operation (Calculator arithmetic, Notepad typing, generic "Usa <app> para <tarea>")
_CALC_APP_RE = re.compile(
    r"\b(?:calculadora(?:\s+de\s+windows(?:\s+(?:11|10))?)?|windows\s+calculator|calculator|calc(?:\.exe)?)\b",
    flags=re.IGNORECASE,
)
_CALC_ACTION_VERB_RE = re.compile(
    r"\b(?:calcul(?:ar|a|as|an|e|es|en|ando|ame|alo|ala)|"
    r"multiplic(?:ar|a|as|an|e|es|en|ando|ame|alo|ala)|"
    r"sum(?:ar|a|as|an|e|es|en|ando|ame|alo|ala)|"
    r"rest(?:ar|a|as|an|e|es|en|ando|ame|alo|ala)|"
    r"divid(?:ir|e|es|en|a|as|an|iendo|eme|elo|ela)|"
    r"oper(?:ar|a|as|an|e|es|en|ando)|"
    r"resuelv(?:e|es|en|a|as|an)|resolv(?:er|iendo)|"
    r"obt[eé]n(?:er|ga|gas)?|"
    r"haz\s+(?:la\s+|una\s+)?(?:cuenta|operaci[oó]n|multiplicaci[oó]n|suma|resta|divisi[oó]n))\b",
    flags=re.IGNORECASE,
)
_MATH_BINARY_EXPR_RE = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:[+\-*/x×÷·]|\b(?:por|mas|m[aá]s|menos|entre|dividido(?:\s+(?:entre|por))?)\b)\s*-?\d+(?:[.,]\d+)?",
    flags=re.IGNORECASE,
)
_NOTEPAD_APP_RE = re.compile(r"\b(?:bloc\s+de\s+notas|notepad(?:\.exe)?)\b", flags=re.IGNORECASE)
_NOTEPAD_TYPE_VERB_RE = re.compile(
    r"\b(?:escribe|escribir|teclea|teclear|anota|anotar|redacta|redactar|pon|poner)\b",
    flags=re.IGNORECASE,
)
_NOTEPAD_TEXT_EXTRACT_RE = re.compile(
    r"\b(?:escrib(?:e|ir)|tecle(?:a|ar)|anot(?:a|ar)|redact(?:a|ar)|pon(?:er)?)\s+(?:el\s+texto\s+)?(.+)$",
    flags=re.IGNORECASE,
)
_NOTEPAD_TEXT_TAIL_APP_RE = re.compile(
    r"\s+(?:en|con|usando)\s+(?:el\s+|la\s+)?(?:bloc\s+de\s+notas|notepad(?:\.exe)?)\b.*$",
    flags=re.IGNORECASE,
)
_USE_DESKTOP_APP_FOR_TASK_RE = re.compile(
    r"\b(?:usa|usar|utiliza|utilizar)\s+"
    r"(?P<qual>(?:la\s+)?(?:app|aplicaci[oó]n)(?:\s+de\s+escritorio)?(?:\s+de)?\s+|"
    r"(?:el\s+)?(?:programa|aplicativo)(?:\s+de)?\s+)?"
    r"(?:(?:el|la)\s+)?"
    r"(?P<app>[A-ZÁÉÍÓÚÑa-záéíóúñ0-9][A-ZÁÉÍÓÚÑa-záéíóúñ0-9 +._\-]{1,34}?)\s+"
    r"(?:para\s+(?:[a-záéíóúñ]{2,})|y\s+(?:[a-záéíóúñ]{2,}))",
    flags=re.IGNORECASE,
)
_IN_DESKTOP_APP_ACTION_RE = re.compile(
    r"\b(?:en|dentro\s+de)\s+"
    r"(?:(?:la\s+)?(?:app|aplicaci[oó]n)(?:\s+de\s+escritorio)?(?:\s+de)?\s+|"
    r"(?:el\s+)?(?:programa|aplicativo)(?:\s+de)?\s+)?"
    r"(?:(?:el|la)\s+)?"
    r"(?P<app>excel|word|powerpoint|outlook|paint|mspaint|libreoffice|obs|photoshop|figma|"
    r"vscode|vs\s+code|visual\s+studio\s+code|codex|slack|notion|spotify|blender|obsidian|antigravity)\b"
    r".{0,24}\b(?:ordena\w*|filtra\w*|selecciona\w*|edita\w*|cambia\w*|llena\w*|rellena\w*|"
    r"completa\w*|formatea\w*|copia\w*|pega\w*|guarda\w*|exporta\w*|calcula\w*|agrega\w*|"
    r"inserta\w*|busca\w*|revisa\w*|actualiza\w*|crea\w*|dibuja\w*|escribe\w*|pulsa\w*|presiona\w*|haz\s+clic\w*)\b",
    flags=re.IGNORECASE,
)
_KNOWN_DESKTOP_OPERABLE_APPS: dict[str, str] = {
    "calculadora": "calculadora",
    "calculadora de windows": "calculadora",
    "calculator": "calculadora",
    "windows calculator": "calculadora",
    "calc": "calculadora",
    "bloc de notas": "bloc de notas",
    "notepad": "bloc de notas",
    "notepad++": "Notepad++",
    "excel": "Excel",
    "word": "Word",
    "powerpoint": "PowerPoint",
    "outlook": "Outlook",
    "paint": "Paint",
    "mspaint": "Paint",
    "wordpad": "WordPad",
    "onenote": "OneNote",
    "libreoffice": "LibreOffice",
    "obs": "OBS",
    "photoshop": "Photoshop",
    "figma": "Figma",
    "vscode": "VS Code",
    "vs code": "VS Code",
    "visual studio code": "Visual Studio Code",
    "visual studio": "Visual Studio",
    "codex": "Codex",
    "chatgpt": "ChatGPT",
    "claude": "Claude",
    "slack": "Slack",
    "teams": "Teams",
    "zoom": "Zoom",
    "notion": "Notion",
    "spotify": "Spotify",
    "blender": "Blender",
    "obsidian": "Obsidian",
    "antigravity": "Antigravity",
    "vlc": "VLC",
    "gimp": "GIMP",
    "audacity": "Audacity",
    "terminal": "Terminal",
    "explorador": "Explorador",
    "explorer": "Explorer",
}
_NON_DESKTOP_APP_WORDS = frozenset({
    "chrome",
    "google chrome",
    "navegador",
    "el navegador",
    "internet",
    "web",
    "la web",
    "cursor",
    "tu cursor",
    "el cursor",
    "propio cursor",
    "mouse",
    "raton",
    "teclado",
    "pantalla",
    "voz",
    "microfono",
    "camara",
    "memoria",
    "rag",
    "python",
    "ejemplo",
    "un ejemplo",
    "imaginacion",
    "tu imaginacion",
    "criterio",
    "tu criterio",
    "sentido comun",
    "palabras",
    "herramienta",
    "herramientas",
})


def _extract_calculator_expression(goal_text: str) -> str:
    """Extracts and normalizes an arithmetic expression from a Spanish/English Calculator request."""
    raw = (goal_text or "").strip()
    if not raw:
        return ""
    stripped = _CALC_APP_RE.sub(" ", raw)
    folded = fold_accents(stripped.lower())
    lead_op = ""
    if re.search(r"\bdivid\w*\b", folded):
        lead_op = "/"
    elif re.search(r"\bmultiplica\w*\b", folded):
        lead_op = "*"
    elif re.search(r"\bsuma\w*\b", folded):
        lead_op = "+"
    elif re.search(r"\bresta\w*\b", folded):
        lead_op = "-"

    norm = folded
    norm = re.sub(r"(?<=\d),(?=\d)", ".", norm)
    norm = re.sub(r"\bdividido\s+(?:entre|por)\b", " / ", norm)
    norm = re.sub(r"\bmultiplicado\s+por\b", " * ", norm)
    norm = re.sub(r"\bentre\b", " / ", norm)
    norm = re.sub(r"\bmas\b", " + ", norm)
    norm = re.sub(r"\bmenos\b", " - ", norm)
    por_op = " / " if (lead_op == "/" and "/" not in norm) else " * "
    norm = re.sub(r"\bpor\b", por_op, norm)
    norm = re.sub(r"[×·]", " * ", norm)
    norm = re.sub(r"÷", " / ", norm)
    norm = re.sub(r"(?<=[\d\)])\s*x\s*(?=[\-\d\(])", " * ", norm)
    if lead_op and not re.search(r"\d\s*[+\-*/]\s*-?\d", norm):
        norm = re.sub(r"(?<=\d)\s+y\s+(?=-?\d)", f" {lead_op} ", norm)

    expr_re = re.compile(
        r"\(?\s*-?\d+(?:\.\d+)?(?:\s*[+\-*/]\s*\(?\s*-?\d+(?:\.\d+)?\s*\)?)+\s*\)?"
    )
    matches = [m.group(0).strip() for m in expr_re.finditer(norm)]
    if not matches:
        return ""
    best = max(matches, key=len)
    best = re.sub(r"\s*([+\-*/])\s*", r" \1 ", best)
    best = re.sub(r"\(\s+", "(", best)
    best = re.sub(r"\s+\)", ")", best)
    return re.sub(r"\s{2,}", " ", best).strip()


def _parse_desktop_app_operation(
    goal_text: str,
    clean_goal_text: str,
    folded_unquoted: str,
    negated_categories: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """Detects deterministic desktop-app operation intents (Calculator math, Notepad typing, or 'Usa <app> para ...')."""
    f_unq = (folded_unquoted or "").strip()
    if not f_unq or "ui_operate" in negated_categories or "any_action" in negated_categories:
        return None
    if _VISUAL_EXCLUDE_RE.search(f_unq):
        return None

    # 1. Windows Calculator arithmetic (requires explicit Calculator app mention + math verb/expression)
    if _CALC_APP_RE.search(f_unq) and (
        _CALC_ACTION_VERB_RE.search(f_unq) or _MATH_BINARY_EXPR_RE.search(f_unq)
    ):
        expr = _extract_calculator_expression(clean_goal_text or goal_text)
        return {
            "kind": "calculate",
            "app": "calculadora",
            "expression": expr,
        }

    # 2. Bloc de notas / Notepad text entry (requires explicit Notepad mention + write verb, not negated)
    if (
        "write" not in negated_categories
        and _NOTEPAD_APP_RE.search(f_unq)
        and _NOTEPAD_TYPE_VERB_RE.search(f_unq)
    ):
        src = clean_goal_text or goal_text
        m_q = _QUOTED_CAPTURE_RE.search(src)
        if m_q and m_q.group(1).strip():
            txt = m_q.group(1).strip()
        else:
            m_t = _NOTEPAD_TEXT_EXTRACT_RE.search(src)
            txt = _NOTEPAD_TEXT_TAIL_APP_RE.sub("", m_t.group(1)).strip(" .,:;\"'") if m_t else ""
        return {
            "kind": "type_text",
            "app": "bloc de notas",
            "text": txt,
        }

    # 3. Generic "Usa <app> para <acción>" for known desktop apps or explicitly qualified desktop apps
    m_use = _USE_DESKTOP_APP_FOR_TASK_RE.search(clean_goal_text or goal_text)
    if m_use:
        raw_app = m_use.group("app").strip(" .,:;\"'")
        raw_app_clean = re.sub(r"\s+de\s+windows(?:\s+(?:11|10))?$", "", raw_app, flags=re.IGNORECASE).strip()
        app_key = fold_accents(raw_app_clean.lower())
        if app_key in _NON_DESKTOP_APP_WORDS:
            return None
        has_qualifier = bool(m_use.group("qual"))
        canonical = _KNOWN_DESKTOP_OPERABLE_APPS.get(app_key)
        if canonical == "calculadora":
            return {
                "kind": "calculate",
                "app": "calculadora",
                "expression": _extract_calculator_expression(clean_goal_text or goal_text),
            }
        if canonical or (has_qualifier and 2 <= len(raw_app_clean) <= 36):
            return {
                "kind": "generic_app",
                "app": canonical or raw_app_clean,
            }

    # 4. "En <known_desktop_app> <acción>" (e.g. "En Excel ordena esta tabla", "En Paint dibuja un círculo")
    m_in = _IN_DESKTOP_APP_ACTION_RE.search(f_unq)
    if m_in:
        in_key = fold_accents(m_in.group("app").strip().lower())
        canonical_in = _KNOWN_DESKTOP_OPERABLE_APPS.get(in_key)
        if canonical_in:
            return {
                "kind": "generic_app",
                "app": canonical_in,
            }

    return None


def has_desktop_app_operation_intent(text: str, folded_text: str | None = None) -> bool:
    """Fast intent helper: True when `text` explicitly asks to operate a desktop app (e.g. Calculator, Notepad, Excel)."""
    clean_text, neg_cats = _strip_negated_action_clauses_cached(text or "")
    if "ui_operate" in neg_cats or "any_action" in neg_cats:
        return False
    unq = _QUOTE_SPAN_RE.sub(" ", clean_text) if ("'" in clean_text or '"' in clean_text) else clean_text
    f_unq = folded_text if folded_text is not None else fold_accents(unq.lower())
    if _VISUAL_DESKTOP_MANIP_RE.search(f_unq):
        return True
    return _parse_desktop_app_operation(text or "", clean_text, f_unq, neg_cats) is not None


_EXPLICIT_RESUME_MISSION_RE = re.compile(
    r"^(?:(?:por\s+favor|nova|jarvis|ok|bueno|ahora|listo)\s*[,:]?\s*)*"
    r"(?:"
    r"(?:reanuda(?:r)?|continua(?:r)?|retoma(?:r)?)"
    r"(?:\s+(?:con\s+)?(?:la\s+|el\s+)?(?:operacion|tarea|mision|ejecucion|accion|ultima\s+(?:operacion|tarea|mision)))?"
    r"|sigue\s+(?:con\s+)?(?:la\s+)?(?:operacion|tarea|mision|ejecucion|accion|ultima\s+(?:operacion|tarea|mision))"
    r")"
    r"(?:\s+(?:ahora|ya|por\s+favor|nova|jarvis))?"
    r"[\s.!?,;:]*$",
    flags=re.IGNORECASE,
)


def is_explicit_resume_mission_request(text: str) -> bool:
    """True for standalone explicit mission/operation resume commands; excludes media, perception, Flow, handoffs, and consultations."""
    raw = (text or "").strip()
    if not raw or "?" in raw or "¿" in raw:
        return False
    if is_pure_consultation_request(raw):
        return False
    _, neg_cats = _strip_negated_action_clauses_cached(raw)
    if "any_action" in neg_cats:
        return False
    folded = fold_accents(raw.lower()).strip()
    if re.match(r"^(?:no|sin|ni|nunca)\b", folded):
        return False
    return bool(_EXPLICIT_RESUME_MISSION_RE.match(folded))


_NEGATED_WRITE_TOOLS: frozenset[str] = frozenset({
    "write_text_file",
    "generate_document",
    "organize_directory",
    "open_workspace_document",
    "local_edit_text",
    "local_draft_form",
    "local_draft_sequence",
    "local_approved_form",
    "local_approved_dialog",
    "local_set_control",
    "local_temporal",
    "local_list_reorder",
})
_NEGATED_MODIFY_EXTRA_TOOLS: frozenset[str] = frozenset({
    "delete_file",
    "operate_desktop_app",
    "operate_screen_and_web",
    "interact_with_screen",
    "send_social_message",
    "send_whatsapp_voice_note",
})
_NEGATED_UI_OPERATE_TOOLS: frozenset[str] = frozenset({
    "operate_desktop_app",
    "operate_screen_and_web",
    "interact_with_screen",
    "keyboard_mouse_action",
})
_NEGATED_SCREEN_TOOLS: frozenset[str] = frozenset({
    "analyze_screen_and_uia",
    "capture_screen",
    "inspect_active_window_uia",
    "get_digital_context",
    "find_on_screen",
    "guide_on_screen",
})
_NEGATED_DELETE_TOOLS: frozenset[str] = frozenset({
    "delete_file",
    "organize_directory",
})
_NEGATED_OPEN_DOC_TOOLS: frozenset[str] = frozenset({
    "open_workspace_document",
})
_NEGATED_SEND_TOOLS: frozenset[str] = frozenset({
    "send_social_message",
    "send_whatsapp_voice_note",
})
_NEGATED_BROWSER_TOOLS: frozenset[str] = frozenset({
    "open_browser_url",
    "control_chrome_tabs",
})


_NEG_QUICK_HINT_RE = re.compile(
    r"\b(?:sin|no|ni|solo|s[oó]lo|solamente|[uú]nicamente|vez|lugar|fuera)\b",
    flags=re.IGNORECASE,
)
_CONSULT_QUICK_HINT_RE = re.compile(
    r"\b(?:solo|s[oó]lo|solamente|[uú]nicamente|sin|no|capacidades|funciones|funcionalidades|"
    r"configuraci[oó]n|configuracion|funciona|funcionas|opera|operas|trabaja|trabajas|"
    r"ajustes?|recomiendas?|sugieres?|propones?|aconsejas?|falta|mejorar|explica(?:me)?|"
    r"expl[ií]came|responde)\b",
    flags=re.IGNORECASE,
)


@lru_cache(maxsize=256)
def _strip_negated_action_clauses_cached(text: str) -> tuple[str, frozenset[str]]:
    """Cached core for Spanish negated action clause stripping outside quotes."""
    raw = text or ""
    if not raw.strip() or _NEG_QUICK_HINT_RE.search(raw) is None:
        return raw, frozenset()

    quote_spans = [(m.start(), m.end()) for m in _QUOTE_SPAN_RE.finditer(raw)] if ("'" in raw or '"' in raw) else []

    def _in_quotes(pos: int) -> bool:
        return any(qs <= pos < qe for qs, qe in quote_spans)

    categories: set[str] = set()
    kept_parts: list[str] = []
    last_end = 0
    matched_any = False

    for m in _NEGATED_ACTION_CLAUSE_RE.finditer(raw):
        if _in_quotes(m.start()):
            continue
        matched_any = True
        span_folded = fold_accents(m.group(0).lower())
        if _NEG_CAT_WRITE_RE.search(span_folded):
            categories.add("write")
        if _NEG_CAT_MODIFY_RE.search(span_folded):
            categories.add("modify")
        if _NEG_CAT_SAVE_RE.search(span_folded):
            categories.add("save")
        if _NEG_CAT_DELETE_RE.search(span_folded):
            categories.add("delete")
        if _NEG_CAT_SEND_RE.search(span_folded):
            categories.add("send")
        if _NEG_CAT_UI_OPERATE_RE.search(span_folded):
            categories.add("ui_operate")
        if _NEG_CAT_SCREEN_RE.search(span_folded):
            categories.add("screen")
        if _NEG_CAT_OPEN_DOC_RE.search(span_folded):
            categories.add("open_doc")
        if _NEG_CAT_BROWSER_RE.search(span_folded):
            categories.add("browser")
        if _NEG_CAT_ANY_ACTION_RE.search(span_folded):
            categories.add("any_action")
        kept_parts.append(raw[last_end : m.start()])
        last_end = m.end()

    unq_folded = fold_accents((_QUOTE_SPAN_RE.sub(" ", raw) if quote_spans else raw).lower())
    if ("chrome" in unq_folded or "navegador" in unq_folded) and _NEGATED_BROWSER_RE.search(unq_folded):
        categories.add("browser")
    if _EXPLICIT_READONLY_CONSULTATION_RE.search(unq_folded):
        categories.add("any_action")

    if not matched_any:
        return raw, frozenset(categories)

    kept_parts.append(raw[last_end:])
    cleaned = " ".join(part for part in kept_parts if part)
    cleaned = re.sub(r"\s+([,.;:?!])", r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"^[,\s;]+", "", cleaned).strip()
    if cleaned in (".", ",", ";", ":", "!", "?"):
        cleaned = ""
    return cleaned, frozenset(categories)


def _strip_negated_action_clauses(text: str) -> tuple[str, set[str]]:
    """Removes Spanish negated action clauses outside quotes and returns `(cleaned_text, negated_categories)`."""
    cleaned, cats = _strip_negated_action_clauses_cached(text or "")
    return cleaned, set(cats)


def extract_negated_action_categories(text: str) -> set[str]:
    """Returns normalized negated action categories detected in `text`."""
    _, cats = _strip_negated_action_clauses_cached(text or "")
    return set(cats)


@lru_cache(maxsize=256)
def is_pure_consultation_request(text: str) -> bool:
    """Returns True for explicit no-action / self-introspection / advisory questions that must not invoke tools."""
    raw = (text or "").strip()
    if not raw or _CONSULT_QUICK_HINT_RE.search(raw) is None:
        return False
    unq = _QUOTE_SPAN_RE.sub(" ", raw) if ("'" in raw or '"' in raw) else raw
    folded = fold_accents(unq.lower())
    if _EXPLICIT_READONLY_CONSULTATION_RE.search(folded):
        return True
    cleaned, cats = _strip_negated_action_clauses_cached(unq)
    if "any_action" in cats:
        return True
    cleaned_folded = fold_accents(cleaned.lower()).strip(" .,:;!?¿¡")
    if _SELF_INTROSPECTION_CONSULTATION_RE.search(cleaned_folded):
        if not _AFFIRMATIVE_ACTION_OVERRIDE_RE.search(cleaned_folded):
            return True
    if _SOFT_NO_CHANGE_RE.search(folded) and not _AFFIRMATIVE_ACTION_OVERRIDE_RE.search(cleaned_folded):
        if "?" in raw or "¿" in raw or any(
            k in cleaned_folded for k in ("responde", "explica", "dime", "recomienda", "opina", "mejorar", "falta")
        ):
            return True
    return False


def _filter_negated_steps(goal: str, steps: list[Any]) -> list[Any]:
    """Post-plan negation safety filter that strips tools explicitly forbidden by negated clauses or consultation constraints."""
    if not steps:
        return steps
    _, cats = _strip_negated_action_clauses_cached(goal or "")
    if "any_action" in cats or is_pure_consultation_request(goal):
        return []
    if not cats:
        return steps

    forbidden: set[str] = set()
    if "write" in cats or "save" in cats or "modify" in cats:
        forbidden.update(_NEGATED_WRITE_TOOLS)
    if "modify" in cats:
        forbidden.update(_NEGATED_MODIFY_EXTRA_TOOLS)
    if "delete" in cats:
        forbidden.update(_NEGATED_DELETE_TOOLS)
    if "open_doc" in cats:
        forbidden.update(_NEGATED_OPEN_DOC_TOOLS)
    if "send" in cats:
        forbidden.update(_NEGATED_SEND_TOOLS)
    if "ui_operate" in cats:
        forbidden.update(_NEGATED_UI_OPERATE_TOOLS)
    if "screen" in cats:
        forbidden.update(_NEGATED_SCREEN_TOOLS)
    if "browser" in cats:
        forbidden.update(_NEGATED_BROWSER_TOOLS)

    if not forbidden:
        return steps

    dropped_ids: set[str] = set()
    kept: list[Any] = []
    for st in steps:
        if isinstance(st, dict):
            tname = str(st.get("tool_name") or "")
            sid = str(st.get("step_id") or "")
            st_args = st.get("arguments") or {}
        else:
            tname = str(getattr(st, "tool_name", "") or "")
            sid = str(getattr(st, "step_id", "") or "")
            st_args = getattr(st, "arguments", None) or {}
        block_write_typing = (
            "write" in cats
            and (
                (
                    tname == "operate_desktop_app"
                    and str(st_args.get("action") or "").strip().lower() in ("type_text", "clear_and_type")
                )
                or (
                    tname == "guide_on_screen"
                    and str(st_args.get("preferred_shape") or "").strip().lower() == "note"
                )
            )
        )
        if tname and (tname in forbidden or block_write_typing):
            if sid:
                dropped_ids.add(sid)
            continue
        kept.append(st)

    if dropped_ids:
        for st in kept:
            if isinstance(st, dict) and st.get("depends_on"):
                st["depends_on"] = [d for d in st["depends_on"] if d not in dropped_ids]
            elif hasattr(st, "depends_on") and st.depends_on:
                st.depends_on = [d for d in st.depends_on if d not in dropped_ids]
    return kept


class LocalHeuristicPlannerProvider:
    """
    100% offline deterministic local planner/responder.
    Ensures core Windows, files, hardware diagnostics, memory & scheduling work with zero internet.
    """

    name = "local_offline"
    kind = "local"

    def is_available(self) -> bool:
        return True

    _COMPOUND_CONNECTOR_RE = re.compile(
        r"\s+(?:y\s+adem[aá]s|y\s+tambi[eé]n|al\s+mismo\s+tiempo|en\s+paralelo|y\s+luego|luego|y\s+despu[eé]s|despu[eé]s)\s+"
        r"|\s*;\s*"
        r"|,\s*(?=(?:abre|abrir|[aá]breme|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|inicia|ejecuta|enfoca)\b)"
        r"|\s+y\s+(?=(?:abre|abrir|[aá]breme|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|inicia|ejecuta|enfoca)\b)",
        flags=re.IGNORECASE,
    )
    _SEQUENTIAL_RE = re.compile(r"^\s*(?:y\s+)?(?:luego|despu[eé]s)\s*$", flags=re.IGNORECASE)
    _NON_SPLIT_PREFIXES = (
        "aprende", "capta", "captura", "recuerda siempre", "guarda esta regla",
        "ten en cuenta", "crea una skill", "crea skill", "mejora la skill", "parcha la skill",
        "genera un video", "crea un video", "haz un video", "hazme un video", "quiero un video", "produce un video",
    )
    _WEB_SITE_PATTERNS: tuple[tuple[str, str], ...] = (
        ("tradingview", "https://www.tradingview.com/chart/"),
        ("binance", "https://www.binance.com"),
        ("facebook", "https://www.facebook.com"),
        ("youtube music", "https://music.youtube.com"),
        ("youtube", "https://www.youtube.com"),
        ("instagram", "https://www.instagram.com/direct/inbox/"),
        ("whatsapp", "https://web.whatsapp.com"),
        ("messenger", "https://www.messenger.com"),
        ("gmail", "https://mail.google.com"),
        ("mi correo", "https://mail.google.com"),
        ("el correo", "https://mail.google.com"),
        ("correo electronico", "https://mail.google.com"),
        ("correo electrónico", "https://mail.google.com"),
        ("chatgpt", "https://chatgpt.com"),
        ("github", "https://github.com"),
        ("twitter", "https://x.com"),
        ("x.com", "https://x.com"),
        ("discord", "https://discord.com/channels/@me"),
        ("linkedin", "https://www.linkedin.com/messaging/"),
        ("tiktok", "https://www.tiktok.com/messages"),
        ("reddit", "https://www.reddit.com/chat"),
        ("netflix", "https://www.netflix.com"),
        ("spotify", "https://open.spotify.com"),
        ("soundcloud", "https://soundcloud.com"),
        ("twitch", "https://www.twitch.tv"),
        ("amazon", "https://www.amazon.com"),
        ("mercado libre", "https://www.mercadolibre.com"),
        ("mercadolibre", "https://www.mercadolibre.com"),
        ("mercado pago", "https://www.mercadopago.com"),
        ("mercadopago", "https://www.mercadopago.com"),
        ("paypal", "https://www.paypal.com"),
        ("stripe", "https://dashboard.stripe.com"),
        ("canva", "https://www.canva.com"),
        ("notion", "https://www.notion.so"),
        ("drive", "https://drive.google.com"),
        ("maps", "https://maps.google.com"),
        ("google finance", "https://www.google.com/finance/"),
        ("yahoo finance", "https://finance.yahoo.com/"),
        ("investing", "https://www.investing.com/"),
        ("google flow", "https://labs.google/fx/tools/flow"),
        ("flow.google", "https://flow.google"),
        ("google.com", "https://www.google.com"),
        ("openrouter", "https://openrouter.ai"),
        ("together ai", "https://www.together.ai"),
        ("perplexity", "https://www.perplexity.ai"),
        ("deepseek", "https://chat.deepseek.com"),
        ("huggingface", "https://huggingface.co"),
        ("wikipedia", "https://es.wikipedia.org"),
        ("google ai studio", "https://aistudio.google.com"),
        ("ai studio", "https://aistudio.google.com"),
        ("neal.fun", "https://neal.fun"),
        ("you.com", "https://you.com"),
        ("poe.com", "https://poe.com"),
        ("claude.ai", "https://claude.ai"),
        ("cloudflare", "https://dash.cloudflare.com"),
        ("yunamo", "https://yunamo.com"),
        ("nodeloc", "https://www.nodeloc.com"),
        ("vercel", "https://vercel.com"),
        ("netlify", "https://app.netlify.com"),
        ("namecheap", "https://www.namecheap.com"),
        ("godaddy", "https://www.godaddy.com"),
        ("porkbun", "https://porkbun.com"),
        ("dynadot", "https://www.dynadot.com"),
        ("hostinger", "https://hpanel.hostinger.com"),
        ("supabase", "https://supabase.com/dashboard"),
        ("firebase", "https://console.firebase.google.com"),
        ("digitalocean", "https://cloud.digitalocean.com"),
        ("render", "https://dashboard.render.com"),
        ("railway", "https://railway.app"),
    )
    _WEB_SITE_MAP: dict[str, str] = dict(_WEB_SITE_PATTERNS)
    _WEB_SITE_COMBINED_RE = re.compile(
        r"\b(?:"
        + "|".join(re.escape(kw) for kw, _ in sorted(_WEB_SITE_PATTERNS, key=lambda kv: len(kv[0]), reverse=True))
        + r")\b"
    )
    _BARE_DOMAIN_RE = re.compile(
        r"(?<![@\w./\\\-])([a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)*"
        r"\.(?:com|org|net|ai|io|co|app|dev|fun|edu|gov|gob|pe|es|mx|ar|cl|br|uk|de|fr|jp|gg|tv|me|xyz|info|biz|news|cloud|tech|store|online|site|web|google|chat|pro|us|ca|eu|ch|nl|se|it|pt|in|au)"
        r"(?:\.[a-z]{2})?(?:/[^\s'\",;)]*)?)(?![@\w])",
        flags=re.IGNORECASE,
    )

    @staticmethod
    def _url_dedupe_key(url: str) -> tuple[str, str]:
        p = urllib.parse.urlparse(url.strip())
        host = (p.netloc or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = (p.path or "").rstrip("/")
        if p.query:
            path = f"{path}?{p.query}"
        return host, path

    @classmethod
    def _extract_web_targets(cls, text: str) -> list[str]:
        clean = (text or "").strip()
        if not clean:
            return []
        low = clean.lower()
        matches: list[tuple[int, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        occupied_spans: list[tuple[int, int]] = (
            [(m.start(), m.end()) for m in _EMAIL_RE.finditer(clean)] if "@" in clean else []
        )

        def _overlaps(start: int, end: int) -> bool:
            return any(s < end and start < e for s, e in occupied_spans)

        def _record(start: int, end: int, url: str) -> None:
            occupied_spans.append((start, end))
            key = cls._url_dedupe_key(url)
            if key not in seen_keys:
                seen_keys.add(key)
                matches.append((start, url))

        if "://" in clean:
            for m in _HTTP_URL_RE.finditer(clean):
                url = m.group(0).rstrip(").;:,")
                _record(m.start(), m.end(), url)

        if "www." in low:
            for m in _WWW_URL_RE.finditer(clean):
                if _overlaps(m.start(), m.end()):
                    continue
                raw_dom = m.group(0).rstrip(").;:,")
                host_part, *rest = raw_dom.split("/", 1)
                url = f"https://{host_part.lower()}" + (f"/{rest[0]}" if rest else "")
                _record(m.start(), m.end(), url)

        if "." in clean:
            for m in cls._BARE_DOMAIN_RE.finditer(clean):
                if _overlaps(m.start(), m.end()):
                    continue
                raw_dom = m.group(1).rstrip(").;:,")
                host_part, *rest = raw_dom.split("/", 1)
                url = f"https://{host_part.lower()}" + (f"/{rest[0]}" if rest else "")
                _record(m.start(), m.end(), url)

        for m in cls._WEB_SITE_COMBINED_RE.finditer(low):
            if _overlaps(m.start(), m.end()):
                continue
            url = cls._WEB_SITE_MAP.get(m.group(0))
            if url:
                _record(m.start(), m.end(), url)

        if "x" in low and (matches or _WEB_OR_OPEN_INTENT_FOR_X_RE.search(low)):
            for m_x in _STANDALONE_X_SITE_RE.finditer(clean):
                x_start, x_end = m_x.start(1), m_x.end(1)
                if _overlaps(x_start, x_end):
                    continue
                _record(x_start, x_end, "https://x.com")

        if not seen_keys and any(t in low for t in ("acciones", "bolsa")):
            matches.append((0, "https://www.tradingview.com/chart/"))

        matches.sort(key=lambda item: item[0])
        return [u for _pos, u in matches]

    @classmethod
    def _has_unresolved_site_intent(cls, text: str) -> bool:
        if cls._extract_web_targets(text):
            return False
        unquoted_low = re.sub(r"['\"][^'\"]*['\"]", " ", text or "").lower().strip()
        if not unquoted_low:
            return False
        if re.search(r"\b(?:p[aá]gina(?:\s+web)?|sitio(?:\s+web)?|enlace|link|url)\b", unquoted_low):
            return True
        m_enter = re.search(r"\b(?:entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|ir\s+a)\s+(.+)", unquoted_low)
        if m_enter:
            tail = m_enter.group(1).strip()
            if not re.match(
                r"^(?:mi\s+|el\s+|la\s+|al\s+|a\s+la\s+)?"
                r"(?:perfil|chrome|google\s+chrome|pesta[ñn]a|ventana|chanchito|cerdito|predeterminado|principal|default)\b",
                tail,
            ):
                return True
        return False

    @staticmethod
    def _extract_document_request(goal_text: str) -> dict[str, Any]:
        clean = (goal_text or "").strip()
        low = clean.lower()

        doc_type = "documento"
        if "monograf" in low:
            doc_type = "monografia"
        elif "artícul" in low or "articul" in low:
            doc_type = "articulo"
        elif "ensayo" in low:
            doc_type = "ensayo"
        elif "informe" in low:
            doc_type = "informe"

        m_path = re.search(r"['\"]([^'\"]+\.(?:docx|pdf|txt|md))['\"]", clean, flags=re.IGNORECASE)
        out_path = m_path.group(1) if m_path else ""

        formats: list[str] = []
        if re.search(r"\b(?:word|docx|\.docx)\b", low):
            formats.append("docx")
        if re.search(r"\b(?:pdf|\.pdf)\b", low):
            formats.append("pdf")
        if re.search(r"\b(?:txt|texto plano|\.txt)\b", low):
            formats.append("txt")
        if re.search(r"\b(?:markdown|\.md)\b", low):
            formats.append("md")
        if out_path:
            ext = Path(out_path).suffix.lower().lstrip(".")
            if ext in ("docx", "pdf", "txt", "md") and ext not in formats:
                formats.insert(0, ext)
        if not formats:
            formats = ["docx"]

        citation_style = "auto"
        for st in ("ieee", "vancouver", "chicago", "apa"):
            if re.search(rf"\b{st}\b", low):
                citation_style = st
                break

        open_after = bool(
            re.search(
                r"\b(?:[aá]brelo|[aá]brela|abrirlo|abrirla|mu[eé]stralo|mu[eé]strala)\b",
                low,
            )
            or re.search(r"\by\s+(?:abre|abrir|muestra|mostrar)\b", low)
        )

        topic = re.sub(r"['\"][^'\"]+\.(?:docx|pdf|txt|md)['\"]", " ", clean, flags=re.IGNORECASE)
        topic = re.sub(
            r"^(?:por\s+favor\s+)?(?:(?:nova|jarvis)[,\s]+)?(?:escribe|escribir|genera|generar|crea|crear|haz|hacer|redacta|redactar|elabora|elaborar)\s+",
            "",
            topic.strip(),
            flags=re.IGNORECASE,
        )
        topic = re.sub(
            r"^(?:una?|el|la|este|un)?\s*(?:monograf[ií]a|art[ií]culo(?:\s+cient[ií]fico)?|ensayo(?:\s+acad[eé]mico)?|informe|documento|texto)\s*(?:sobre|de|acerca\s+de|acerca)?\s*",
            "",
            topic.strip(),
            flags=re.IGNORECASE,
        )
        topic = re.sub(
            r"\b(?:en\s+(?:formato\s+)?(?:word|docx|pdf|txt|texto\s+plano|markdown)|y\s+(?:[aá]brelo|[aá]brela|abre\s+ese\s+archivo|abrirlo|abrirla|en\s+word|en\s+pdf|en\s+txt))\b",
            " ",
            topic,
            flags=re.IGNORECASE,
        )
        topic = re.sub(
            r"\b(?:con\s+citas?(?:\s+(?:reales?|apa(?:\s*7)?|ieee|vancouver|chicago))?|(?:bajo|seg[uú]n)\s+(?:las?\s+)?(?:normas?|reglas?|estilo)\s+(?:apa(?:\s*7)?|ieee|vancouver|chicago|aprendidas?)|siguiendo\s+las\s+reglas(?:\s+aprendidas)?)\b",
            " ",
            topic,
            flags=re.IGNORECASE,
        )
        topic = re.sub(r"\s+", " ", topic).strip(" .,:;\"'-")
        if len(topic) < 3:
            topic = re.sub(r"\s+", " ", clean).strip(" .,:;\"'")

        return {
            "topic": topic or "Tema de investigación",
            "doc_type": doc_type,
            "formats": formats,
            "citation_style": citation_style,
            "output_path": out_path,
            "open_after": open_after,
        }

    @staticmethod
    def _extract_chrome_profile_hint(text: str) -> str:
        low = (text or "").lower()
        email_m = re.search(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+", text or "")
        if email_m:
            return email_m.group(0)
        if "chanchito" in low:
            return "chanchito"
        if "cerdito" in low:
            return "cerdito"
        if any(k in low for k in ("predeterminado", "principal", "default")):
            return "Default"
        return ""

    @staticmethod
    def _merge_browser_cascade(all_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Merges bare Chrome+profile opener steps directly into requested website opener steps."""
        bare_ids: set[str] = set()
        bare_deps: dict[str, list[str]] = {}
        has_specific_site = False
        shared_profile = ""

        for st in all_steps:
            if st.get("tool_name") != "open_browser_url":
                continue
            args = st.get("arguments") or {}
            prof = str(args.get("profile_hint") or "").strip()
            if prof and not shared_profile:
                shared_profile = prof
            url = str(args.get("url") or "").strip().lower()
            if url in ("", "https://www.google.com", "https://www.google.com/"):
                sid = str(st.get("step_id") or "")
                bare_ids.add(sid)
                bare_deps[sid] = list(st.get("depends_on") or [])
            else:
                has_specific_site = True

        if not (has_specific_site and bare_ids):
            return all_steps

        merged: list[dict[str, Any]] = []
        for st in all_steps:
            sid = str(st.get("step_id") or "")
            if sid in bare_ids:
                continue
            sc = dict(st)
            if sc.get("tool_name") == "open_browser_url":
                args_copy = dict(sc.get("arguments") or {})
                if shared_profile and not str(args_copy.get("profile_hint") or "").strip():
                    args_copy["profile_hint"] = shared_profile
                    sc["title"] = f"Abrir Chrome ({shared_profile}) en {args_copy.get('url')}"
                sc["arguments"] = args_copy
            deps_out: list[str] = []
            for dep in sc.get("depends_on") or []:
                if dep in bare_ids:
                    deps_out.extend(d for d in bare_deps.get(dep, []) if d not in bare_ids)
                else:
                    deps_out.append(dep)
            sc["depends_on"] = list(dict.fromkeys(deps_out))
            merged.append(sc)
        return merged

    def _split_compound_clauses(self, goal_text: str) -> list[tuple[str, bool]]:
        """Splits multi-clause commands outside quotes into `(clause, depends_on_prev)` pairs."""
        clean = (goal_text or "").strip()
        folded_head = _NON_SPLIT_HEAD_RE.sub("", fold_accents(clean)).strip()
        if any(folded_head.startswith(p) for p in self._NON_SPLIT_PREFIXES):
            return [(clean, False)] if clean else []
        if clean and ";" not in clean:
            f_clean = fold_accents(clean.lower())
            if (
                _RESEARCH_EXPLICIT_HOWTO_ACT_RE.search(f_clean)
                or _FIND_ON_SCREEN_RE.search(f_clean)
                or has_desktop_app_operation_intent(clean)
            ):
                return [(clean, False)]

        # Collect quoted spans so connectors inside literals are never split
        quote_spans = [(m.start(), m.end()) for m in _QUOTE_SPAN_RE.finditer(clean)] if ("'" in clean or '"' in clean) else []

        def _in_quotes(pos: int) -> bool:
            return any(qs <= pos < qe for qs, qe in quote_spans)

        parts: list[tuple[str, bool]] = []
        last_idx = 0
        next_is_seq = False
        for m in self._COMPOUND_CONNECTOR_RE.finditer(clean):
            if _in_quotes(m.start()):
                continue
            chunk = clean[last_idx : m.start()].strip(" ,;")
            if chunk:
                parts.append((chunk, next_is_seq))
            conn = clean[m.start() : m.end()].strip()
            next_is_seq = bool(self._SEQUENTIAL_RE.match(conn))
            last_idx = m.end()
        tail = clean[last_idx:].strip(" ,;")
        if tail:
            parts.append((tail, next_is_seq))
        if len(parts) > 1:
            merged_parts: list[tuple[str, bool]] = []
            for chunk, is_seq in parts:
                stripped_chunk, neg_cats = _strip_negated_action_clauses(chunk)
                if merged_parts and neg_cats and not stripped_chunk.strip(" .,:;!?¿¡"):
                    prev_chunk, prev_seq = merged_parts[-1]
                    merged_parts[-1] = (f"{prev_chunk}, {chunk}", prev_seq)
                else:
                    merged_parts.append((chunk, is_seq))
            parts = merged_parts
        return parts[:6] if parts else ([(clean, False)] if clean else [])

    @staticmethod
    def _merge_browser_and_visual_cascade(
        all_steps: list[dict[str, Any]],
        full_goal: str = "",
    ) -> list[dict[str, Any]]:
        """Collapses an `open_browser_url` followed by a web `operate_screen_and_web(action='run')` into one single step."""
        if len(all_steps) < 2:
            return all_steps
        dropped_ids: set[str] = set()
        merged_out: list[dict[str, Any]] = []
        idx = 0
        while idx < len(all_steps):
            st = all_steps[idx]
            if (
                idx + 1 < len(all_steps)
                and st.get("tool_name") == "open_browser_url"
                and all_steps[idx + 1].get("tool_name") == "operate_screen_and_web"
            ):
                nxt = all_steps[idx + 1]
                nxt_args = dict(nxt.get("arguments") or {})
                nxt_action = str(nxt_args.get("action") or "run").strip().lower()
                nxt_target_app = str(nxt_args.get("target_app") or "").strip()
                open_args = st.get("arguments") or {}
                open_urls_batch = open_args.get("urls") or []
                is_single_url_open = not isinstance(open_urls_batch, list) or len(open_urls_batch) <= 1
                is_web_operate = nxt_action == "run" and nxt_target_app.lower() in ("", "chrome", "google chrome")
                if is_web_operate and is_single_url_open:
                    open_id = str(st.get("step_id") or "")
                    open_url = str(open_args.get("url") or "").strip()
                    open_prof = str(open_args.get("profile_hint") or "").strip()
                    nxt_start_url = str(nxt_args.get("start_url") or "").strip()
                    is_bare_google = open_url.lower() in (
                        "",
                        "https://www.google.com",
                        "https://www.google.com/",
                    )
                    open_host, open_path = LocalHeuristicPlannerProvider._url_dedupe_key(open_url)
                    nxt_host, nxt_path = LocalHeuristicPlannerProvider._url_dedupe_key(nxt_start_url)
                    can_collapse = is_bare_google or (not nxt_start_url) or (open_host == nxt_host)
                    if can_collapse:
                        orig_nxt_goal = str(nxt_args.get("goal") or "").strip()
                        nxt_args["action"] = "run"
                        nxt_args["mode"] = "act"
                        nxt_args["speed"] = "turbo"
                        nxt_args["max_steps"] = max(12, int(nxt_args.get("max_steps") or 12))
                        if full_goal.strip():
                            nxt_args["goal"] = full_goal.strip()
                        if not nxt_start_url:
                            if not is_bare_google:
                                upgraded_url = open_url
                                folded_full = fold_accents(full_goal.lower())
                                if full_goal.strip() and (
                                    _VISUAL_MEDIA_PLAY_RE.search(folded_full)
                                    or _MEDIA_FOLLOWUP_PLAY_CLAUSE_RE.search(fold_accents(orig_nxt_goal.lower()))
                                ):
                                    plat_url = _build_platform_media_url(full_goal)
                                    if plat_url:
                                        plat_host, _ = LocalHeuristicPlannerProvider._url_dedupe_key(plat_url)
                                        if plat_host == open_host or not open_path:
                                            upgraded_url = plat_url
                                elif full_goal.strip():
                                    sup_url = resolve_support_portal_url(full_goal)
                                    if sup_url:
                                        sup_host, _ = LocalHeuristicPlannerProvider._url_dedupe_key(sup_url)
                                        if sup_host == open_host or not open_path:
                                            upgraded_url = sup_url
                                nxt_args["start_url"] = upgraded_url
                                nxt_args.pop("focus_browser", None)
                                nxt_args.pop("browser_title_hint", None)
                            else:
                                nxt_args["focus_browser"] = True
                        elif not is_bare_google and open_host == nxt_host and len(open_path) > len(nxt_path):
                            nxt_args["start_url"] = open_url
                        if open_prof and not str(nxt_args.get("profile_hint") or "").strip():
                            nxt_args["profile_hint"] = open_prof

                        combined = dict(nxt)
                        combined["arguments"] = nxt_args
                        open_deps = [str(d) for d in (st.get("depends_on") or []) if str(d) != open_id]
                        nxt_deps = [str(d) for d in (nxt.get("depends_on") or []) if str(d) != open_id]
                        combined["depends_on"] = list(dict.fromkeys([*open_deps, *nxt_deps]))
                        dropped_ids.add(open_id)
                        merged_out.append(combined)
                        idx += 2
                        continue
            if (
                idx + 1 < len(all_steps)
                and st.get("tool_name") == "operate_screen_and_web"
                and all_steps[idx + 1].get("tool_name") == "operate_screen_and_web"
            ):
                st_args = dict(st.get("arguments") or {})
                nxt = all_steps[idx + 1]
                nxt_args = dict(nxt.get("arguments") or {})
                st_act = str(st_args.get("action") or "run").strip().lower()
                nxt_act = str(nxt_args.get("action") or "run").strip().lower()
                st_app = str(st_args.get("target_app") or "").strip().lower()
                nxt_app = str(nxt_args.get("target_app") or "").strip().lower()
                if st_act == "run" and nxt_act == "run" and st_app in ("", "chrome", "google chrome") and nxt_app in ("", "chrome", "google chrome"):
                    st_url = str(st_args.get("start_url") or "").strip()
                    nxt_url = str(nxt_args.get("start_url") or "").strip()
                    st_host, _ = LocalHeuristicPlannerProvider._url_dedupe_key(st_url) if st_url else ("", "")
                    nxt_host, _ = LocalHeuristicPlannerProvider._url_dedupe_key(nxt_url) if nxt_url else ("", "")
                    if (not st_url) or (not nxt_url) or (st_host == nxt_host):
                        merged_args = dict(st_args)
                        merged_args["action"] = "run"
                        merged_args["mode"] = "act"
                        merged_args["speed"] = "turbo"
                        merged_args["max_steps"] = max(12, int(st_args.get("max_steps") or 12), int(nxt_args.get("max_steps") or 12))
                        if full_goal.strip():
                            merged_args["goal"] = full_goal.strip()
                        chosen_url = st_url or nxt_url
                        if full_goal.strip():
                            sup_u = resolve_support_portal_url(full_goal)
                            if sup_u and (not chosen_url or LocalHeuristicPlannerProvider._url_dedupe_key(sup_u)[0] == LocalHeuristicPlannerProvider._url_dedupe_key(chosen_url)[0]):
                                chosen_url = sup_u
                        if chosen_url:
                            merged_args["start_url"] = chosen_url
                            merged_args.pop("focus_browser", None)
                        else:
                            merged_args["focus_browser"] = True
                        if nxt_args.get("profile_hint") and not merged_args.get("profile_hint"):
                            merged_args["profile_hint"] = nxt_args["profile_hint"]
                        drop_id = str(nxt.get("step_id") or "")
                        combined = dict(st)
                        combined["arguments"] = merged_args
                        st_deps = [str(d) for d in (st.get("depends_on") or []) if str(d) != drop_id]
                        nxt_deps = [str(d) for d in (nxt.get("depends_on") or []) if str(d) != str(st.get("step_id") or "")]
                        combined["depends_on"] = list(dict.fromkeys([*st_deps, *nxt_deps]))
                        if drop_id:
                            dropped_ids.add(drop_id)
                        merged_out.append(combined)
                        idx += 2
                        continue
            merged_out.append(dict(st))
            idx += 1

        if dropped_ids:
            for sc in merged_out:
                if sc.get("depends_on"):
                    sc["depends_on"] = [d for d in sc["depends_on"] if d not in dropped_ids]
        return merged_out

    def _plan_clauses(self, goal_text: str) -> tuple[list[dict[str, Any]], bool]:
        if is_pure_consultation_request(goal_text):
            return [], True
        guidance = parse_screen_guidance_request(goal_text)
        if guidance and guidance.get("preferred_shape") == "note":
            # Keep conjunctions inside a note out of the desktop command splitter.
            return self._plan_screen_guidance(self._build_clause_context(goal_text)) or [], True
        clauses = self._split_compound_clauses(goal_text)
        if len(clauses) <= 1:
            single_steps = _filter_negated_steps(goal_text, self._plan_single_clause(goal_text, step_prefix="s"))
            return single_steps, True

        all_steps: list[dict[str, Any]] = []
        last_step_ids: list[str] = []
        complete = True
        for idx, (clause, is_seq) in enumerate(clauses, start=1):
            c_steps = self._plan_single_clause(clause, step_prefix="s")
            if (
                not c_steps
                and all_steps
                and all_steps[-1].get("tool_name") == "open_browser_url"
                and _MEDIA_FOLLOWUP_PLAY_CLAUSE_RE.search(fold_accents(clause.lower()))
                and _build_platform_media_url(goal_text) is not None
            ):
                c_steps = [{
                    "step_id": "s1",
                    "title": "Reproducir contenido multimedia con cursor visual",
                    "tool_name": "operate_screen_and_web",
                    "arguments": {
                        "action": "run",
                        "mode": "act",
                        "speed": "turbo",
                        "max_steps": 12,
                        "goal": clause,
                    },
                    "expected_outcome": "Contenido multimedia localizado y reproduciéndose en la plataforma",
                    "idempotent": False,
                }]
            if not c_steps:
                complete = False
                continue
            remapped: list[dict[str, Any]] = []
            for st in c_steps:
                sc = dict(st)
                orig_id = str(sc.get("step_id") or "s1")
                sc["step_id"] = f"c{idx}_{orig_id}"
                orig_deps = [f"c{idx}_{d}" for d in (sc.get("depends_on") or [])]
                if is_seq and last_step_ids and not orig_deps:
                    orig_deps = [last_step_ids[-1]]
                sc["depends_on"] = orig_deps
                remapped.append(sc)
            all_steps.extend(remapped)
            last_step_ids = [s["step_id"] for s in remapped]
        merged = self._merge_browser_cascade(all_steps)
        merged = self._merge_browser_and_visual_cascade(merged, full_goal=goal_text)
        merged = _filter_negated_steps(goal_text, merged)
        return merged, complete and len(merged) > 0

    def try_fast_plan(self, goal_text: str, registry: Any) -> list[dict[str, Any]] | None:
        """Returns deterministic DAG steps in <1 ms when all clauses resolve cleanly against registered tools."""
        steps, complete = self._plan_clauses(goal_text)
        if not complete or not steps:
            return None
        for st in steps:
            tname = st.get("tool_name")
            if tname and registry.get_spec(str(tname)) is None:
                return None
        return steps

    @classmethod
    def _build_clause_context(cls, goal_text: str, *, step_prefix: str = "s") -> _ClauseContext:
        # Strip negated action clauses (outside quotes) and quoted literals before keyword matching
        clean_goal_text, neg_cats = _strip_negated_action_clauses_cached(goal_text)
        unquoted_raw = (
            _QUOTE_SPAN_RE.sub(" ", clean_goal_text)
            if ("'" in clean_goal_text or '"' in clean_goal_text)
            else clean_goal_text
        )
        unquoted_low = unquoted_raw.lower()
        non_url_low = _URL_STRIP_RE.sub(" ", unquoted_low) if ("://" in unquoted_low or "www." in unquoted_low) else unquoted_low
        if "." in non_url_low:
            non_url_low = cls._BARE_DOMAIN_RE.sub(" ", non_url_low)
        folded_unq = fold_accents(unquoted_low)
        folded_non = folded_unq if non_url_low == unquoted_low else fold_accents(non_url_low)
        return _ClauseContext(
            goal_text=goal_text,
            unquoted_raw=unquoted_raw,
            unquoted_low=unquoted_low,
            non_url_low=non_url_low,
            folded_unquoted=folded_unq,
            folded_non_url=folded_non,
            step_prefix=step_prefix,
            clean_goal_text=clean_goal_text,
            negated_categories=neg_cats,
        )

    @staticmethod
    def _extract_market_symbol(
        text: str,
        *,
        default: str = "BTC-USD",
        candidates: tuple[str, ...] = _MARKET_SYMBOLS,
    ) -> str:
        cached = _MARKET_SYMBOL_RE_CACHE.get(candidates)
        if cached is not None:
            pat, mapping = cached
            m = pat.search(text)
            return mapping[m.group(1)] if m else default
        for token in candidates:
            if re.search(rf"\b{re.escape(token.lower())}\b", text):
                return token
        return default

    def _plan_social_and_active_tab(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(
            k in f_unq
            for k in ("nota de voz", "mensaje de voz", "mensaje de audio", "audio por whatsapp", "audio en whatsapp", "audio a ")
        ) and any(k in f_unq for k in ("whatsapp", "voz", "audio")):
            m_txt = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            m_diciendo = re.search(r"\b(?:diciendo|mensaje|texto)\s*:?\s*(.+)$", goal_text, flags=re.IGNORECASE)
            if m_txt:
                msg_txt = m_txt.group(1)
            elif m_diciendo:
                msg_txt = m_diciendo.group(1).strip()
            else:
                msg_txt = re.sub(
                    r".*?\b(nota de voz|mensaje de voz|mensaje de audio|audio)\b\s*(?:por whatsapp|en whatsapp|a\s+\S+)?\s*",
                    "",
                    goal_text,
                    flags=re.IGNORECASE,
                ).strip()
            m_rec = re.search(
                r"\ba\s+([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,32}?)(?=\s+(?:diciendo|por|en|el mensaje|['\"])|$)",
                goal_text,
                flags=re.IGNORECASE,
            )
            recipient = m_rec.group(1).strip() if m_rec else ""
            if recipient.lower() in ("whatsapp", "audio", "voz"):
                recipient = ""
            return [{
                "step_id": f"{p}1",
                "title": "Sintetizar y enviar nota de voz por WhatsApp",
                "tool_name": "send_whatsapp_voice_note",
                "arguments": {
                    "recipient": recipient,
                    "message": msg_txt or "Hola",
                    "send": True,
                },
                "expected_outcome": "Nota de voz sintetizada y enviada en WhatsApp Web",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("en que pestana", "que pestana")):
            return [{
                "step_id": f"{p}1",
                "title": "Consultar al instante la pestaña o ventana activa",
                "tool_name": "get_instant_active_tab",
                "arguments": {},
                "expected_outcome": "Nombre exacto de la pestaña y aplicación en foco",
                "idempotent": True,
            }]

        if (
            any(k in f_unq for k in (*_SOCIAL_PLATFORMS, "red social", "redes sociales"))
            and bool(_SOCIAL_VERB_RE.search(f_unq))
            and not (bool(_VISUAL_MEDIA_PLAY_RE.search(f_unq)) and not bool(_SOCIAL_EXPLICIT_MSG_RE.search(f_unq)))
        ):
            plat = next((cand for cand in _SOCIAL_PLATFORMS if cand in f_unq), "active")
            m_txt = _QUOTED_CAPTURE_RE.search(goal_text)
            m_diciendo = re.search(r"\b(?:diciendo|mensaje|texto)\s*:?\s*(.+)$", goal_text, flags=re.IGNORECASE)
            if m_txt:
                msg_txt = m_txt.group(1)
            elif m_diciendo:
                msg_txt = m_diciendo.group(1).strip()
            else:
                msg_txt = re.sub(
                    r".*?\b(escribe\w*|dile\w*|manda\w*|env[ií]a\w*|pon|ponle)\b\s*",
                    "",
                    goal_text,
                    flags=re.IGNORECASE,
                ).strip()
            m_rec = re.search(
                r"\ba\s+([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,32}?)(?=\s+(?:diciendo|por|en|el mensaje|['\"])|$)",
                goal_text,
                flags=re.IGNORECASE,
            )
            recipient = m_rec.group(1).strip() if m_rec else ""
            if recipient.lower() in _SOCIAL_PLATFORMS:
                recipient = ""
            return [{
                "step_id": f"{p}1",
                "title": f"Escribir/enviar mensaje en {plat} usando Chrome propio",
                "tool_name": "send_social_message",
                "arguments": {
                    "platform": plat,
                    "recipient": recipient,
                    "message": msg_txt or "Hola",
                    "send": bool(_SOCIAL_SEND_RE.search(f_unq)),
                },
                "expected_outcome": "Mensaje escrito/enviado en la red social solicitada",
                "idempotent": False,
            }]

        return None

    def _plan_hermes_and_subagents(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(k in f_unq for k in ("crea una skill", "crea skill", "mejora la skill", "parcha la skill", "actualiza la skill")):
            _, raw_body = parse_learning_instruction(goal_text)
            clean_body = re.sub(
                r"^(?:crea\s+una?\s+skill|mejora\s+la\s+skill|parcha\s+la\s+skill|actualiza\s+la\s+skill)\s*(?:de|sobre|para)?\s*",
                "",
                goal_text,
                flags=re.IGNORECASE,
            ).strip() or raw_body
            if ":" in clean_body:
                s_name, s_inst = clean_body.split(":", 1)
            else:
                words = clean_body.split()
                s_name = " ".join(words[:4]) or "skill-personalizada"
                s_inst = clean_body
            act = "patch" if any(w in f_unq for w in ("mejora", "parcha", "actualiza")) else "create"
            return [{
                "step_id": f"{p}1",
                "title": f"{'Refinar' if act == 'patch' else 'Crear'} skill Hermes ({s_name.strip()[:36]})",
                "tool_name": "skill_manage",
                "arguments": {
                    "action": act,
                    "name": s_name.strip(),
                    "description": f"Habilidad Hermes para {s_name.strip()}",
                    "instructions": s_inst.strip() or clean_body,
                    "category": "procedimiento",
                },
                "expected_outcome": "Archivo SKILL.md guardado e indexado en RAG",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("lista skills", "que skills", "mis habilidades", "habilidades aprendidas")):
            return [{
                "step_id": f"{p}1",
                "title": "Listar índice ligero de skills Hermes",
                "tool_name": "skill_manage",
                "arguments": {"action": "list"},
                "expected_outcome": "Catálogo de habilidades disponibles",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("ver skill", "muestra skill", "abre skill")):
            s_name = re.sub(r".*?\b(?:ver|muestra|abre)\s+skill\b\s*", "", goal_text, flags=re.IGNORECASE).strip()
            return [{
                "step_id": f"{p}1",
                "title": f"Cargar skill Hermes bajo demanda ({s_name or 'ultima'})",
                "tool_name": "skill_view",
                "arguments": {"name": s_name or "workflow"},
                "expected_outcome": "Manual SKILL.md completo cargado",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "busca en sesiones",
                "sesiones pasadas",
                "que hicimos",
                "de que estabamos hablando",
                "de que hablamos",
                "que hablamos",
                "que platicamos",
                "hablamos hace un rato",
                "platicamos hace un rato",
            )
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Buscar historial cross-session Hermes",
                "tool_name": "session_search",
                "arguments": {"query": goal_text, "limit": 8},
                "expected_outcome": "Misiones previas, recuerdos y skills coincidentes",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("perfil de usuario", "mi perfil")) and not any(
            w in f_unq
            for w in ("chrome", "meet", "zoom", "teams", "jitsi", "webex", "whereby", "chanchito", "llamada", "reunion")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Consultar modelo evolutivo de perfil de usuario",
                "tool_name": "user_profile_model",
                "arguments": {"action": "view"},
                "expected_outcome": "Preferencias y hábitos del usuario",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("delega a", "delega al", "subagente")):
            role, tool_name, tool_args = "memory", "session_search", {"query": goal_text}
            if "critic" in f_unq or "alucinac" in f_unq:
                role, tool_name, tool_args = "critic", "neuro_symbolic_reason_and_verify", {"mode": "audit_hallucination", "candidate_text": goal_text}
            elif "cientif" in f_unq or "experimento" in f_unq or "scientific" in f_unq:
                role, tool_name, tool_args = "scientific", "run_scientific_experiment_cycle", {"problem": goal_text}
            elif "financ" in f_unq or "fraude" in f_unq:
                role, tool_name, tool_args = "finance", "evaluate_financial_scenario", {"capital_usd": 10000.0}
            elif "conocim" in f_unq or "graphrag" in f_unq or "knowledge" in f_unq:
                role, tool_name, tool_args = "knowledge", "manage_memory_lifecycle", {"action": "graph_query", "query": goal_text}
            elif "aprend" in f_unq or "learning" in f_unq:
                role, tool_name, tool_args = "learning", "adapt_from_feedback_and_rl", {"action": "recommend_strategy", "domain": "general"}
            elif "quant" in f_unq or "cvar" in f_unq or "hurst" in f_unq:
                role, tool_name, tool_args = "quant", "forecast_market_regime_and_risk", {"symbol": "BTC"}
            elif "datos" in f_unq or "data_science" in f_unq:
                role, tool_name, tool_args = "data_science", "list_directory", {"path": "."}
            elif "investig" in f_unq or "research" in f_unq or "cient" in f_unq:
                role, tool_name, tool_args = "research", "synthesize_scientific_research", {"query_or_topic": goal_text}
            elif "trading" in f_unq:
                role, tool_name, tool_args = "trading", "scan_market_opportunities", {"capital_usd": 10000.0}
            elif "vision" in f_unq or "pantalla" in f_unq or "pestana" in f_unq:
                role, tool_name, tool_args = "vision", "get_instant_active_tab", {}
            elif any(k in f_unq for k in ("google flow", "director de cine", "directora de cine", "pelicula", "cortometraje", "transiciones")):
                if any(w in f_unq for w in ("repara", "corrige", "arregla")) and ("continuidad" in f_unq or "transiciones" in f_unq):
                    role, tool_name, tool_args = "google_flow_director", "google_flow_project_control", {"action": "repair_continuity"}
                elif "audita" in f_unq or "continuidad" in f_unq:
                    role, tool_name, tool_args = "google_flow_director", "google_flow_project_control", {"action": "audit_continuity"}
                else:
                    role, tool_name, tool_args = (
                        "google_flow_director",
                        "produce_cinema_film_google_flow",
                        {**parse_cinema_request_params(goal_text), "mode": "plan_only"},
                    )
            elif "browser" in f_unq or "chrome" in f_unq:
                role, tool_name, tool_args = "browser", "get_chrome_profiles", {}
            elif "coding" in f_unq or "codigo" in f_unq:
                role, tool_name, tool_args = "coding", "list_directory", {"path": "."}
            return [{
                "step_id": f"{p}1",
                "title": f"Delegar subtarea a especialista ({role})",
                "tool_name": "delegate_subagent_task",
                "arguments": {"role": role, "tool_name": tool_name, "arguments": tool_args},
                "expected_outcome": "Subtarea ejecutada dentro del perímetro del especialista",
                "idempotent": True,
            }]

        return None

    def _plan_cognitive_and_self_improvement(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        f_non = ctx.folded_non_url
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(
            k in f_unq
            for k in ("evalua tu nivel cognitivo", "benchmark cognitivo", "nivel de inteligencia", "madurez cognitiva")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Evaluar madurez cognitiva multi-eje (ARC/GPQA/MMLU/Safety)",
                "tool_name": "evaluate_cognitive_maturity",
                "arguments": {},
                "expected_outcome": "Puntuación por benchmark y nivel L01-L07 medidos",
                "idempotent": True,
            }]

        if any(
            k in f_non
            for k in (
                "audita tu codigo",
                "automejora supervisada",
                "automejoramiento supervisado",
                "aprendizaje continuo",
                "automejorate",
                "ciclo de automejora",
                "compara modelos",
                "aprueba la mejora",
                "aplica la mejora",
                "autoriza la mejora",
                "autorizo la mejora",
                "rechaza la mejora",
                "cancela la mejora",
                "revierte la mejora",
                "rollback de mejora",
                "propuestas de mejora",
                "mejoras pendientes",
            )
        ):
            m_pid = re.search(r"\b(si_[a-f0-9]{6,12})\b", f_unq)
            pid_arg = m_pid.group(1) if m_pid else ""
            if any(k in f_non for k in ("aprueba la mejora", "aplica la mejora", "autoriza la mejora", "autorizo la mejora")):
                si_act = "apply_upgrade"
                si_args: dict[str, Any] = {"action": "apply_upgrade", "proposal_id": pid_arg, "approved": True}
            elif any(k in f_non for k in ("rechaza la mejora", "cancela la mejora")):
                si_act = "reject_upgrade"
                si_args = {"action": "reject_upgrade", "proposal_id": pid_arg}
            elif any(k in f_non for k in ("revierte la mejora", "rollback de mejora")):
                si_act = "rollback_upgrade"
                si_args = {"action": "rollback_upgrade", "proposal_id": pid_arg}
            elif any(k in f_non for k in ("propuestas de mejora", "mejoras pendientes")):
                si_act = "list_proposals"
                si_args = {"action": "list_proposals"}
            elif "compara modelos" in f_non:
                si_act = "compare_models"
                si_args = {"action": "compare_models"}
            elif any(
                k in f_non
                for k in ("aprendizaje continuo", "automejorate", "automejoramiento supervisado", "ciclo de automejora")
            ):
                si_act = "run_learning_and_improve_cycle"
                si_args = {"action": "run_learning_and_improve_cycle"}
            else:
                si_act = "audit_codebase"
                si_args = {"action": "audit_codebase"}
            return [{
                "step_id": f"{p}1",
                "title": f"Automejora supervisada ({si_act})",
                "tool_name": "supervised_self_improve",
                "arguments": si_args,
                "expected_outcome": "Aprendizaje continuo o parche supervisado con permiso humano y seguridad inmutable",
                "idempotent": si_act in ("audit_codebase", "compare_models", "list_proposals"),
            }]

        if any(k in f_unq for k in ("graphrag", "consolida memoria", "corrige memoria", "poda memoria", "memoria prospectiva")):
            m_act = (
                "consolidate"
                if "consolida" in f_unq
                else ("prune_stale" if "poda" in f_unq else ("prospective_status" if "prospectiva" in f_unq else "graph_query"))
            )
            return [{
                "step_id": f"{p}1",
                "title": f"Gestionar ciclo avanzado de memoria ({m_act})",
                "tool_name": "manage_memory_lifecycle",
                "arguments": {"action": m_act, "query": goal_text},
                "expected_outcome": "Memoria GraphRAG / ciclo vital ejecutado",
                "idempotent": m_act in ("graph_query", "prospective_status"),
            }]

        if any(k in f_unq for k in ("experimento cientifico", "prueba hipotesis")):
            return [{
                "step_id": f"{p}1",
                "title": "Ejecutar método científico reproducible (10 pasos)",
                "tool_name": "run_scientific_experiment_cycle",
                "arguments": {"problem": goal_text},
                "expected_outcome": "Hipótesis H0/H1 contrastada con t-Welch, p-valor y Cohen d",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("teorema de bayes", "bayesiano", "audita alucinaciones", "verifica alucinaciones")):
            ns_mode = "audit_hallucination" if "alucinac" in f_unq else "bayes"
            return [{
                "step_id": f"{p}1",
                "title": f"Motor neuro-simbólico ({ns_mode})",
                "tool_name": "neuro_symbolic_reason_and_verify",
                "arguments": {"mode": ns_mode, "candidate_text": goal_text, "question": goal_text},
                "expected_outcome": "Cálculo exacto bayesiano o auditoría de grounding",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("mejor estrategia rl", "detecta brechas activas", "que necesitas aprender")):
            rl_act = "detect_knowledge_gaps" if ("brechas" in f_unq or "necesitas aprender" in f_unq) else "recommend_strategy"
            return [{
                "step_id": f"{p}1",
                "title": f"Aprendizaje adaptativo UCB1 ({rl_act})",
                "tool_name": "adapt_from_feedback_and_rl",
                "arguments": {"action": rl_act, "domain": "general"},
                "expected_outcome": "Recomendación RL o preguntas de aprendizaje activo",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("analiza sentimiento", "detecta fraude benford")):
            bi_mode = "sentiment" if "sentimiento" in f_unq else "fraud_detection"
            return [{
                "step_id": f"{p}1",
                "title": f"Inteligencia comercial/fraude ({bi_mode})",
                "tool_name": "run_business_and_fraud_intel",
                "arguments": {"mode": bi_mode, "texts": [goal_text] if bi_mode == "sentiment" else []},
                "expected_outcome": "Métrica comercial o de riesgo calculada",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in ("autoaprendizaje profundo", "auto aprendizaje profundo", "autoaprendizaje:", "modelo causal:", "aprende profundamente")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Ejecutar autoaprendizaje causal profundo",
                "tool_name": "deep_self_learn",
                "arguments": {"topic": goal_text[:56], "experience_or_text": goal_text, "domain": "general"},
                "expected_outcome": "Grafo causal mundial y memoria RAG actualizados",
                "idempotent": False,
            }]

        if any(
            k in f_unq
            for k in ("razona a fondo", "razonamiento profundo", "efectos de segundo orden", "escenario contrafactual", "comprension del mundo")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Razonamiento general causal desde primeros principios",
                "tool_name": "deep_reason_world_model",
                "arguments": {"problem_or_question": goal_text, "domain": "general"},
                "expected_outcome": "Síntesis causal multi-orden y recomendación",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in ("pronostico cuantitativo", "anticipa movimientos", "anticipa el precio", "cvar", "hurst")
        ):
            sym = self._extract_market_symbol(f_non, default="BTC-USD", candidates=_MARKET_SYMBOLS)
            return [{
                "step_id": f"{p}1",
                "title": f"Pronóstico cuantitativo CVaR/Hurst ({sym})",
                "tool_name": "forecast_market_regime_and_risk",
                "arguments": {"symbol": sym, "horizon_days": 21},
                "expected_outcome": "Escenarios, riesgo de cola CVaR y plan Half-Kelly calculados",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("analiza el dataset", "analiza datos complejos", "grandes volumenes", "anomalias en")):
            m_ds = re.search(r"['\"]([^'\"]+\.(?:csv|tsv|jsonl|json|db|sqlite))['\"]", goal_text, flags=re.IGNORECASE)
            if m_ds:
                return [{
                    "step_id": f"{p}1",
                    "title": "Analizar dataset complejo con NumPy vectorizado",
                    "tool_name": "analyze_complex_dataset",
                    "arguments": {"file_path": m_ds.group(1)},
                    "expected_outcome": "Perfil estadístico, anomalías MAD/IQR y drivers calculados",
                    "idempotent": True,
                }]

        if any(
            k in f_unq
            for k in ("investigacion academica", "texto cientifico", "textos cientificos", "sintetiza estudios", "literatura cientifica", "arxiv")
        ):
            m_docs = re.findall(r"['\"]([^'\"]+\.(?:md|txt|tex|pdf|json|csv))['\"]", goal_text, flags=re.IGNORECASE)
            return [{
                "step_id": f"{p}1",
                "title": "Sintetizar literatura e investigación científica",
                "tool_name": "synthesize_scientific_research",
                "arguments": {"query_or_topic": goal_text, "local_paths": m_docs, "include_online": True, "save_to_rag": True},
                "expected_outcome": "Hallazgos, ecuaciones, tendencias y bibliografía [n]",
                "idempotent": False,
            }]

        if any(
            k in f_unq
            for k in ("resuelve y automatiza", "automatiza el flujo complejo", "integra sistemas avanzados", "disena arquitectura para")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Resolver problema complejo y automatizar flujo",
                "tool_name": "solve_and_automate_complex_workflow",
                "arguments": {"goal": goal_text, "crystallize_skill": True},
                "expected_outcome": "Arquitectura, mitigación de fallos y flujo automatizado",
                "idempotent": False,
            }]

        return None

    def _plan_evolution_and_learning(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(
            k in f_unq
            for k in ("que habilidades te has implementado", "lista habilidades evolucionadas", "habilidades autoevolucionadas")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Listar habilidades cognitivas autoevolucionadas",
                "tool_name": "evolve_new_capability",
                "arguments": {"action": "list"},
                "expected_outcome": "Catálogo verificado de módulos autoevolucionados",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "autoevoluciona",
                "auto-evoluciona",
                "autoprogramate",
                "busca una habilidad que te guste",
                "implementate una habilidad",
                "crea una nueva habilidad para ti",
                "evoluciona tus habilidades",
                "mejora tu razonamiento en",
                "mejora tu razonamiento sobre",
            )
        ):
            m_sobre = re.search(r"\b(?:en|sobre|de)\s+([^\.,;!?]{3,70})", goal_text, flags=re.IGNORECASE)
            raw_goal = m_sobre.group(1).strip() if m_sobre else ""
            if raw_goal.lower() in ("cualquier tema", "razonamiento", "general"):
                raw_goal = ""
            return [{
                "step_id": f"{p}1",
                "title": "Auto-evolución y autoprogramación autónoma verificada",
                "tool_name": "evolve_new_capability",
                "arguments": {"action": "evolve", "goal": raw_goal, "use_web": True},
                "expected_outcome": "Nueva habilidad generada, verificada en AST + subproceso aislado y cargada en caliente",
                "idempotent": False,
            }]

        if any(
            k in f_unq
            for k in (
                "aprende cosas nuevas",
                "aprende nuevas cosas",
                "aprende algo que te gust",
                "aprende por tu cuenta",
                "aprende por ti mismo",
                "aprende lo que quieras",
                "navega internet por ti mismo",
                "navega en internet y aprende",
                "investiga por tu cuenta",
                "autoaprendizaje autonomo",
            )
        ):
            m_sobre = re.search(r"\bsobre\s+([^\.,;!?]{3,70})", goal_text, flags=re.IGNORECASE)
            return [{
                "step_id": f"{p}1",
                "title": "Autoaprendizaje autónomo en segundo plano en Internet",
                "tool_name": "autonomous_web_self_learn",
                "arguments": {
                    "topic_hint": m_sobre.group(1).strip() if m_sobre else "",
                    "max_topics": 2,
                    "use_web": True,
                },
                "expected_outcome": "Temas elegidos con autonomía, investigados sin abrir Chrome y guardados en memoria",
                "idempotent": False,
            }]

        if (
            "aprende de la reunion" not in f_unq
            and (
                bool(_LEARN_VERB_RE.search(f_unq))
                or any(k in f_unq for k in ("captura esto", "guarda esta regla", "ten en cuenta que", "recuerda siempre"))
            )
        ):
            topic, knowledge = parse_learning_instruction(goal_text)
            return [{
                "step_id": f"{p}1",
                "title": f"Aprender y captar conocimiento ({topic[:40]})",
                "tool_name": "learn_knowledge",
                "arguments": {"topic": topic, "knowledge": knowledge, "category": "auto"},
                "expected_outcome": "Conocimiento captado en memoria SQLite e índice RAG",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("que has aprendido", "que aprendiste", "que sabes sobre", "consulta lo aprendido")):
            return [{
                "step_id": f"{p}1",
                "title": "Consultar conocimientos aprendidos previamente",
                "tool_name": "recall_learned_knowledge",
                "arguments": {"query": goal_text, "top_k": 6},
                "expected_outcome": "Lecciones y reglas aprendidas recuperadas",
                "idempotent": True,
            }]

        return None

    def _plan_video_meetings(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(
            k in f_unq
            for k in (
                "configura tu cuenta de meet",
                "configura cuenta meet",
                "cuenta aparte en google meet",
                "cuenta aparte de meet",
                "cuenta independiente de meet",
                "tu propia cuenta de google",
                "inicia sesion como jarvis",
            )
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Abrir perfil aislado Chrome de NOVA para su cuenta independiente",
                "tool_name": "setup_agent_meeting_account",
                "arguments": {"url": "https://accounts.google.com"},
                "expected_outcome": "Perfil aislado de Chrome de NOVA listo para login único",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "saluda a los integrantes",
                "saluda en el meet",
                "quienes estan en el meet",
                "interactua con los participantes",
                "aprende de la reunion",
            )
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Interactuar con participantes de Meet y guardar experiencia",
                "tool_name": "interact_with_meeting_participants",
                "arguments": {"say_text": goal_text, "learn_participants": True},
                "expected_outcome": "Lista de integrantes y experiencia registradas en memoria",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("resume la reunion", "resume la llamada", "toma notas de la reunion", "toma notas de la llamada")):
            return [{
                "step_id": f"{p}1",
                "title": "Resumir videollamada en curso y guardar notas",
                "tool_name": "summarize_live_meeting",
                "arguments": {"focus_topic": goal_text, "save_to_memory": True},
                "expected_outcome": "Resumen de reunión capturado y guardado en memoria",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "silencia la llamada",
                "silencia mi microfono en la llamada",
                "activa microfono en la llamada",
                "apaga la camara",
                "apaga mi camara",
                "enciende la camara",
                "levanta la mano",
                "activa subtitulos",
                "sal de la llamada",
                "cuelga la llamada",
            )
        ):
            m_act = "toggle_mic"
            if "camara" in f_unq:
                m_act = "toggle_cam"
            elif "mano" in f_unq:
                m_act = "raise_hand"
            elif "subtitulos" in f_unq:
                m_act = "toggle_captions"
            elif bool(_MEET_SAL_RE.search(f_unq)) or "cuelga" in f_unq:
                m_act = "leave"
            return [{
                "step_id": f"{p}1",
                "title": f"Controlar videollamada activa ({m_act})",
                "tool_name": "control_video_meeting",
                "arguments": {"action": m_act},
                "expected_outcome": f"Control '{m_act}' aplicado en la llamada",
                "idempotent": False,
            }]

        if any(
            k in f_unq
            for k in (
                "unete",
                "entra a la llamada",
                "entra a la reunion",
                "entra al meet",
                "google meet",
                "meet.google.com",
                "zoom.us",
                "teams.microsoft.com",
                "meet.jit.si",
                "webex.com",
                "whereby.com",
            )
        ):
            m_url = re.search(r"https?://[^\s'\"]+", goal_text)
            m_meet = re.search(r"\b[a-z]{3}-?[a-z]{4}-?[a-z]{3}\b", goal_text, flags=re.IGNORECASE)
            m_zoom = re.search(r"\b\d{9,11}\b", goal_text)
            target_meet = (
                m_url.group(0)
                if m_url
                else (m_meet.group(0) if m_meet else (m_zoom.group(0) if m_zoom else ("new" if "nueva" in f_unq or "crear" in f_unq else "")))
            )
            m_email = re.search(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+", goal_text)
            prof_hint = m_email.group(0) if m_email else ("chanchito" if "chanchito" in f_unq else "")
            plat_hint = (
                "zoom"
                if "zoom" in f_unq
                else ("teams" if "teams" in f_unq else ("jitsi" if "jitsi" in f_unq else ("webex" if "webex" in f_unq else ("whereby" if "whereby" in f_unq else "google_meet"))))
            )
            mute_mic = False if ("como participante" in f_unq or not prof_hint) else not any(
                w in f_unq for w in ("con microfono", "micro encendido")
            )
            dis_cam = not any(w in f_unq for w in ("con camara", "camara encendida"))
            return [{
                "step_id": f"{p}1",
                "title": f"Unirse a videollamada ({plat_hint})",
                "tool_name": "join_video_meeting",
                "arguments": {
                    "link_or_code": target_meet,
                    "platform_hint": plat_hint,
                    "profile_hint": prof_hint,
                    "as_participant": bool("como participante" in f_unq or not prof_hint),
                    "participant_name": "NOVA",
                    "mute_mic_on_join": mute_mic,
                    "disable_cam_on_join": dis_cam,
                },
                "expected_outcome": "Antesala configurada e ingreso iniciado en la videollamada",
                "idempotent": False,
            }]

        return None

    @staticmethod
    def _normalize_flow_duration_request(goal_text: str, folded_unquoted: str) -> tuple[str, int | None]:
        """Normalizes natural Spanish video request phrasing and word-based durations ('un minuto' -> '1 minuto')."""
        norm = _GF_NATURAL_LEAD_VERB_RE.sub(r"\1crea ", goal_text)
        explicit_dur: int | None = None
        if not _GF_NUMERIC_MINUTE_RE.search(folded_unquoted):
            if _GF_WORD_MINUTE_HALF_RE.search(folded_unquoted):
                norm = _GF_WORD_MINUTE_HALF_RE.sub("1.5 minutos", norm)
                explicit_dur = 90
            elif _GF_WORD_HALF_MINUTE_RE.search(folded_unquoted):
                norm = _GF_WORD_HALF_MINUTE_RE.sub("30 segundos", norm)
                explicit_dur = 30
            elif _GF_WORD_ONE_MINUTE_RE.search(folded_unquoted):
                norm = _GF_WORD_ONE_MINUTE_RE.sub("1 minuto", norm)
                explicit_dur = 60
            else:
                m_wm = _GF_WORD_MINUTES_MAP_RE.search(folded_unquoted)
                if m_wm:
                    word_mins = _SPANISH_MINUTES_WORDS[m_wm.group(1).lower()]
                    norm = _GF_WORD_MINUTES_MAP_RE.sub(f"{word_mins} minutos", norm)
                    explicit_dur = word_mins * 60
        return norm, explicit_dur

    def _plan_google_flow_anime(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(
            k in f_unq
            for k in (
                "repara continuidad",
                "repara la continuidad",
                "corrige continuidad",
                "corrige la continuidad",
                "arregla transiciones",
                "arregla la continuidad",
                "repara transiciones",
                "corrige transiciones",
            )
        ) or (
            any(v in f_unq for v in ("repara", "corrige", "arregla"))
            and "continuidad" in f_unq
            and any(g in f_unq for g in ("google flow", "pelicula", "video", "escena", "transiciones", "proyecto"))
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Reparar continuidad cinematográfica y transiciones en Google Flow",
                "tool_name": "google_flow_project_control",
                "arguments": {"action": "repair_continuity"},
                "expected_outcome": "Continuidad cinematográfica reparada y re-auditada en Google Flow",
                "idempotent": False,
            }]

        if any(
            k in f_unq
            for k in (
                "audita continuidad",
                "audita la continuidad",
                "auditoria de continuidad",
                "revisa continuidad",
                "revisa la continuidad",
                "revisa transiciones",
                "audita transiciones",
                "puntaje de continuidad",
            )
        ) or ("audita" in f_unq and "continuidad" in f_unq and any(g in f_unq for g in ("google flow", "pelicula", "video", "escena", "transiciones"))):
            return [{
                "step_id": f"{p}1",
                "title": "Auditar continuidad cinematográfica y transiciones en Google Flow",
                "tool_name": "google_flow_project_control",
                "arguments": {"action": "audit_continuity"},
                "expected_outcome": "Informe auditado de continuidad, eje 180°, transiciones e ingredientes",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "instala habilidad cine",
                "instala agente google flow",
                "especializa google flow",
                "manual de cine google flow",
                "manual cine google flow",
            )
        ):
            p_act = "cinema_playbook" if "manual" in f_unq else "install_cinema_skill"
            return [{
                "step_id": f"{p}1",
                "title": f"Gestionar especialización cinematográfica Google Flow ({p_act})",
                "tool_name": "google_flow_project_control",
                "arguments": {"action": p_act},
                "expected_outcome": "Manual o habilidad cinematográfica Google Flow instalada",
                "idempotent": p_act == "cinema_playbook",
            }]

        if (
            any(k in f_unq for k in ("google flow", "flow.google", "scenebuilder", "proyecto anime", "video de anime", "video anime", "pelicula"))
            and any(
                k in f_unq
                for k in (
                    "progreso",
                    "como va",
                    "estado del proyecto",
                    "pausa",
                    "deten el proyecto",
                    "reanuda",
                    "continua el proyecto",
                    "edita el plano",
                    "cambia el plano",
                    "lista proyectos",
                    "instala habilidad",
                    "habilidad experta",
                    "manual de google flow",
                )
            )
        ):
            p_act = "status"
            extra_args: dict[str, Any] = {}
            if any(k in f_unq for k in ("pausa", "deten", "cancela")):
                p_act = "pause"
            elif any(k in f_unq for k in ("reanuda", "continua")):
                p_act = "resume"
            elif any(k in f_unq for k in ("instala habilidad", "habilidad experta")):
                p_act = "install_skill"
            elif "manual" in f_unq:
                p_act = "playbook"
            elif "lista" in f_unq:
                p_act = "list"
            elif any(k in f_unq for k in ("edita el plano", "cambia el plano")):
                p_act = "edit_shot"
                m_sh = _GF_SHOT_NUM_RE.search(f_unq)
                extra_args["shot_number"] = int(m_sh.group(1)) if m_sh else 1
                extra_args["new_direction"] = goal_text
            return [{
                "step_id": f"{p}1",
                "title": f"Gestionar proyecto en Google Flow ({p_act})",
                "tool_name": "google_flow_project_control",
                "arguments": {"action": p_act, **extra_args},
                "expected_outcome": "Estado o actualización del proyecto Google Flow persistido",
                "idempotent": p_act in ("status", "list", "playbook"),
            }]

        if (
            any(
                k in f_unq
                for k in (
                    "video de anime",
                    "videos de anime",
                    "video anime",
                    "videos anime",
                    "corto de anime",
                    "corto anime",
                    "animacion anime",
                    "guion anime",
                    "storyboard anime",
                )
            )
            and not any(c in f_unq for c in ("pelicula", "consistente", "transiciones impecables"))
        ) or (
            any(k in f_unq for k in ("google flow", "flow.google", "veo 3", "veo3"))
            and bool(_GF_CINEMA_VERB_RE.search(f_unq))
            and bool(_GF_ANIME_HINT_RE.search(f_unq))
            and not any(c in f_unq for c in ("pelicula", "consistente", "transiciones impecables"))
        ):
            norm_anime, explicit_anime_dur = self._normalize_flow_duration_request(goal_text, f_unq)
            parsed_gf = parse_anime_request_params(norm_anime)
            if explicit_anime_dur is not None:
                parsed_gf["duration_seconds"] = explicit_anime_dur
            return [{
                "step_id": f"{p}1",
                "title": f"Dirigir anime en Google Flow ({parsed_gf['duration_seconds']}s, {parsed_gf['style']})",
                "tool_name": "produce_anime_video_google_flow",
                "arguments": parsed_gf,
                "expected_outcome": "Guion creativo multi-acto guardado y dirección/automatización en Google Flow ejecutada",
                "idempotent": False,
            }]

        has_natural_duration_video = (
            any(w in f_unq for w in ("video", "corto", "cortometraje", "pelicula", "trailer", "clip"))
            and bool(_GF_VIDEO_DURATION_HINT_RE.search(f_unq))
            and (
                bool(_GF_VIDEO_REQUEST_VERB_RE.search(f_unq))
                or not any(
                    w in f_unq
                    for w in ("abre", "abrir", "busca", "buscar", "reproduce", "mira", "ver", "youtube", "borra", "elimina")
                )
            )
        )

        if (
            any(
                k in f_unq
                for k in (
                    "pelicula en google flow",
                    "pelicula con google flow",
                    "cortometraje en google flow",
                    "video cinematografico",
                    "video consistente",
                    "videos consistentes",
                    "transiciones impecables",
                    "como una pelicula",
                    "director de cine en google flow",
                    "trailer cinematografico",
                    "cortometraje cinematografico",
                    "pelicula de anime",
                    "pelicula anime",
                    "video estilo anime",
                )
            )
            or has_natural_duration_video
            or (
                bool(_GF_CINEMA_VERB_RE.search(f_unq))
                and bool(_GF_MOVIE_ANIME_PHRASE_RE.search(f_unq))
            )
            or (
                any(k in f_unq for k in ("google flow", "flow.google", "veo 3", "veo3"))
                and bool(_GF_CINEMA_VERB_RE.search(f_unq))
                and bool(_GF_CINEMA_NOUN_RE.search(f_unq))
            )
        ):
            norm_cine, explicit_cine_dur = self._normalize_flow_duration_request(goal_text, f_unq)
            parsed_cine = parse_cinema_request_params(norm_cine)
            if explicit_cine_dur is not None:
                parsed_cine["duration_seconds"] = explicit_cine_dur
            return [{
                "step_id": f"{p}1",
                "title": f"Dirigir cine en Google Flow ({parsed_cine['duration_seconds']}s, {parsed_cine['style']})",
                "tool_name": "produce_cinema_film_google_flow",
                "arguments": parsed_cine,
                "expected_outcome": "Guion cinematográfico consistente con auditoría de continuidad y dirección en Google Flow ejecutada",
                "idempotent": False,
            }]

        if any(
            k in f_unq
            for k in (
                "google flow",
                "flow.google",
                "scenebuilder",
                "ingredients to video",
                "frames to video",
                "jump to",
                "extiende el video",
                "extender el video",
                "extiende la escena",
                "extender la escena",
                "extiende el clip",
                "extender el clip",
            )
        ):
            gf_act = "inspect_state"
            gf_val = ""
            if any(k in f_unq for k in ("extiende", "extender", "alarga")):
                gf_act = "extend_clip"
            elif "jump to" in f_unq or "salta a" in f_unq:
                gf_act = "jump_to_scene"
            elif "scenebuilder" in f_unq or "linea de tiempo" in f_unq:
                gf_act = "open_scenebuilder"
            elif "ingredients" in f_unq:
                gf_act, gf_val = "select_mode", "Ingredients to Video"
            elif "frames to video" in f_unq:
                gf_act, gf_val = "select_mode", "Frames to Video"
            elif "text to video" in f_unq:
                gf_act, gf_val = "select_mode", "Text to Video"
            elif any(k in f_unq for k in ("add to scene", "anade a la escena", "agrega a la escena")):
                gf_act = "add_to_scene"
            elif "nuevo proyecto" in f_unq or "new project" in f_unq:
                gf_act = "new_project"
            elif any(k in f_unq for k in ("exporta", "descarga")):
                gf_act = "download_or_export"
            elif any(k in f_unq for k in ("configura", "16:9", "9:16", "veo 3", "veo3")):
                gf_act = "configure_settings"
                gf_val = "9:16" if "9:16" in f_unq else "16:9"
            elif any(k in f_unq for k in ("revisa", "inspecciona", "como esta", "que ves")):
                gf_act = "inspect_state"
            elif bool(_GF_OPEN_VERB_RE.search(f_unq)):
                gf_act = "open_studio"
            return [{
                "step_id": f"{p}1",
                "title": f"Operar Google Flow en Chrome ({gf_act})",
                "tool_name": "google_flow_chrome_action",
                "arguments": {"action": gf_act, "value": gf_val, "profile_hint": self._extract_chrome_profile_hint(goal_text)},
                "expected_outcome": f"Acción '{gf_act}' ejecutada sobre Google Flow en Chrome",
                "idempotent": gf_act == "inspect_state",
            }]

        return None

    def _plan_visual_cursor_and_web_automation(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if _SKYDIVE_CLEAR_GUIDE_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Limpiar guías visuales de la pantalla",
                "tool_name": "guide_on_screen",
                "arguments": {"action": "clear"},
                "expected_outcome": "Anotaciones y flechas de guía eliminadas de la pantalla",
                "idempotent": True,
            }]

        if _SKYDIVE_RELEASE_MOUSE_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Detener cursor visual y devolver control del mouse",
                "tool_name": "operate_screen_and_web",
                "arguments": {"action": "cancel"},
                "expected_outcome": "Control visual cancelado y mouse cedido al usuario",
                "idempotent": True,
            }]

        from_task_escalation = False
        if _SKYDIVE_ESCALATE_RE.search(f_unq):
            if _is_bare_skydive_escalation(f_unq):
                return [{
                    "step_id": f"{p}1",
                    "title": "Ejecutar con cursor visual el objetivo guiado",
                    "tool_name": "operate_screen_and_web",
                    "arguments": {"action": "escalate_last_guide", "mode": "act", "goal": goal_text},
                    "expected_outcome": "Objetivo previamente señalado ejecutado con el cursor visual",
                    "idempotent": False,
                }]
            from_task_escalation = True

        if _SKYDIVE_STEER_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Redirigir objetivo visual en caliente",
                "tool_name": "operate_screen_and_web",
                "arguments": {"action": "steer", "goal": goal_text, "resume_note": goal_text},
                "expected_outcome": "Sesión visual redirigida al nuevo objetivo",
                "idempotent": False,
            }]

        def _build_research_then_act_plan() -> list[dict[str, Any]]:
            if "chrome" in f_unq or "navegador" in f_unq:
                f_no_neg, _ = _NEGATED_BROWSER_RE.subn(" ", f_unq)
            else:
                f_no_neg = f_unq
            has_desk_cue = bool(_DESKTOP_APP_INTENT_RE.search(f_no_neg))
            open_in_chrome = bool(_RESEARCH_OPEN_CHROME_RE.search(f_no_neg))
            res_target_app = _extract_research_target_app(goal_text, f_no_neg, has_desktop_cue=has_desk_cue)
            res_query = _extract_research_query(goal_text)
            research_args: dict[str, Any] = {
                "query": res_query,
                "open_in_chrome": open_in_chrome,
                "return_to_origin": True,
            }
            if res_target_app:
                research_args["target_app"] = res_target_app

            op_args: dict[str, Any] = {
                "action": "run",
                "goal": goal_text,
                "mode": "act",
                "speed": "turbo",
                "max_steps": 12,
            }
            if res_target_app:
                op_args["target_app"] = res_target_app
            else:
                res_web_targets = self._extract_web_targets(goal_text)
                if res_web_targets:
                    op_args["start_url"] = res_web_targets[0]

            return [
                {
                    "step_id": f"{p}1",
                    "title": f"Investigar solución verificada ({res_query[:40]})",
                    "tool_name": "research_and_prepare_solution",
                    "arguments": research_args,
                    "expected_outcome": "Pasos verificados obtenidos en la web y foco devuelto a la app objetivo",
                    "idempotent": True,
                },
                {
                    "step_id": f"{p}2",
                    "title": (
                        f"Aplicar solución en {res_target_app} con cursor visual"
                        if res_target_app
                        else "Aplicar solución investigada con cursor visual"
                    ),
                    "tool_name": "operate_screen_and_web",
                    "arguments": op_args,
                    "depends_on": [f"{p}1"],
                    "expected_outcome": "Solución investigada ejecutada sobre la aplicación o sitio objetivo",
                    "idempotent": False,
                },
            ]

        if _RESEARCH_EXPLICIT_HOWTO_ACT_RE.search(f_unq) and not _RESEARCH_DOC_EXCLUDE_RE.search(f_unq):
            return _build_research_then_act_plan()

        if _VISUAL_EXCLUDE_RE.search(f_unq):
            return None

        if _SKYDIVE_SILENT_OFF_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Desactivar modo Skydive silencioso y volver a voz normal",
                "tool_name": "set_skydive_silent_mode",
                "arguments": {"action": "off"},
                "expected_outcome": "Salida de voz normal restaurada y barra flotante oculta",
                "idempotent": True,
            }]

        if _SKYDIVE_SILENT_ON_RE.search(f_unq) and not _SKYDIVE_GUIDANCE_TASK_CUE_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Activar modo Skydive silencioso (escucha continua y texto en pantalla)",
                "tool_name": "set_skydive_silent_mode",
                "arguments": {"action": "on"},
                "expected_outcome": "Audio de voz silenciado y barra flotante superior de texto activa",
                "idempotent": True,
            }]

        if _SKYDIVE_GUIDE_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Señalar visualmente en pantalla (modo guía Skydive)",
                "tool_name": "guide_on_screen",
                "arguments": {"action": "show", "goal": goal_text},
                "expected_outcome": "Anotaciones de guía mostradas en pantalla sin mover el mouse",
                "idempotent": True,
            }]

        if _VISUAL_RESUME_RE.search(f_unq):
            return [{
                "step_id": f"{p}1",
                "title": "Reanudar automatización visual con cursor propio",
                "tool_name": "operate_screen_and_web",
                "arguments": {"action": "resume", "resume_note": goal_text},
                "expected_outcome": "Tarea visual en pantalla reanudada desde el punto pausado",
                "idempotent": False,
            }]

        if _FIND_ON_SCREEN_RE.search(f_unq):
            find_args = _parse_find_on_screen_args(goal_text, f_unq)
            return [{
                "step_id": f"{p}1",
                "title": f"Buscar en pantalla ({find_args['query'][:36]})",
                "tool_name": "find_on_screen",
                "arguments": find_args,
                "expected_outcome": "Elemento localizado en pantalla con OCR/UIA y resaltado visualmente",
                "idempotent": not bool(find_args.get("click_when_found")),
            }]

        if _RESEARCH_TROUBLESHOOT_RE.search(f_unq):
            return _build_research_then_act_plan()

        if _RESEARCH_LINK_INTEGRATE_RE.search(f_unq) and not _RESEARCH_HOWTO_QUESTION_PREFIX_RE.search(f_unq):
            f_link_no_neg = (
                _NEGATED_BROWSER_RE.sub(" ", f_unq)
                if ("chrome" in f_unq or "navegador" in f_unq)
                else f_unq
            )
            has_desk_link = bool(_DESKTOP_APP_INTENT_RE.search(f_link_no_neg))
            is_known_domain_dns_link = (
                not has_desk_link
                and bool(_RESEARCH_DOMAIN_LINK_CUE_RE.search(f_unq))
                and len(self._extract_web_targets(goal_text)) >= 2
            )
            if not is_known_domain_dns_link:
                return _build_research_then_act_plan()

        desktop_op = _parse_desktop_app_operation(
            goal_text,
            ctx.clean_goal_text or goal_text,
            f_unq,
            ctx.negated_categories,
        )
        if desktop_op is not None:
            op_kind = str(desktop_op.get("kind") or "")
            op_app = str(desktop_op.get("app") or "").strip()
            if op_kind == "calculate":
                expr = str(desktop_op.get("expression") or "").strip()
                return [{
                    "step_id": f"{p}1",
                    "title": f"Operar la Calculadora de Windows ({expr or 'cálculo'})",
                    "tool_name": "operate_desktop_app",
                    "arguments": {
                        "app": "calculadora",
                        "action": "calculate",
                        "expression": expr,
                        "goal": goal_text,
                        "launch_if_missing": True,
                    },
                    "expected_outcome": "Operación ejecutada en la Calculadora y resultado verificado en pantalla",
                    "idempotent": False,
                }]
            if op_kind == "type_text":
                txt = str(desktop_op.get("text") or "").strip()
                return [{
                    "step_id": f"{p}1",
                    "title": f"Escribir texto en {op_app} y verificar en pantalla",
                    "tool_name": "operate_desktop_app",
                    "arguments": {
                        "app": op_app or "bloc de notas",
                        "action": "type_text",
                        "text": txt,
                        "goal": goal_text,
                        "launch_if_missing": True,
                    },
                    "expected_outcome": "Texto escrito y verificado en la aplicación de escritorio",
                    "idempotent": False,
                }]
            if op_kind == "generic_app" and op_app:
                return [{
                    "step_id": f"{p}1",
                    "title": f"Operar app de escritorio ({op_app}) con cursor visual",
                    "tool_name": "operate_screen_and_web",
                    "arguments": {
                        "action": "run",
                        "goal": goal_text,
                        "mode": "act",
                        "speed": "turbo",
                        "max_steps": 12,
                        "target_app": op_app,
                    },
                    "expected_outcome": f"Tarea ejecutada y verificada dentro de {op_app}",
                    "idempotent": False,
                }]

        is_media_play = bool(_VISUAL_MEDIA_PLAY_RE.search(f_unq))
        is_media_pause = bool(_VISUAL_MEDIA_PAUSE_RE.search(f_unq))
        is_support_claim = bool(_VISUAL_SUPPORT_CLAIM_RE.search(f_unq))
        is_form_fill = bool(_VISUAL_FORM_FILL_RE.search(f_unq))
        m_desktop_manip = _VISUAL_DESKTOP_MANIP_RE.search(f_unq)
        is_desktop_manip = bool(m_desktop_manip)
        has_web_auto = (
            from_task_escalation
            or is_media_play
            or is_media_pause
            or is_support_claim
            or is_form_fill
            or is_desktop_manip
            or bool(_VISUAL_WEB_AUTO_RE.search(f_unq))
        )
        has_click = bool(_VISUAL_CLICK_RE.search(f_unq))
        if not (has_web_auto or has_click):
            return None

        if "chrome" in f_unq or "navegador" in f_unq:
            f_unq_no_neg, neg_count = _NEGATED_BROWSER_RE.subn(" ", f_unq)
            has_negated_browser = neg_count > 0 or ("browser" in ctx.negated_categories)
        else:
            f_unq_no_neg = f_unq
            has_negated_browser = "browser" in ctx.negated_categories
        has_desktop_cue = bool(_DESKTOP_APP_INTENT_RE.search(f_unq_no_neg))
        has_explicit_url = bool(
            ("://" in goal_text and _HTTP_URL_RE.search(goal_text))
            or ("www." in f_unq_no_neg and _WWW_URL_RE.search(goal_text))
            or ("." in goal_text and self._BARE_DOMAIN_RE.search(goal_text))
        )
        has_explicit_web = has_explicit_url or bool(_EXPLICIT_WEB_INTENT_RE.search(f_unq_no_neg))
        is_desktop_visual = (has_desktop_cue or has_negated_browser or is_desktop_manip) and not has_explicit_web

        target_app = ""
        if is_desktop_visual:
            if m_desktop_manip and not has_desktop_cue:
                raw_manip_app = m_desktop_manip.group(1).strip()
                target_app = raw_manip_app.title() if raw_manip_app.islower() and len(raw_manip_app) <= 12 else raw_manip_app
            else:
                cand_app = _extract_clean_desktop_app_name(goal_text)
                if (
                    cand_app
                    and len(cand_app) <= 48
                    and cand_app.lower() not in _DESKTOP_BROWSER_NAMES
                    and not _DESKTOP_NON_TARGET_HEAD_RE.match(cand_app)
                ):
                    target_app = cand_app

        is_scroll_cmd = bool(_VISUAL_SCROLL_RE.search(f_unq_no_neg))
        is_portal_inspect = bool(_PORTAL_INSPECT_RE.search(f_unq_no_neg))
        is_in_session_inspect = (
            not target_app
            and not has_explicit_url
            and not _EXPLICIT_OPEN_SITE_VERB_RE.search(f_unq_no_neg)
            and is_portal_inspect
        )
        is_in_session_media_pause = is_media_pause and not target_app and not has_explicit_url
        support_portal_url = (
            resolve_support_portal_url(goal_text)
            if (is_support_claim or is_form_fill) and not target_app and not has_explicit_url
            else None
        )
        web_targets = (
            []
            if (target_app or is_in_session_inspect or is_in_session_media_pause)
            else self._extract_web_targets(goal_text)
        )
        prof_hint = "" if target_app else self._extract_chrome_profile_hint(goal_text)
        first_url = support_portal_url or (web_targets[0] if web_targets else "")
        if is_media_play and not target_app and not has_explicit_url:
            plat_url = _build_platform_media_url(goal_text)
            if plat_url:
                first_url = plat_url
        is_in_session_form_or_support = (
            (is_support_claim or is_form_fill)
            and not target_app
            and not first_url
        )

        if has_web_auto or _VISUAL_MULTI_STEP_CUE_RE.search(f_unq):
            op_args: dict[str, Any] = {"action": "run", "goal": goal_text}
            if (
                from_task_escalation
                or is_in_session_inspect
                or is_scroll_cmd
                or is_portal_inspect
                or is_media_play
                or is_media_pause
                or is_support_claim
                or is_form_fill
                or is_desktop_manip
            ):
                op_args["mode"] = "act"
                op_args["speed"] = "turbo"
            if (
                is_scroll_cmd
                or is_portal_inspect
                or is_in_session_inspect
                or is_media_play
                or is_media_pause
                or is_support_claim
                or is_form_fill
                or is_desktop_manip
            ):
                op_args["max_steps"] = 12
            if target_app:
                op_args["target_app"] = target_app
            elif first_url:
                op_args["start_url"] = first_url
            elif is_in_session_inspect or is_in_session_media_pause or is_in_session_form_or_support:
                op_args["focus_browser"] = True
                m_portal = _PORTAL_TITLE_HINT_RE.search(f_unq_no_neg)
                if m_portal:
                    op_args["browser_title_hint"] = m_portal.group(1).lower()
            if prof_hint:
                op_args["profile_hint"] = prof_hint
            return [{
                "step_id": f"{p}1",
                "title": (
                    f"Operar app de escritorio ({target_app}) con cursor visual"
                    if target_app
                    else (
                        "Gestionar soporte, reclamo o formulario con cursor visual"
                        if (is_support_claim or is_form_fill)
                        else "Automatizar sitio web o app con cursor visual propio"
                    )
                ),
                "tool_name": "operate_screen_and_web",
                "arguments": op_args,
                "expected_outcome": "Acciones en pantalla ejecutadas con cursor visual (o pausa clara para credenciales/confirmación)",
                "idempotent": False,
            }]

        m_tgt = _VISUAL_CLICK_TARGET_RE.search(goal_text)
        target_desc = (m_tgt.group(1).strip(" .,:;\"'") if m_tgt else goal_text).strip()
        click_args: dict[str, Any] = {
            "goal": goal_text,
            "target_description": target_desc or goal_text,
            "action": "click",
            "focus_browser": not bool(target_app),
        }
        if target_app:
            click_args["target_app"] = target_app
        return [{
            "step_id": f"{p}1",
            "title": f"Hacer clic visual en ({(target_desc or 'elemento')[:36]})",
            "tool_name": "interact_with_screen",
            "arguments": click_args,
            "expected_outcome": "Control ubicado visualmente y clic ejecutado con cursor propio",
            "idempotent": False,
        }]

    def _plan_vision_files_and_documents(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        f_non = ctx.folded_non_url
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if (
            bool(_LIVE_SCREEN_INSPECT_RE.search(f_unq))
            and "que tengo en la pantalla" not in f_unq
            and "screen" not in ctx.negated_categories
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Observar pantalla autorizada con UIA y OCR",
                "tool_name": "analyze_screen_and_uia",
                "arguments": {"with_ocr": True, "question": goal_text, "include_screenshot": True},
                "expected_outcome": "Captura de pantalla y controles reales observados",
                "idempotent": True,
            }]

        if bool(_ORGANIZE_VERB_RE.search(f_unq)) or "ordena archivos" in f_unq:
            m_path = _QUOTED_CAPTURE_RE.search(goal_text)
            target_dir = m_path.group(1) if m_path else "data/workspace"
            return [{
                "step_id": f"{p}1",
                "title": "Organizar archivos dentro de carpeta autorizada",
                "tool_name": "organize_directory",
                "arguments": {"path": target_dir, "dry_run": False},
                "expected_outcome": "Archivos clasificados por categoría y verificados en destino",
                "idempotent": False,
                "resource_key": target_dir,
            }]

        if any(k in f_unq for k in ("analiza esta pagina", "analiza pagina", "analiza web", "analiza esta web")):
            url_m = re.search(r"https?://[^\s'\"]+", goal_text)
            target_url = url_m.group(0) if url_m else "https://example.com"
            return [{
                "step_id": f"{p}1",
                "title": "Analizar estructura DOM de página web con Playwright",
                "tool_name": "analyze_web_page",
                "arguments": {"url": target_url},
                "expected_outcome": "Título, enlaces y contenido aislados y verificados",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("simula una estrategia", "backtest", "paper trading", "simular trading")):
            sym = self._extract_market_symbol(f_non, default="BTC-USD", candidates=_MARKET_SYMBOLS)
            return [
                {
                    "step_id": f"{p}1",
                    "title": f"Analizar mercado e indicadores ({sym})",
                    "tool_name": "analyze_market_ticker",
                    "arguments": {"symbol": sym, "interval": "1d", "range_period": "6mo"},
                    "expected_outcome": "Indicadores técnicos reales calculados",
                    "idempotent": True,
                },
                {
                    "step_id": f"{p}2",
                    "title": f"Ejecutar backtesting de estrategia ({sym})",
                    "tool_name": "backtest_strategy",
                    "arguments": {"symbol": sym, "interval": "1d", "initial_capital": 10000.0},
                    "depends_on": [f"{p}1"],
                    "expected_outcome": "Informe de rentabilidad, drawdown y win-rate",
                    "idempotent": True,
                },
            ]

        if any(k in f_unq for k in ("busca informacion", "genera un informe")):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            target = m_path.group(1) if m_path else "data/workspace/documents/informe_nova.md"
            doc_req = self._extract_document_request(goal_text)
            target_ext = Path(target).suffix.lower().lstrip(".")
            return [
                {
                    "step_id": f"{p}1",
                    "title": "Buscar evidencia en memoria y documentos locales",
                    "tool_name": "search_rag_memory",
                    "arguments": {"query": goal_text},
                    "expected_outcome": "Fuentes locales recuperadas con citas",
                    "idempotent": True,
                },
                {
                    "step_id": f"{p}2",
                    "title": "Generar informe completo documentado y verificado",
                    "tool_name": "generate_document",
                    "arguments": {
                        "topic": doc_req["topic"],
                        "doc_type": "informe",
                        "format": target_ext if target_ext in ("md", "txt", "pdf", "docx") else "md",
                        "citation_style": doc_req["citation_style"],
                        "output_path": target,
                        "use_web": True,
                    },
                    "depends_on": [f"{p}1"],
                    "expected_outcome": "Informe completo guardado y verificado por hash SHA-256",
                    "idempotent": True,
                    "resource_key": target,
                },
            ]

        if (
            bool(_OPEN_DOC_VERB_RE.search(f_unq))
            and not bool(_OPEN_DOC_EXCLUDE_RE.search(f_unq))
            and (
                any(
                    k in f_unq
                    for k in ("archivo", "documento", "monografia", "articulo", "ensayo", "informe", "en txt", "en pdf", "en word", "en docx", "en markdown")
                )
                or bool(_DOC_EXT_RE.search(goal_text))
            )
        ):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            fmt_hint = ""
            for cand in ("docx", "word", "pdf", "txt", "md", "markdown"):
                if re.search(rf"\b{cand}\b|\.{cand}\b", goal_text.lower()):
                    fmt_hint = "docx" if cand == "word" else ("md" if cand == "markdown" else cand)
                    break
            return [{
                "step_id": f"{p}1",
                "title": f"Abrir documento del workspace ({fmt_hint or 'auto'})",
                "tool_name": "open_workspace_document",
                "arguments": {
                    "path_or_query": m_path.group(1) if m_path else goal_text,
                    "format_hint": fmt_hint,
                },
                "expected_outcome": "Documento autorizado encontrado y abierto de forma segura",
                "idempotent": True,
            }]

        if (
            any(
                k in f_unq
                for k in (
                    "monografia",
                    "articulo",
                    "ensayo",
                    "documento",
                    "tesis",
                    "en pdf",
                    "en word",
                    "en docx",
                    "en txt",
                    "con citas",
                    "normas apa",
                    "normas ieee",
                    "normas vancouver",
                    "normas chicago",
                )
            )
            and bool(_GEN_DOC_VERB_RE.search(f_unq))
        ):
            doc_req = self._extract_document_request(goal_text)
            step_args: dict[str, Any] = {
                "topic": doc_req["topic"],
                "doc_type": doc_req["doc_type"],
                "formats": doc_req["formats"],
                "format": doc_req["formats"][0],
                "citation_style": doc_req["citation_style"],
                "use_web": True,
                "open_after": doc_req["open_after"],
            }
            if doc_req["output_path"]:
                step_args["output_path"] = doc_req["output_path"]
            return [{
                "step_id": f"{p}1",
                "title": f"Generar {doc_req['doc_type']} completo citado en {', '.join(f.upper() for f in doc_req['formats'])}",
                "tool_name": "generate_document",
                "arguments": step_args,
                "expected_outcome": "Documento académico completo con reglas aprendidas y citas reales verificado en disco",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("errores del sistema", "diagnostica errores", "visor de eventos")):
            return [{
                "step_id": f"{p}1",
                "title": "Diagnosticar errores recientes del sistema Windows",
                "tool_name": "diagnose_system_errors",
                "arguments": {},
                "expected_outcome": "Lista real de errores y recomendaciones",
                "idempotent": True,
            }]

        if bool(_DELETE_VERB_RE.search(f_unq)):
            m_path = _QUOTED_CAPTURE_RE.search(goal_text)
            target = m_path.group(1) if m_path else "data/workspace/test.txt"
            return [{
                "step_id": f"{p}1",
                "title": "Eliminar archivo autorizado (requiere aprobación R2)",
                "tool_name": "delete_file",
                "arguments": {"path": target},
                "expected_outcome": "Archivo eliminado tras aprobación explícita",
                "idempotent": False,
                "resource_key": target,
            }]

        if bool(_WRITE_FILE_VERB_RE.search(f_unq)):
            m_path = _QUOTED_CAPTURE_RE.search(goal_text)
            target = m_path.group(1) if m_path else "data/workspace/nota_jarvis.txt"
            return [{
                "step_id": f"{p}1",
                "title": "Crear o actualizar archivo dentro del sandbox",
                "tool_name": "write_text_file",
                "arguments": {"path": target, "content": goal_text},
                "expected_outcome": "Archivo guardado atómicamente con hash SHA-256 verificado",
                "idempotent": True,
                "resource_key": target,
            }]

        return None

    def _plan_system_and_laptop_control(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        f_non = ctx.folded_non_url
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(k in f_unq for k in ("inventario del sistema", "software instalado", "programas instalados", "adaptadores de red", "discos y hardware")):
            return [{
                "step_id": f"{p}1",
                "title": "Recopilar inventario completo del sistema y hardware",
                "tool_name": "get_full_system_inventory",
                "arguments": {"include_software": True},
                "expected_outcome": "Inventario real de Windows, CPU, GPU, RAM, discos, red y software",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in ("donde estoy", "que acabo de abrir", "que tengo en la pantalla", "contexto digital", "entorno digital")
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Consultar contexto digital vivo y pantalla reciente",
                "tool_name": "get_digital_context",
                "arguments": {"refresh_vision": True, "include_tabs": True},
                "expected_outcome": "Ventana activa, pestaña, pantalla fresca y telemetría",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("pausar observacion", "pausar percepcion", "pausa la percepcion")):
            return [{
                "step_id": f"{p}1",
                "title": "Pausar servicio de percepción continua",
                "tool_name": "control_perception_service",
                "arguments": {"action": "pause"},
                "expected_outcome": "Percepción continua pausada de inmediato",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("reanudar observacion", "reanudar percepcion", "reanuda la percepcion")):
            return [{
                "step_id": f"{p}1",
                "title": "Reanudar servicio de percepción continua",
                "tool_name": "control_perception_service",
                "arguments": {"action": "resume"},
                "expected_outcome": "Percepción continua reanudada",
                "idempotent": True,
            }]

        if any(k in f_non for k in ("dispositivo android", "emulador android", "estado android")) or bool(
            _ADB_WORD_RE.search(f_non)
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Inspeccionar dispositivos o emuladores Android vía ADB",
                "tool_name": "android_device_control",
                "arguments": {"action": "status"},
                "expected_outcome": "Lista de dispositivos ADB y app activa",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("lee portapapeles", "leer portapapeles", "que hay en el portapapeles")):
            return [{
                "step_id": f"{p}1",
                "title": "Leer portapapeles actual de Windows",
                "tool_name": "manage_clipboard",
                "arguments": {"action": "read"},
                "expected_outcome": "Contenido actual del portapapeles",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "evalua mi laptop",
                "evalua la laptop",
                "evalua mi pc",
                "que esta haciendo mi laptop",
                "que hace mi laptop",
                "ver el consumo",
                "consumo de mi",
                "que consume",
                "rendimiento de mi",
                "estado de mi laptop",
                "como esta mi laptop",
            )
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Evaluar salud, rendimiento, consumo y apps de la laptop",
                "tool_name": "evaluate_laptop_health",
                "arguments": {"include_startup": True},
                "expected_outcome": "Diagnóstico completo de CPU, RAM, disco, barra de tareas, segundo plano e inicio",
                "idempotent": True,
            }]

        if (
            bool(_CLOSE_APP_VERB_RE.search(f_unq))
            and (
                any(k in f_unq for k in ("segundo plano", "inicio", "arranque", "aplicaci", "proceso", "app"))
                or bool(_CLOSE_APP_TARGET_HINT_RE.search(f_unq))
            )
            and "pestana" not in f_unq
        ):
            m_trg = _CLOSE_APP_EXTRACT_RE.search(goal_text)
            tgt = (m_trg.group(1).strip(" .,:;\"'") if m_trg else "").strip()
            act = "disable_startup" if any(k in f_unq for k in ("inicio", "arranque")) else "close_app"
            return [{
                "step_id": f"{p}1",
                "title": f"{'Desactivar al inicio' if act == 'disable_startup' else 'Cerrar proceso/app no crítica'} ({tgt or 'objetivo'})",
                "tool_name": "manage_background_apps",
                "arguments": {"action": act, "target": tgt},
                "expected_outcome": "Aplicación en segundo plano/inicio gestionada de forma segura",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("segundo plano", "aplicaciones de inicio", "programas de inicio", "apps de inicio", "apps al inicio")):
            bg_act = "list_startup" if any(k in f_unq for k in ("inicio", "arranque")) else "list_background"
            return [{
                "step_id": f"{p}1",
                "title": f"Listar apps ({'de inicio' if bg_act == 'list_startup' else 'en segundo plano'})",
                "tool_name": "manage_background_apps",
                "arguments": {"action": bg_act},
                "expected_outcome": "Lista real de procesos y consumo en RAM/CPU",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("barra de tareas", "taskbar")):
            is_pinned_app = (
                any(
                    k in f_unq
                    for k in (
                        "fijada en la barra de tareas",
                        "fijado en la barra de tareas",
                        "anclada en la barra de tareas",
                        "anclado en la barra de tareas",
                        "aplicacion",
                        "aplicativo",
                        "programa",
                    )
                )
                or bool(_DESKTOP_APP_INTENT_RE.search(f_unq))
                or (
                    bool(_TASKBAR_SETTINGS_HEAD_RE.search(f_unq))
                    and not any(k in f_unq for k in ("ajustes", "configura", "estado", "inspecciona", "muestra"))
                )
            )
            if not is_pinned_app:
                is_open_tb = any(v in f_unq for v in ("abre", "abrir", "configura", "ajustes"))
                return [{
                    "step_id": f"{p}1",
                    "title": "Abrir ajustes de barra de tareas" if is_open_tb else "Inspeccionar estado de la barra de tareas",
                    "tool_name": "manage_background_apps",
                    "arguments": {"action": "open_panel" if is_open_tb else "taskbar_state", "target": "taskbar" if is_open_tb else ""},
                    "expected_outcome": "Estado real o panel de configuración de la barra de tareas",
                    "idempotent": True,
                }]

        panel_match = next((label for key, label in _WINDOWS_PANEL_CANDIDATES if key in f_unq), None)
        if panel_match is not None:
            return [{
                "step_id": f"{p}1",
                "title": f"Abrir utilidad de Windows ({panel_match})",
                "tool_name": "manage_background_apps",
                "arguments": {"action": "open_panel", "target": panel_match},
                "expected_outcome": "Panel o utilidad de Windows abierta en escritorio",
                "idempotent": False,
            }]

        if (
            any(
                k in f_non
                for k in (
                    "hardware",
                    "estado del sistema",
                    "espacio en disco",
                    "espacio libre",
                    "espacio disponible",
                    "espacio de almacenamiento",
                    "cuanto espacio",
                )
            )
            or bool(_HW_WORD_RE.search(f_non))
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Consultar telemetría real de hardware",
                "tool_name": "get_hardware_telemetry",
                "arguments": {},
                "expected_outcome": "Lectura real de CPU, RAM, disco y sensores disponibles",
                "idempotent": True,
            }]

        is_financial_project = (
            bool(_VAN_UPPER_RE.search(ctx.unquoted_raw))
            or bool(_TIR_WORD_RE.search(f_non))
            or any(k in f_non for k in ("deuda", "flujo de caja", "escenario financiero", "prestamo", "inversion"))
        )
        if any(k in f_non for k in ("compila", "pruebas", "pytest", "ruff")) or (
            "proyecto" in f_non and not is_financial_project
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Inspeccionar código y ejecutar diagnóstico del proyecto",
                "tool_name": "run_code_checks",
                "arguments": {"repo_path": "."},
                "expected_outcome": "Estado de pruebas y compilación con salida real",
                "idempotent": True,
            }]

        return None

    def _plan_trading_and_finance(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        f_non = ctx.folded_non_url
        p = ctx.step_prefix

        if any(k in f_unq for k in ("que podria pasar", "prediccion", "escenarios futuros", "simula escenarios")):
            sym = self._extract_market_symbol(f_non, default="BTC-USD", candidates=_MARKET_SYMBOLS_WITH_GOLD)
            return [{
                "step_id": f"{p}1",
                "title": f"Simular escenarios futuros y decisión propia ({sym})",
                "tool_name": "simulate_future_scenarios",
                "arguments": {"symbol": sym, "horizon_days": 30, "capital_usd": 10000.0},
                "expected_outcome": "Escenarios Alcista/Base/Bajista, probabilidades y decisión autónoma",
                "idempotent": True,
            }]

        if any(k in f_unq for k in ("cambia el grafico", "cambia grafico", "cambiar grafico")):
            sym = self._extract_market_symbol(f_non, default="TSLA", candidates=_CHART_SYMBOLS)
            return [{
                "step_id": f"{p}1",
                "title": f"Cambiar gráfico de trading a {sym}",
                "tool_name": "switch_trading_chart",
                "arguments": {"symbol": sym},
                "expected_outcome": "Gráfico cambiado con cursor visual y captura verificada",
                "idempotent": False,
            }]

        if any(k in f_unq for k in ("otra pestana", "cambia de pestana", "siguiente pestana", "pestana anterior")):
            act = "prev" if "anterior" in f_unq else "next"
            return [{
                "step_id": f"{p}1",
                "title": "Cambiar pestaña activa de Google Chrome",
                "tool_name": "control_chrome_tabs",
                "arguments": {"action": act},
                "expected_outcome": "Pestaña cambiada en ventana de Chrome",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "analisis de todo",
                "donde invertir",
                "portafolio",
                "mejores inversiones",
                "escanea el mercado",
                "decisiones financieras",
                "decisiones de inversion",
            )
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Escanear oportunidades globales y asignar portafolio óptimo",
                "tool_name": "scan_market_opportunities",
                "arguments": {"capital_usd": 10000.0, "risk_percent": 1.5},
                "expected_outcome": "Ranking cuantitativo multi-activo y asignación recomendada",
                "idempotent": True,
            }]

        has_financial_van = bool(_VAN_UPPER_RE.search(ctx.unquoted_raw)) or (
            bool(_VAN_LOWER_RE.search(f_non)) and any(c in f_non for c in _VAN_FINANCIAL_CUES)
        )
        if (
            any(k in f_non for k in ("deuda", "flujo de caja", "escenario financiero", "negocio", "prestamo"))
            or bool(_TIR_WORD_RE.search(f_non))
            or has_financial_van
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Evaluar escenario financiero integral (VAN, TIR y deuda)",
                "tool_name": "evaluate_financial_scenario",
                "arguments": {},
                "expected_outcome": "Decisión financiera objetiva con VAN, TIR y comparativa deuda vs inversión",
                "idempotent": True,
            }]

        if (
            any(k in f_unq for k in ("decision de inversion", "decision financiera", "invertir en", "debo comprar", "conviene comprar"))
            or ("toma una decision" in f_unq and any(c in f_non for c in _INVESTMENT_CONTEXT_CUES))
        ):
            sym = self._extract_market_symbol(f_non, default="BTC-USD", candidates=_MARKET_SYMBOLS_WITH_GOLD)
            return [{
                "step_id": f"{p}1",
                "title": f"Evaluar decisión cuantitativa de inversión ({sym})",
                "tool_name": "evaluate_investment_decision",
                "arguments": {"symbol": sym, "capital_usd": 10000.0, "risk_percent": 1.5},
                "expected_outcome": "Veredicto, puntuación -100..100, entrada, SL y TP",
                "idempotent": True,
            }]

        return None

    def _plan_browser_and_apps(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        f_non = ctx.folded_non_url
        raw_goal = ctx.clean_goal_text if ctx.clean_goal_text or ctx.negated_categories else ctx.goal_text
        goal_text = _STRIP_LEAD_BEFORE_OPEN_RE.sub("", raw_goal).strip() or raw_goal
        p = ctx.step_prefix

        if "chrome" in f_unq or "navegador" in f_unq:
            f_unq_no_neg, neg_count = _NEGATED_BROWSER_RE.subn(" ", f_unq)
            has_negated_browser = neg_count > 0 or ("browser" in ctx.negated_categories)
        else:
            f_unq_no_neg = f_unq
            has_negated_browser = "browser" in ctx.negated_categories
        has_desktop_cue = bool(_DESKTOP_APP_INTENT_RE.search(f_unq_no_neg))
        has_explicit_url = bool(
            ("://" in goal_text and _HTTP_URL_RE.search(goal_text))
            or ("www." in f_unq_no_neg and _WWW_URL_RE.search(goal_text))
            or ("." in goal_text and self._BARE_DOMAIN_RE.search(goal_text))
        )
        has_explicit_web = has_explicit_url or bool(_EXPLICIT_WEB_INTENT_RE.search(f_unq_no_neg))
        wants_desktop_app = (has_desktop_cue or has_negated_browser) and not has_explicit_web

        if wants_desktop_app and bool(_DESKTOP_OPEN_VERB_RE.search(f_unq_no_neg)):
            clean_app = _extract_clean_desktop_app_name(goal_text)
            if not clean_app:
                return []
            if clean_app.lower() not in _DESKTOP_BROWSER_NAMES:
                return [{
                    "step_id": f"{p}1",
                    "title": f"Abrir o enfocar ({clean_app})",
                    "tool_name": "open_or_focus_app",
                    "arguments": {"app_name": clean_app},
                    "expected_outcome": "Ventana, carpeta o aplicación de escritorio abierta en Windows",
                    "idempotent": False,
                }]

        has_browser_kw = any(
            k in f_unq_no_neg for k in ("chrome", "tradingview", "trading", "binance", "perfil", "chanchito", "@gmail.com")
        )
        has_nav_verb = bool(_NAV_VERB_RE.search(f_unq_no_neg))
        web_targets = self._extract_web_targets(goal_text) if (has_browser_kw or has_nav_verb) else []
        if has_browser_kw or (has_nav_verb and bool(web_targets)):
            prof_hint = self._extract_chrome_profile_hint(goal_text)
            if not web_targets:
                if self._has_unresolved_site_intent(goal_text):
                    return []
                web_targets = ["https://www.google.com"]
            if len(web_targets) >= 2:
                return [{
                    "step_id": f"{p}1",
                    "title": f"Abrir Chrome ({prof_hint or 'perfil actual'}) en {len(web_targets)} pestañas",
                    "tool_name": "open_browser_url",
                    "arguments": {
                        "url": web_targets[0],
                        "urls": list(web_targets),
                        "profile_hint": prof_hint,
                    },
                    "expected_outcome": "Ventana única de Chrome abierta con todas las pestañas solicitadas en orden",
                    "idempotent": False,
                }]
            steps: list[dict[str, Any]] = []
            for target_url in web_targets:
                steps.append({
                    "step_id": f"{p}{len(steps) + 1}",
                    "title": f"Abrir Chrome ({prof_hint or 'perfil actual'}) en {target_url}",
                    "tool_name": "open_browser_url",
                    "arguments": {"url": target_url, "profile_hint": prof_hint},
                    "expected_outcome": "Ventana de Chrome abierta en perfil y URL solicitados",
                    "idempotent": False,
                })
            return steps

        if (
            not any(
                k in f_unq
                for k in (
                    "busca en la web",
                    "busca en internet",
                    "buscar en la web",
                    "buscar en internet",
                    "investiga en la web",
                    "investiga en internet",
                    "revisa en la web",
                    "verifica en internet",
                    "averigua en internet",
                )
            )
            and (
                bool(_ANALYZE_VERB_RE.search(f_unq))
                or any(k in f_unq for k in ("cotizacion", "precio de"))
                or bool(_MARKET_WORD_RE.search(f_non))
            )
        ):
            sym = self._extract_market_symbol(f_non, default="BTC-USD", candidates=_MARKET_SYMBOLS)
            return [{
                "step_id": f"{p}1",
                "title": f"Analizar mercado en tiempo real ({sym})",
                "tool_name": "analyze_market_ticker",
                "arguments": {"symbol": sym, "interval": "1d", "range_period": "3mo"},
                "expected_outcome": "Indicadores técnicos reales calculados",
                "idempotent": True,
            }]

        if bool(_OPEN_APP_VERB_RE.search(f_unq_no_neg)):
            f_non_no_neg = (
                _NEGATED_BROWSER_RE.sub(" ", f_non)
                if ("chrome" in f_non or "navegador" in f_non)
                else f_non
            )
            app_name = ""
            for pat, canonical in _APP_CANDIDATE_PATTERNS:
                if pat.search(f_non_no_neg):
                    app_name = canonical
                    break
            if app_name:
                return [{
                    "step_id": f"{p}1",
                    "title": f"Abrir aplicación permitida ({app_name})",
                    "tool_name": "open_application",
                    "arguments": {"app": app_name},
                    "expected_outcome": "Proceso iniciado y verificado por PID real",
                    "idempotent": False,
                }]
            if _BARE_OPEN_TARGET_RE.match(goal_text.strip()):
                return []
            target_app = _extract_clean_desktop_app_name(goal_text)
            if not target_app:
                m_app = _FALLBACK_APP_EXTRACT_RE.search(goal_text)
                target_app = (m_app.group(1).strip(" .,:;\"'") if m_app else "").strip()
            if target_app:
                return [{
                    "step_id": f"{p}1",
                    "title": f"Abrir o enfocar ({target_app})",
                    "tool_name": "open_or_focus_app",
                    "arguments": {"app_name": target_app},
                    "expected_outcome": "Ventana, carpeta o aplicación abierta en Windows",
                    "idempotent": False,
                }]
            return [{
                "step_id": f"{p}1",
                "title": "Abrir aplicación permitida (notepad.exe)",
                "tool_name": "open_application",
                "arguments": {"app": "notepad.exe"},
                "expected_outcome": "Proceso iniciado y verificado por PID real",
                "idempotent": False,
            }]

        return None

    def _plan_search_rag_and_metacognition(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        f_unq = ctx.folded_unquoted
        f_non = ctx.folded_non_url
        goal_text = ctx.goal_text
        p = ctx.step_prefix

        if any(
            k in f_unq
            for k in (
                "busca en la web",
                "busca en internet",
                "buscar en la web",
                "buscar en internet",
                "investiga en la web",
                "investiga en internet",
                "revisa en la web",
                "verifica en internet",
                "averigua en internet",
            )
        ):
            clean_q = re.sub(
                r"^(?:por\s+favor\s+)?(?:(?:nova|jarvis)[,\s]+)?(?:busca|buscar|investiga|investigar|revisa|revisar|verifica|verificar|averigua|averiguar)\s+(?:en\s+(?:la\s+)?(?:web|internet)\s+)?(?:sobre|acerca\s+de|si\s+existe)?\s*",
                "",
                goal_text.strip(),
                flags=re.IGNORECASE,
            ).strip(" ?¿¡!.,")
            return [{
                "step_id": f"{p}1",
                "title": f"Investigar en la web ({(clean_q or goal_text)[:36]})",
                "tool_name": "web_search",
                "arguments": {"query": clean_q or goal_text, "max_results": 6},
                "expected_outcome": "Resultados web en vivo con fuentes verificadas",
                "idempotent": True,
            }]

        if any(k in f_non for k in ("memoria", "recuerda", "busca en mis documentos", "informe")) or bool(
            _RAG_WORD_RE.search(f_non)
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Buscar evidencia en memoria y documentos indexados",
                "tool_name": "search_rag_memory",
                "arguments": {"query": goal_text},
                "expected_outcome": "Fragmentos recuperados con citas y puntajes reales",
                "idempotent": True,
            }]

        if any(
            k in f_unq
            for k in (
                "meta-evalua",
                "meta evalua",
                "metaevalua",
                "capacidad de meta",
                "que opinas",
                "tu opinion",
                "opinion propia",
                "criterio propio",
                "dame tu criterio",
                "toma una decision",
                "que decidirias",
                "que harias tu",
                "tu postura",
            )
        ):
            return [{
                "step_id": f"{p}1",
                "title": "Evaluar consistencia lógica, evidencia y criterio propio",
                "tool_name": "reflective_meta_evaluate_and_decide",
                "arguments": {"topic_or_question": goal_text},
                "expected_outcome": "Opinión razonada, decisión y contrapesos evaluados",
                "idempotent": True,
            }]

        return None

    def _plan_screen_guidance(self, ctx: _ClauseContext) -> list[dict[str, Any]] | None:
        guidance = parse_screen_guidance_request(ctx.goal_text)
        if guidance is None:
            return None
        p = ctx.step_prefix
        if guidance.get("action") == "clear":
            return [{
                "step_id": f"{p}1",
                "title": "Limpiar guías visuales de la pantalla",
                "tool_name": "guide_on_screen",
                "arguments": {"action": "clear"},
                "expected_outcome": "Anotaciones y flechas de guía eliminadas de la pantalla",
                "idempotent": True,
            }]
        if guidance.get("preferred_shape") == "note":
            note_preview = str(guidance.get("text") or "").strip()[:32]
            return [{
                "step_id": f"{p}1",
                "title": f"Escribir nota en pantalla («{note_preview}»)" if note_preview else "Escribir nota en pantalla",
                "tool_name": "guide_on_screen",
                "arguments": guidance,
                "expected_outcome": "Nota mostrada en pantalla sin mover ni clicar el mouse",
                "idempotent": True,
            }]
        return [{
            "step_id": f"{p}1",
            "title": "Señalar visualmente en pantalla (modo guía Skydive)",
            "tool_name": "guide_on_screen",
            "arguments": guidance,
            "expected_outcome": "Anotaciones de guía mostradas en pantalla sin mover el mouse",
            "idempotent": True,
        }]

    def _plan_single_clause(self, goal_text: str, *, step_prefix: str = "s") -> list[dict[str, Any]]:
        """Deterministic intent extraction dispatched through cohesive domain helpers in strict priority order."""
        if is_pure_consultation_request(goal_text):
            return []
        ctx = self._build_clause_context(goal_text, step_prefix=step_prefix)
        for domain_planner in (
            self._plan_screen_guidance,
            self._plan_social_and_active_tab,
            self._plan_hermes_and_subagents,
            self._plan_cognitive_and_self_improvement,
            self._plan_evolution_and_learning,
            self._plan_video_meetings,
            self._plan_google_flow_anime,
            self._plan_visual_cursor_and_web_automation,
            self._plan_vision_files_and_documents,
            self._plan_system_and_laptop_control,
            self._plan_trading_and_finance,
            self._plan_browser_and_apps,
            self._plan_search_rag_and_metacognition,
        ):
            matched = domain_planner(ctx)
            if matched is not None:
                return _filter_negated_steps(goal_text, matched)
        return []

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 2.0,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        m_goal = re.search(r"^OBJETIVO DEL USUARIO:\s*(.+)$", prompt, flags=re.MULTILINE)
        m_msg = re.search(r"^MENSAJE ACTUAL DEL USUARIO:\s*(.+)$", prompt, flags=re.MULTILINE)
        goal_text = (m_msg.group(1).strip() if m_msg else (m_goal.group(1).strip() if m_goal else prompt.strip()))
        steps, _complete = self._plan_clauses(goal_text)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if json_schema is not None:
            return {
                "ok": True,
                "provider": self.name,
                "model": "deterministic-planner-v2",
                "latency_ms": round(elapsed_ms, 2),
                "json": {"goal": goal_text, "steps": steps},
                "text": json.dumps({"goal": goal_text, "steps": steps}, ensure_ascii=False),
                "tokens": 0,
            }

        low_goal = goal_text.lower()
        asks_opinion_or_reason = any(
            k in low_goal
            for k in (
                "?", "opina", "opinión", "opinion", "piensas", "crees", "decid", "recomiend",
                "criterio", "postura", "conviene", "mejor", "evalúa", "evalua", "razona", "meta",
            )
        )
        if asks_opinion_or_reason:
            from jarvis.intelligence.metacognition import ReflexiveMetaReasoner

            m_notes = [line.strip("- ").strip() for line in prompt.splitlines() if line.strip().startswith("- ")][:4]
            decision = ReflexiveMetaReasoner().evaluate_and_decide(
                goal_text,
                context_notes=m_notes or None,
            )
            reply = str(decision.get("opinion_statement_es") or "")
        else:
            reply = (
                "Modo local offline activo. Puedo diagnosticar tu hardware, operar archivos en el workspace, "
                "buscar en tu memoria RAG, evaluar decisiones con criterio propio y gestionar aplicaciones autorizadas."
            )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "ok": True,
            "provider": self.name,
            "model": "deterministic-planner-v2",
            "latency_ms": round(elapsed_ms, 2),
            "text": reply,
            "tokens": 0,
        }


class _LazyHttpClientMixin:
    """Delays creating `httpx.Client` (and loading Windows SSL roots) until first HTTP call."""

    _http_client: httpx.Client | None = None
    _http_timeout: float = 12.0

    @property
    def _http(self) -> httpx.Client:
        if self._http_client is None:
            self._http_client = httpx.Client(
                timeout=self._http_timeout,
                limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
            )
        return self._http_client

    def close(self) -> None:
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass
            self._http_client = None


class GeminiProvider(_LazyHttpClientMixin):
    """Google Gemini API provider using the Interactions API (`v1/interactions`, with optional Google Search grounding)."""

    name = "gemini"
    kind = "cloud"
    supports_web_search = True

    def __init__(
        self,
        *,
        secrets: SecretStore,
        model: str,
        api_base: str = "https://generativelanguage.googleapis.com",
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._secrets = secrets
        self.model = model
        self.api_base = api_base.rstrip("/")
        self._metrics = metrics
        self._http_client = None
        self._http_timeout = 12.0

    def is_available(self) -> bool:
        return bool(self._secrets.get_secret("GEMINI_API_KEY"))

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 12.0,
        enable_web_search: bool = False,
        model: str | None = None,
        thinking_level: str | None = None,
    ) -> dict[str, Any]:
        api_key = self._secrets.get_secret("GEMINI_API_KEY")
        if not api_key:
            return {"ok": False, "error": "GEMINI_API_KEY no configurada"}

        t0 = time.perf_counter()
        eff_model = (model or self.model).strip() or self.model
        full_text = f"{system.strip()}\n\n{prompt}" if system.strip() else prompt
        base_payload: dict[str, Any] = {
            "model": eff_model,
            "store": False,
            "input": [{"type": "user_input", "content": [{"type": "text", "text": full_text}]}],
        }
        if thinking_level:
            lvl = str(thinking_level).strip().lower()
            if lvl in ("minimal", "low", "medium", "high"):
                base_payload["generation_config"] = {"thinking_level": lvl}
        use_search = bool(enable_web_search and json_schema is None)
        try:
            if use_search:
                grounded_payload = {**base_payload, "tools": [{"type": "google_search"}]}
                resp = self._http.post(
                    f"{self.api_base}/v1beta/interactions",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json=grounded_payload,
                    timeout=timeout_s,
                )
                if resp.status_code != 200:
                    resp = self._http.post(
                        f"{self.api_base}/v1/interactions",
                        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                        json=base_payload,
                        timeout=timeout_s,
                    )
            else:
                resp = self._http.post(
                    f"{self.api_base}/v1/interactions",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json=base_payload,
                    timeout=timeout_s,
                )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if self._metrics:
                self._metrics.record_latency("llm.gemini", elapsed_ms)
            if resp.status_code != 200:
                return _build_http_error_result(resp)

            data = resp.json()
            out_txt = ""
            citations: list[dict[str, str]] = []
            seen_cit_urls: set[str] = set()
            used_search_step = False
            for step in data.get("steps") or []:
                if step.get("type") in ("google_search_call", "google_search_result"):
                    used_search_step = True
                if step.get("type") == "model_output":
                    for c in step.get("content") or []:
                        if c.get("type") == "text":
                            out_txt += c.get("text", "")
                            for ann in c.get("annotations") or []:
                                if isinstance(ann, dict) and ann.get("url"):
                                    u = str(ann["url"]).strip()
                                    if u and u not in seen_cit_urls:
                                        seen_cit_urls.add(u)
                                        citations.append({"title": str(ann.get("title") or u), "url": u})

            parsed_json = None
            if json_schema is not None and out_txt:
                m = re.search(r"\{.*\}", out_txt, flags=re.DOTALL)
                if m:
                    try:
                        parsed_json = json.loads(m.group(0))
                    except Exception:
                        parsed_json = None

            return {
                "ok": bool(out_txt.strip()),
                "provider": self.name,
                "model": eff_model,
                "latency_ms": round(elapsed_ms, 2),
                "text": out_txt.strip(),
                "json": parsed_json,
                "citations": citations,
                "web_grounded": bool(citations or used_search_step),
                "tokens": 0,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Error de conexión Gemini: {type(exc).__name__}"}

    def generate_stream(
        self,
        prompt: str,
        *,
        system: str = "",
        on_chunk: Callable[[str, str], Any] | None = None,
        enable_web_search: bool = False,
        timeout_s: float = 15.0,
        model: str | None = None,
        thinking_level: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Streams Gemini tokens incrementally via `:streamGenerateContent?alt=sse` with seamless fallback."""
        api_key = self._secrets.get_secret("GEMINI_API_KEY")
        if not api_key:
            return {"ok": False, "error": "GEMINI_API_KEY no configurada"}

        t0 = time.perf_counter()
        eff_model = (model or self.model).strip() or self.model

        def _fallback() -> dict[str, Any]:
            if callable(cancel_check) and cancel_check():
                return {
                    "ok": False,
                    "cancelled": True,
                    "provider": self.name,
                    "model": eff_model,
                    "error": "Cancelado por el usuario",
                }
            res = self.generate(
                prompt,
                system=system,
                timeout_s=timeout_s,
                enable_web_search=enable_web_search,
                model=eff_model,
                thinking_level=thinking_level,
            )
            if res.get("ok"):
                final_txt = str(res.get("text") or "").strip()
                lat = float(res.get("latency_ms") or round((time.perf_counter() - t0) * 1000.0, 2))
                if final_txt and callable(on_chunk) and not (callable(cancel_check) and cancel_check()):
                    try:
                        on_chunk(final_txt, final_txt)
                    except Exception:
                        pass
                return {
                    **res,
                    "ttft_ms": round(float(res.get("ttft_ms") or lat), 2),
                    "streamed": False,
                }
            return res

        if enable_web_search:
            return _fallback()

        gen_cfg: dict[str, Any] = {"temperature": 0.2}
        eff_lvl = str(thinking_level or "").strip().lower()
        model_low = eff_model.lower()
        if eff_lvl == "minimal" and ("flash" in model_low or "lite" in model_low):
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        if system.strip():
            payload["systemInstruction"] = {"parts": [{"text": system.strip()}]}

        url = f"{self.api_base}/v1beta/models/{eff_model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}

        acc_parts: list[str] = []
        ttft_ms: float | None = None
        cancelled = False
        stream_http_failed = False

        try:
            with self._http.stream(
                "POST",
                url,
                headers=headers,
                json=payload,
                timeout=timeout_s,
            ) as resp:
                if int(getattr(resp, "status_code", 0) or 0) != 200:
                    stream_http_failed = True
                else:
                    for raw_line in resp.iter_lines():
                        if callable(cancel_check) and cancel_check():
                            cancelled = True
                            break
                        line = (
                            raw_line.decode("utf-8", errors="replace")
                            if isinstance(raw_line, (bytes, bytearray))
                            else str(raw_line)
                        ).strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            chunk_obj = json.loads(data_str)
                        except Exception:
                            continue
                        if not isinstance(chunk_obj, dict):
                            continue
                        cands = chunk_obj.get("candidates")
                        if not isinstance(cands, list) or not cands:
                            continue
                        first_cand = cands[0] if isinstance(cands[0], dict) else {}
                        content = first_cand.get("content") if isinstance(first_cand.get("content"), dict) else {}
                        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
                        delta_pieces: list[str] = []
                        for part in parts:
                            if not isinstance(part, dict):
                                continue
                            if part.get("thought") is True:
                                continue
                            ptype = str(part.get("type") or "").strip().lower()
                            if ptype in ("thought", "thinking", "reasoning"):
                                continue
                            txt = part.get("text")
                            if isinstance(txt, str) and txt:
                                delta_pieces.append(txt)
                        if not delta_pieces:
                            continue
                        delta = "".join(delta_pieces)
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        acc_parts.append(delta)
                        acc_text = "".join(acc_parts)
                        if callable(on_chunk) and not (callable(cancel_check) and cancel_check()):
                            try:
                                on_chunk(delta, acc_text)
                            except Exception:
                                pass
        except Exception:
            if not acc_parts:
                return _fallback()

        if cancelled:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "ok": False,
                "cancelled": True,
                "provider": self.name,
                "model": eff_model,
                "latency_ms": elapsed_ms,
                "ttft_ms": ttft_ms if ttft_ms is not None else elapsed_ms,
                "text": "".join(acc_parts).strip(),
                "streamed": bool(acc_parts),
                "error": "Cancelado por el usuario",
            }

        final_text = "".join(acc_parts).strip()
        if stream_http_failed or not final_text:
            return _fallback()

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        eff_ttft = round(ttft_ms if ttft_ms is not None else elapsed_ms, 2)
        if self._metrics:
            self._metrics.record_latency("llm.gemini", elapsed_ms)
            self._metrics.record_latency("llm.gemini.ttft", eff_ttft)
        return {
            "ok": True,
            "provider": self.name,
            "model": eff_model,
            "latency_ms": elapsed_ms,
            "ttft_ms": eff_ttft,
            "text": final_text,
            "json": None,
            "citations": [],
            "web_grounded": False,
            "streamed": True,
            "chunks": len(acc_parts),
            "tokens": 0,
        }


class OpenAICompatibleProvider(_LazyHttpClientMixin):
    """Adapter for local OpenAI-compatible servers (Ollama/LM Studio/llama.cpp) or OpenAI API."""

    name = "openai_compatible"
    kind = "cloud"

    def __init__(
        self,
        *,
        secrets: SecretStore,
        api_base: str = "http://127.0.0.1:11434/v1",
        model: str = "local-default",
    ) -> None:
        self._secrets = secrets
        self.api_base = api_base.rstrip("/")
        try:
            parsed = urllib.parse.urlsplit(self.api_base)
            host = parsed.hostname or ""
            self.kind = "local" if parsed.scheme in ("http", "https") and host in ("localhost", "127.0.0.1", "::1") and parsed.username is None and parsed.password is None else "cloud"
        except ValueError:
            self.kind = "cloud"
        self.model = model
        self._http_client = None
        self._http_timeout = 12.0

    def is_available(self) -> bool:
        if self.kind == "local":
            try:
                parsed = urllib.parse.urlsplit(self.api_base)
                return _is_port_open(parsed.hostname or "127.0.0.1", parsed.port or (443 if parsed.scheme == "https" else 80), timeout=0.2)
            except Exception:
                return False
        return bool(self._secrets.get_secret("OPENAI_API_KEY"))

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        if not self.is_available():
            return {"ok": False, "error": "Endpoint OpenAI-compatible no disponible"}

        t0 = time.perf_counter()
        headers = {"Content-Type": "application/json"}
        key = self._secrets.get_secret("OPENAI_API_KEY")
        if key:
            headers["Authorization"] = f"Bearer {key}"

        messages = []
        if system.strip():
            messages.append({"role": "system", "content": system.strip()})
        messages.append({"role": "user", "content": prompt})

        try:
            r = self._http.post(
                f"{self.api_base}/chat/completions",
                headers=headers,
                json={"model": self.model, "messages": messages, "temperature": 0.2},
                timeout=timeout_s,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return _build_http_error_result(r)
            data = r.json()
            text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            parsed = None
            if json_schema is not None:
                m = re.search(r"\{.*\}", text, flags=re.DOTALL)
                if m:
                    try:
                        parsed = json.loads(m.group(0))
                    except Exception:
                        parsed = None
            return {
                "ok": bool(text),
                "provider": self.name,
                "model": self.model,
                "latency_ms": round(elapsed_ms, 2),
                "text": text,
                "json": parsed,
                "tokens": int((data.get("usage") or {}).get("total_tokens") or 0),
            }
        except Exception as exc:
            return {"ok": False, "error": f"Error OpenAI-compatible: {type(exc).__name__}"}


class AnthropicProvider(_LazyHttpClientMixin):
    """Configurable Anthropic Messages API adapter (explicit degradation if key missing)."""

    name = "anthropic"
    kind = "cloud"

    def __init__(self, *, secrets: SecretStore, model: str = "claude-haiku-4-5") -> None:
        self._secrets = secrets
        self.model = model
        self._http_client = None
        self._http_timeout = 12.0

    def is_available(self) -> bool:
        return bool(self._secrets.get_secret("ANTHROPIC_API_KEY"))

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        key = self._secrets.get_secret("ANTHROPIC_API_KEY")
        if not key:
            return {"ok": False, "error": "ANTHROPIC_API_KEY no configurada"}
        t0 = time.perf_counter()
        try:
            r = self._http.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.model,
                    "max_tokens": 1024,
                    "system": system.strip() or "Eres NOVA.",
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=timeout_s,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return _build_http_error_result(r)
            blocks = r.json().get("content") or []
            text = " ".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
            return {"ok": bool(text), "provider": self.name, "model": self.model, "latency_ms": round(elapsed_ms, 2), "text": text}
        except Exception as exc:
            return {"ok": False, "error": f"Error Anthropic: {type(exc).__name__}"}


class OpenCodeProvider:
    """Adapter for installed official OpenCode CLI (`opencode/seaglass-alpha-free#low`) via ephemeral local server."""

    name = "opencode"
    kind = "hybrid_cli"

    def __init__(self, workdir: Path, model: str = "opencode/seaglass-alpha-free#low") -> None:
        self.workdir = workdir
        self.model = model
        self.bin = next((str(c) for c in OPENCODE_CLI_CANDIDATES if c.exists()), None)
        self._password = secrets.token_urlsafe(24)
        self._port: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None

    def is_available(self) -> bool:
        return bool(self.bin)

    def _ensure_server(self) -> int | None:
        if not self.bin:
            return None
        if self._proc and self._proc.poll() is None and self._port and _is_port_open("127.0.0.1", self._port):
            return self._port
        port = _pick_free_port()
        env = dict(os.environ)
        env["OPENCODE_SERVER_PASSWORD"] = self._password
        env["OPENCODE_PASSWORD"] = self._password
        try:
            self._proc = subprocess.Popen(
                [self.bin, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=str(self.workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            deadline = time.time() + 10.0
            while time.time() < deadline:
                if _is_port_open("127.0.0.1", port):
                    self._port = port
                    return port
                time.sleep(0.2)
        except Exception:
            pass
        return None

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 45.0,
    ) -> dict[str, Any]:
        if not self.bin:
            return {"ok": False, "error": "opencode-cli.exe no encontrado"}
        port = self._ensure_server()
        env = dict(os.environ)
        env["OPENCODE_SERVER_PASSWORD"] = self._password
        env["OPENCODE_PASSWORD"] = self._password
        cmd = [self.bin]
        if port:
            cmd.extend(["--server", f"http://127.0.0.1:{port}"])
        else:
            cmd.append("--standalone")
        cmd.extend(["run", "-m", self.model, "--archived", "--auto", "--format", "json", prompt])

        t0 = time.perf_counter()
        try:
            p = subprocess.run(
                cmd,
                cwd=str(self.workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            texts: list[str] = []
            for line in (p.stdout or "").splitlines():
                line = line.strip()
                if line.startswith("{"):
                    try:
                        ev = json.loads(line)
                        if ev.get("type") == "text":
                            txt = (ev.get("part") or {}).get("text")
                            if txt:
                                texts.append(txt)
                    except Exception:
                        pass
            joined = " ".join(texts).strip()
            return {"ok": bool(joined), "provider": self.name, "model": self.model, "latency_ms": round(elapsed_ms, 2), "text": joined}
        except Exception as exc:
            return {"ok": False, "error": f"Error OpenCode CLI: {type(exc).__name__}"}

    def shutdown(self) -> None:
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except Exception:
                pass
