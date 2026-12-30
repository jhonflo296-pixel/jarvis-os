from __future__ import annotations

import ctypes
import html
import inspect
import ipaddress
import os
import re
import unicodedata
import urllib.parse
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.browser import (
    _analyze_page_playwright,
    _normalize_search_result_url,
    _strip_html_tags,
    _web_search_fast_http,
    open_url_in_existing_chrome_window,
)
from jarvis.tools.registry import InMemoryToolRegistry
from jarvis.tools.windows_control import (
    _IGNORED_INTERACTIVE_WINDOW_MARKERS,
    _focus_hwnd_win32,
    focus_window_by_query,
    list_interactive_windows,
)

MAX_FETCH_TIMEOUT_S = 4.5
MAX_FETCH_BYTES = 120 * 1024  # 120 KB hard cap per fetched page
MAX_PAGES_TO_FETCH = 2
MAX_ACTION_STEPS = 6
MIN_ACTION_STEPS = 3

_EXTRA_IGNORED_WINDOW_MARKERS: tuple[str, ...] = (
    "skydive",
    "nova agent —",
    "nova —",
    "nova -",
    "jarvis —",
    "jarvis -",
    "overlay",
    "pizarra",
)

_BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".localdomain",
)

_BLOCKED_EXACT_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata",
    }
)

_SPAM_AND_SHORTENER_DOMAINS = frozenset(
    {
        "googleadservices.com",
        "doubleclick.net",
        "googlesyndication.com",
        "bit.ly",
        "tinyurl.com",
        "t.co",
        "ow.ly",
        "rb.gy",
        "is.gd",
        "linktr.ee",
        "goo.gl",
        "adf.ly",
        "shorturl.at",
    }
)

_SUSPICIOUS_TLDS = frozenset({".xyz", ".top", ".click", ".buzz", ".tk", ".ml", ".ga", ".cf", ".gq", ".icu"})

_REDIRECT_OR_AD_URL_MARKERS: tuple[str, ...] = (
    "/aclick",
    "/ads/",
    "adurl=",
    "doubleclick",
    "duckduckgo.com/y.js",
    "bing.com/aclick",
    "google.com/aclk",
)

_AUTHORITATIVE_HOST_PREFIXES: tuple[str, ...] = (
    "docs.",
    "doc.",
    "developer.",
    "developers.",
    "support.",
    "help.",
    "learn.",
    "guide.",
    "guides.",
    "kb.",
    "wiki.",
)

_AUTHORITATIVE_PATH_MARKERS: tuple[str, ...] = (
    "/docs",
    "/doc/",
    "/documentation",
    "/guide",
    "/guides",
    "/help",
    "/support",
    "/tutorial",
    "/setup",
    "/getting-started",
    "/install",
    "/desktop",
    "/connect",
    "/integration",
    "/troubleshoot",
    "/kb/",
    "/faq",
)

_AUTHORITATIVE_DOMAINS = frozenset(
    {
        "antigravity.google",
        "ai.google.dev",
        "support.google.com",
        "developers.google.com",
        "cloud.google.com",
        "developers.cloudflare.com",
        "support.cloudflare.com",
        "learn.microsoft.com",
        "support.microsoft.com",
        "code.visualstudio.com",
        "github.com",
        "docs.github.com",
        "help.openai.com",
        "platform.openai.com",
        "docs.python.org",
        "developer.mozilla.org",
        "stackoverflow.com",
        "superuser.com",
        "serverfault.com",
    }
)

_LOW_VALUE_DOMAINS = frozenset(
    {
        "pinterest.com",
        "tiktok.com",
        "facebook.com",
        "instagram.com",
        "trustpilot.com",
    }
)

_BOILERPLATE_RE = re.compile(
    r"(?:cookie(?:s|\s+policy|\s+settings)?|privacy\s+policy|terms\s+of\s+(?:use|service)|"
    r"all\s+rights\s+reserved|subscribe\s+to\s+our\s+newsletter|skip\s+to\s+(?:main\s+)?content|"
    r"accept\s+all\s+cookies|pol[ií]tica\s+de\s+privacidad|todos\s+los\s+derechos\s+reservados|"
    r"aceptar\s+cookies|iniciar\s+sesi[oó]n\s+registrarse|sign\s+in\s+sign\s+up)",
    flags=re.IGNORECASE,
)

_ACTION_VERB_HINT_RE = re.compile(
    r"\b(?:open|click|select|install|download|sign\s+in|log\s+in|connect|link|enable|configure|"
    r"copy|paste|save|restart|run|navigate|go\s+to|choose|enter|add|verify|check|update|set|"
    r"abre|abrir|haz\s+clic|selecciona|instala|descarga|inicia\s+sesi[oó]n|conecta|vincula|"
    r"enlaza|activa|configura|copia|pega|guarda|reinicia|ejecuta|ve\s+a|elige|ingresa|agrega|"
    r"verifica|comprueba|actualiza|ajusta|paso\s+\d+|step\s+\d+)\b",
    flags=re.IGNORECASE,
)

_NUMBERED_PREFIX_RE = re.compile(r"^(?:(?:paso|step)\s*\d+\s*[:.\-)]\s*|\d+\s*[.)\-:]\s*|[-•*]\s+)", flags=re.IGNORECASE)

_QUERY_STOPWORDS = frozenset(
    {
        "como",
        "cómo",
        "para",
        "con",
        "del",
        "las",
        "los",
        "una",
        "uno",
        "que",
        "por",
        "desde",
        "hacia",
        "app",
        "aplicacion",
        "aplicación",
        "how",
        "the",
        "and",
        "for",
        "with",
        "from",
        "into",
        "your",
        "this",
        "that",
    }
)

_DEFAULT_HEADERS = {
    "User-Agent": "NOVA-ResearchSolver/1.0 (local-research-agent) httpx",
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
}


def _fold_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").strip().lower())
    no_acc = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_acc).strip()


def _safe_int(val: Any, default: int, *, low: int, high: int) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _publish_skydive_status(event_bus: Any, status: str) -> None:
    if event_bus is None:
        return
    publish_fn = getattr(event_bus, "publish", None)
    if not callable(publish_fn):
        return
    clean = str(status or "").strip()[:64]
    if not clean:
        return
    try:
        publish_fn("agent.skydive_bar", {"action": "status", "status": clean})
    except Exception:
        pass


def _is_ignored_origin_title(title: str) -> bool:
    low = re.sub(r"\s+", " ", (title or "").strip().lower())
    if not low:
        return True
    if any(marker in low for marker in _IGNORED_INTERACTIVE_WINDOW_MARKERS):
        return True
    if any(marker in low for marker in _EXTRA_IGNORED_WINDOW_MARKERS):
        return True
    return False


def _capture_origin_window() -> tuple[int, str]:
    """
    Captures the user's current foreground desktop window `(hwnd, title)` safely on Windows,
    skipping NOVA's own overlay/bar windows and falling back to the top interactive window.
    """
    if os.name != "nt":
        return 0, ""

    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if hwnd > 0:
            ln = int(user32.GetWindowTextLengthW(hwnd) or 0)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                title = str(buf.value or "").strip()
                if title and not _is_ignored_origin_title(title):
                    return hwnd, title
    except Exception:
        pass

    try:
        wins = list_interactive_windows(limit=15)
        for win in wins:
            title = str(win.get("title") or "").strip()
            hwnd = int(win.get("hwnd") or 0)
            if hwnd > 0 and title and not _is_ignored_origin_title(title) and not bool(win.get("minimized", False)):
                return hwnd, title
        for win in wins:
            title = str(win.get("title") or "").strip()
            hwnd = int(win.get("hwnd") or 0)
            if hwnd > 0 and title and not _is_ignored_origin_title(title):
                return hwnd, title
    except Exception:
        pass

    return 0, ""


def is_safe_research_url(url: str) -> bool:
    """
    Validates that a URL is strictly HTTPS on a public domain, rejecting localhost,
    private/loopback/link-local/raw IP addresses, credentials, ad redirects, and shorteners.
    """
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        return False
    if any(ch in raw for ch in ("\r", "\n", "\t", " ")):
        return False

    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return False

    if (parsed.scheme or "").lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        return False
    if host in _BLOCKED_EXACT_HOSTS or any(host.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        return False

    # Reject any raw IPv4 / IPv6 address (covers loopback, private RFC1918, link-local, CG-NAT, etc.)
    try:
        ipaddress.ip_address(host.strip("[]"))
        return False
    except ValueError:
        pass

    if ":" in host:
        return False
    if any(host.endswith(tld) for tld in _SUSPICIOUS_TLDS):
        return False
    for blocked in _SPAM_AND_SHORTENER_DOMAINS:
        if host == blocked or host.endswith("." + blocked):
            return False

    low_u = raw.lower()
    if any(marker in low_u for marker in _REDIRECT_OR_AD_URL_MARKERS):
        return False

    return True


def _extract_query_tokens(query: str) -> list[str]:
    folded = _fold_text(query)
    toks = [tok for tok in re.findall(r"[a-z0-9]+", folded) if len(tok) >= 3 and tok not in _QUERY_STOPWORDS]
    dedup: list[str] = []
    for tok in toks:
        if tok not in dedup:
            dedup.append(tok)
    return dedup


def _score_research_candidate(item: dict[str, Any], query_tokens: list[str]) -> int:
    url = str(item.get("url") or "").strip()
    if not is_safe_research_url(url):
        return -1

    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    host_no_www = host[4:] if host.startswith("www.") else host
    path = (parsed.path or "").lower()
    title_f = _fold_text(str(item.get("title") or ""))
    snip_f = _fold_text(str(item.get("snippet") or ""))

    score = 20
    if host_no_www in _AUTHORITATIVE_DOMAINS or any(host_no_www.endswith("." + d) for d in _AUTHORITATIVE_DOMAINS):
        score += 45
    if any(host_no_www.startswith(pref) for pref in _AUTHORITATIVE_HOST_PREFIXES):
        score += 35
    if any(marker in path for marker in _AUTHORITATIVE_PATH_MARKERS):
        score += 25
    if any(host_no_www == d or host_no_www.endswith("." + d) for d in _LOW_VALUE_DOMAINS):
        score -= 30

    for tok in query_tokens:
        if tok in host_no_www:
            score += 25
        if tok in title_f:
            score += 18
        elif tok in snip_f:
            score += 8

    if parsed.query and len(urllib.parse.parse_qsl(parsed.query)) > 3:
        score -= 10

    return max(1, score)


def _fetch_page_bounded_http(
    url: str,
    *,
    timeout_s: float = MAX_FETCH_TIMEOUT_S,
    max_bytes: int = MAX_FETCH_BYTES,
    http_client: Any = None,
) -> str:
    """Fetches a verified HTTPS page with strict timeout, byte cap (<=120 KB), and safe redirect validation."""
    cap_timeout = max(0.5, min(MAX_FETCH_TIMEOUT_S, float(timeout_s)))
    cap_bytes = max(1024, min(MAX_FETCH_BYTES, int(max_bytes)))
    current_url = url

    own_client = http_client is None
    client = http_client or httpx.Client(timeout=cap_timeout, follow_redirects=False, headers=_DEFAULT_HEADERS)
    try:
        for _hop in range(3):
            if not is_safe_research_url(current_url):
                return ""
            with client.stream("GET", current_url) as resp:
                status = int(getattr(resp, "status_code", 0) or 0)
                if status in (301, 302, 303, 307, 308):
                    location = str(resp.headers.get("location") or "").strip()
                    if not location:
                        return ""
                    next_url = urllib.parse.urljoin(current_url, location)
                    if not is_safe_research_url(next_url):
                        return ""
                    current_url = next_url
                    continue
                if status != 200:
                    return ""
                ctype = str(resp.headers.get("content-type") or "").lower()
                if ctype and not any(allowed in ctype for allowed in ("text/html", "text/plain", "application/xhtml", "application/xml")):
                    return ""
                chunks: list[bytes] = []
                received = 0
                for chunk in resp.iter_bytes():
                    if not chunk:
                        continue
                    remain = cap_bytes - received
                    if remain <= 0:
                        break
                    if len(chunk) > remain:
                        chunks.append(chunk[:remain])
                        received += remain
                        break
                    chunks.append(chunk)
                    received += len(chunk)
                raw_bytes = b"".join(chunks)
                enc = getattr(resp, "encoding", None) or "utf-8"
                try:
                    return raw_bytes.decode(enc, errors="replace")
                except LookupError:
                    return raw_bytes.decode("utf-8", errors="replace")
    finally:
        if own_client:
            try:
                client.close()
            except Exception:
                pass
    return ""


def _call_injected_fetcher(fetcher: Any, url: str, *, timeout_s: float) -> str:
    """Calls a custom test/injected fetcher flexibly and returns bounded text (<=120 KB)."""
    try:
        sig = inspect.signature(fetcher)
        params = sig.parameters
        if "timeout_s" in params:
            raw = fetcher(url, timeout_s=timeout_s)
        elif "timeout" in params:
            raw = fetcher(url, timeout=timeout_s)
        else:
            raw = fetcher(url)
    except (TypeError, ValueError):
        raw = fetcher(url)

    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace")
    if isinstance(raw, str):
        return raw[:MAX_FETCH_BYTES]
    if isinstance(raw, dict):
        if raw.get("ok") is False:
            return ""
        content = raw.get("html") or raw.get("text") or raw.get("content") or ""
        return str(content)[:MAX_FETCH_BYTES]
    status = getattr(raw, "status_code", 200)
    if isinstance(status, int) and status != 200:
        return ""
    text_attr = getattr(raw, "text", None)
    if isinstance(text_attr, str):
        return text_attr[:MAX_FETCH_BYTES]
    content_attr = getattr(raw, "content", None)
    if isinstance(content_attr, (bytes, bytearray)):
        return bytes(content_attr[:MAX_FETCH_BYTES]).decode("utf-8", errors="replace")
    return str(raw)[:MAX_FETCH_BYTES]


def _extract_structured_doc_content(raw_html: str) -> dict[str, Any]:
    """Strips scripts/styles/nav/footer and extracts title, headings, list items, and clean body text."""
    text = (raw_html or "")[:MAX_FETCH_BYTES]
    if not text.strip():
        return {"title": "", "headings": [], "list_items": [], "paragraphs": [], "plain_text": ""}

    # Remove non-content blocks first
    cleaned_html = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    cleaned_html = re.sub(
        r"<(script|style|noscript|svg|iframe|nav|footer)\b[^>]*>.*?</\1>",
        " ",
        cleaned_html,
        flags=re.IGNORECASE | re.DOTALL,
    )

    m_title = re.search(r"<title\b[^>]*>(.*?)</title>", cleaned_html, flags=re.IGNORECASE | re.DOTALL)
    page_title = _strip_html_tags(m_title.group(1)) if m_title else ""

    headings: list[str] = []
    for m in re.finditer(r"<h[1-3]\b[^>]*>(.*?)</h[1-3]>", cleaned_html, flags=re.IGNORECASE | re.DOTALL):
        h_txt = _strip_html_tags(m.group(1))
        if 4 <= len(h_txt) <= 180:
            headings.append(h_txt)
        if len(headings) >= 12:
            break

    list_items: list[str] = []
    for m in re.finditer(r"<li\b[^>]*>(.*?)</li>", cleaned_html, flags=re.IGNORECASE | re.DOTALL):
        li_txt = _strip_html_tags(m.group(1))
        if 12 <= len(li_txt) <= 240:
            list_items.append(li_txt)
        if len(list_items) >= 20:
            break

    paragraphs: list[str] = []
    for m in re.finditer(r"<p\b[^>]*>(.*?)</p>", cleaned_html, flags=re.IGNORECASE | re.DOTALL):
        p_txt = _strip_html_tags(m.group(1))
        if 20 <= len(p_txt) <= 400:
            paragraphs.append(p_txt)
        if len(paragraphs) >= 15:
            break

    # If plain text (no HTML tags), split lines cleanly as fallback items
    plain_text = _strip_html_tags(cleaned_html)
    if not headings and not list_items and not paragraphs and plain_text:
        for line in html.unescape(text).splitlines():
            clean_line = re.sub(r"\s+", " ", line).strip()
            if 12 <= len(clean_line) <= 240:
                list_items.append(clean_line)
            if len(list_items) >= 12:
                break

    return {
        "title": page_title[:160],
        "headings": headings,
        "list_items": list_items,
        "paragraphs": paragraphs,
        "plain_text": plain_text[:4000],
    }


def _sanitize_untrusted_text(text: str, *, warnings_out: list[str]) -> tuple[str, bool]:
    """
    Runs PromptInjectionGuard.detect on untrusted text, recording warnings and removing
    any sentences/clauses that contain prompt-injection attempts.
    """
    raw = re.sub(r"\s+", " ", (text or "").strip())
    if not raw:
        return "", False

    hits = PromptInjectionGuard.detect(raw)
    if not hits:
        return raw, False

    for h in hits:
        if h not in warnings_out:
            warnings_out.append(h)

    # Filter out any sentence/segment that triggers PromptInjectionGuard.detect
    safe_segments: list[str] = []
    for seg in re.split(r"(?<=[.!?;])\s+|\n+", raw):
        s_clean = seg.strip()
        if not s_clean:
            continue
        if PromptInjectionGuard.detect(s_clean):
            continue
        safe_segments.append(s_clean)

    return " ".join(safe_segments).strip(), True


def _clean_step_candidate(text: str) -> str:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    clean = _NUMBERED_PREFIX_RE.sub("", clean).strip(" -–—:;,")
    if len(clean) > 175:
        clean = clean[:172].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    return clean


def _is_valid_step_candidate(text: str) -> bool:
    if not text or len(text) < 14 or len(text) > 220:
        return False
    if _BOILERPLATE_RE.search(text):
        return False
    if PromptInjectionGuard.detect(text):
        return False
    return True


def _distill_action_steps(
    *,
    query: str,
    target_label: str,
    extracted_pages: list[dict[str, Any]],
    sources: list[dict[str, str]],
    warnings_out: list[str],
) -> tuple[list[str], bool]:
    """Distills 3..6 concise, concrete action steps from verified scraped pages and search snippets."""
    steps: list[str] = []
    seen_keys: set[str] = set()
    injection_found = False

    def _try_add(raw_cand: str, *, require_action_hint: bool = False) -> None:
        nonlocal injection_found
        if len(steps) >= MAX_ACTION_STEPS:
            return
        if PromptInjectionGuard.detect(raw_cand):
            injection_found = True
            for h in PromptInjectionGuard.detect(raw_cand):
                if h not in warnings_out:
                    warnings_out.append(h)
            return
        cleaned = _clean_step_candidate(raw_cand)
        if not _is_valid_step_candidate(cleaned):
            return
        if require_action_hint and not _ACTION_VERB_HINT_RE.search(cleaned):
            return
        key = _fold_text(cleaned)[:60]
        if not key or key in seen_keys:
            return
        if any(key in existing or existing in key for existing in seen_keys):
            return
        seen_keys.add(key)
        steps.append(cleaned)

    # 1) Prioritize explicit list items from authoritative pages
    for page in extracted_pages:
        for li in page.get("list_items") or []:
            _try_add(str(li), require_action_hint=False)

    # 2) Numbered / instructional sentences from paragraphs
    if len(steps) < MAX_ACTION_STEPS:
        for page in extracted_pages:
            for para in page.get("paragraphs") or []:
                for sent in re.split(r"(?<=[.!?])\s+", str(para)):
                    _try_add(sent, require_action_hint=True)

    # 3) Instructional headings from fetched pages
    if len(steps) < MAX_ACTION_STEPS:
        for page in extracted_pages:
            for heading in page.get("headings") or []:
                _try_add(str(heading), require_action_hint=True)

    # 4) Concrete sentences from verified search snippets
    if len(steps) < MAX_ACTION_STEPS:
        for src in sources:
            snip = str(src.get("snippet") or "")
            for sent in re.split(r"(?<=[.!?])\s+", snip):
                _try_add(sent, require_action_hint=False)

    # 5) Remaining page paragraphs (even without explicit verb match)
    if len(steps) < MIN_ACTION_STEPS:
        for page in extracted_pages:
            for para in page.get("paragraphs") or []:
                for sent in re.split(r"(?<=[.!?])\s+", str(para)):
                    _try_add(sent, require_action_hint=False)

    # 6) Ensure at least 3 concrete steps whenever we have verified sources
    if sources and len(steps) < MIN_ACTION_STEPS:
        top_title = str(sources[0].get("title") or "la documentación oficial").strip()
        app_ref = target_label or "la aplicación original"
        fallbacks = [
            f"Revisar la guía verificada «{top_title}» para los requisitos exactos de «{query}».",
            f"Volver a {app_ref} y ubicar el panel de configuración, conexión o vinculación correspondiente.",
            f"Aplicar los ajustes documentados en {app_ref} y verificar que la integración quede activa.",
        ]
        for fb in fallbacks:
            if len(steps) >= MIN_ACTION_STEPS:
                break
            _try_add(fb, require_action_hint=False)

    return steps[:MAX_ACTION_STEPS], injection_found


def _build_research_context(
    *,
    query: str,
    target_label: str,
    action_steps: list[str],
    sources: list[dict[str, str]],
    page_excerpts: list[tuple[str, str]],
    injection_detected: bool,
) -> str:
    """Formats a compact, PromptInjectionGuard-wrapped brief ready for operate_screen_and_web."""
    lines: list[str] = [f"Tema investigado: {query}"]
    if target_label:
        lines.append(f"App objetivo: {target_label}")
    if action_steps:
        lines.append("Pasos verificados:")
        for idx, st in enumerate(action_steps, start=1):
            lines.append(f"{idx}. {st}")
    if sources:
        lines.append("Fuentes HTTPS verificadas:")
        for src in sources[:4]:
            lines.append(f"- {src['title']} ({src['url']})")
    if page_excerpts:
        lines.append("Extractos sanitizados:")
        for src_url, excerpt in page_excerpts[:2]:
            if excerpt:
                lines.append(f"[{src_url}] {excerpt[:420]}")
    if injection_detected:
        lines.append("[Aviso de seguridad: se detectó y filtró texto con intento de inyección de instrucciones en el contenido web.]")

    raw_brief = "\n".join(lines).strip()
    return PromptInjectionGuard.wrap_untrusted("web_research", raw_brief)


def _interpret_bool_or_dict_ok(res: Any, *, extra_keys: tuple[str, ...] = ()) -> bool:
    if isinstance(res, bool):
        return res
    if isinstance(res, dict):
        if "ok" in res:
            return bool(res["ok"])
        for k in extra_keys:
            if res.get(k):
                return True
        return False
    return bool(res)


def _restore_focus_to_app(
    *,
    target_app: str,
    origin_hwnd: int,
    origin_title: str,
    focus_fn: Any = None,
) -> bool:
    """Cleanly brings focus back to target_app or the previously captured origin window."""
    clean_target = (target_app or "").strip()
    if focus_fn is not None:
        focus_arg: Any = clean_target or origin_title or origin_hwnd
        if not focus_arg:
            return False
        try:
            return _interpret_bool_or_dict_ok(focus_fn(focus_arg), extra_keys=("focused",))
        except Exception:
            return False

    if clean_target:
        try:
            res = focus_window_by_query(clean_target)
            if isinstance(res, dict) and bool(res.get("ok")):
                return True
        except Exception:
            pass

    if origin_hwnd > 0:
        try:
            if _focus_hwnd_win32(origin_hwnd):
                return True
        except Exception:
            pass

    if origin_title:
        try:
            res = focus_window_by_query(origin_title)
            if isinstance(res, dict) and bool(res.get("ok")):
                return True
        except Exception:
            pass

    return False


def _unwrap_untrusted_tags(text: str) -> str:
    clean = (text or "").strip()
    clean = re.sub(r'^<untrusted_data\b[^>]*>\s*', "", clean, flags=re.IGNORECASE)
    clean = re.sub(r'\s*</untrusted_data>\s*$', "", clean, flags=re.IGNORECASE)
    return clean.strip()


def _extract_playwright_fallback_doc(pw_raw: Any) -> dict[str, Any] | None:
    """Normalizes output from `playwright_fetcher` or `_analyze_page_playwright` into structured doc content."""
    if pw_raw is None:
        return None
    if isinstance(pw_raw, bytes):
        return _extract_structured_doc_content(pw_raw[:MAX_FETCH_BYTES].decode("utf-8", errors="replace"))
    if isinstance(pw_raw, str):
        return _extract_structured_doc_content(pw_raw[:MAX_FETCH_BYTES])
    if isinstance(pw_raw, dict):
        if pw_raw.get("ok") is False or pw_raw.get("blocked_by_captcha_or_auth") is True:
            return None
        if isinstance(pw_raw.get("html"), str) and pw_raw["html"].strip():
            return _extract_structured_doc_content(pw_raw["html"][:MAX_FETCH_BYTES])
        raw_text = ""
        for k in ("text", "content", "plain_text", "wrapped_text"):
            v = pw_raw.get(k)
            if isinstance(v, str) and v.strip():
                raw_text = _unwrap_untrusted_tags(v) if k == "wrapped_text" else v
                break
        doc = _extract_structured_doc_content(raw_text[:MAX_FETCH_BYTES]) if raw_text else {
            "title": "",
            "headings": [],
            "list_items": [],
            "paragraphs": [],
            "plain_text": "",
        }
        pw_title = str(pw_raw.get("title") or "").strip()[:160]
        if pw_title and not doc["title"]:
            doc["title"] = pw_title
        pw_headings = [
            _strip_html_tags(str(h))
            for h in (pw_raw.get("headings") or [])
            if 4 <= len(_strip_html_tags(str(h))) <= 180
        ][:12]
        if pw_headings and not doc["headings"]:
            doc["headings"] = pw_headings
        if not doc["plain_text"] and pw_headings:
            doc["plain_text"] = " ".join(pw_headings)[:4000]
        return doc
    return None


def _call_playwright_fetcher(playwright_fetcher: Any, url: str) -> dict[str, Any] | None:
    try:
        raw = playwright_fetcher(url)
    except Exception:
        return None
    return _extract_playwright_fallback_doc(raw)


def _has_readable_doc_content(doc: dict[str, Any] | None) -> bool:
    if not isinstance(doc, dict):
        return False
    plain = str(doc.get("plain_text") or "").strip()
    if len(plain) >= 20:
        return True
    return bool(doc.get("headings") or doc.get("list_items") or doc.get("paragraphs"))


def _publish_skydive_sources(event_bus: Any, sources: list[dict[str, str]], summary_es: str) -> None:
    if not sources or event_bus is None:
        return
    publish_fn = getattr(event_bus, "publish", None)
    if not callable(publish_fn):
        return
    try:
        publish_fn(
            "agent.skydive_bar",
            {
                "action": "sources",
                "sources": [{"title": s["title"], "url": s["url"]} for s in sources[:4]],
                "summary": summary_es,
            },
        )
    except Exception:
        pass


def research_topic_for_task(
    query: str,
    *,
    target_app: str = "",
    open_in_chrome: bool = False,
    return_to_origin: bool = True,
    max_sources: int = 4,
    allow_network: bool = True,
    allow_playwright_fallback: bool = True,
    fetcher: Any = None,
    playwright_fetcher: Any = None,
    search_fn: Any = None,
    focus_fn: Any = None,
    opener_fn: Any = None,
    event_bus: Any = None,
) -> dict[str, Any]:
    """
    OpenAI Skydive 'Research-First, Then Return to Your App & Execute' workflow:
    1) Captures the user's current foreground desktop window (skipping NOVA overlays).
    2) Searches authoritative docs/guides via fast HTTP search, strictly filtering to safe HTTPS URLs.
    3) Fetches and strips top 1..2 authoritative pages (<=4.5s, <=120 KB) and sanitizes/wraps all
       web text through PromptInjectionGuard so untrusted pages cannot hijack NOVA.
    4) Optionally opens the single top verified HTTPS doc in the existing Chrome window without
       spawning duplicate windows, then automatically returns focus to target_app or origin window.
    """
    q_clean = re.sub(r"\s+", " ", (query or "").strip())
    clean_target_app = re.sub(r"\s+", " ", (target_app or "").strip())
    lim = _safe_int(max_sources, 4, low=1, high=8)

    # 1. Capture origin window BEFORE any web/Chrome lookup
    origin_hwnd, origin_title = _capture_origin_window()
    effective_target_label = clean_target_app or origin_title

    if not q_clean:
        return {
            "ok": False,
            "query": "",
            "target_app": clean_target_app,
            "summary_es": "No se indicó un tema o consulta técnica para investigar.",
            "action_steps": [],
            "sources": [],
            "opened_in_chrome": False,
            "returned_to_app": False,
            "origin_window_title": origin_title,
            "origin_hwnd": origin_hwnd,
            "top_url": "",
            "pages_fetched": 0,
            "grounding_quality": "empty",
            "playwright_fallback_used": False,
            "rejected_urls_count": 0,
            "prompt_injection_detected": False,
            "injection_warnings": [],
            "research_context": "",
            "error": "Consulta de investigación vacía.",
        }

    _publish_skydive_status(event_bus, "Investigando en la web…")

    # 2. Fast multi-source web search
    raw_results: list[dict[str, Any]] = []
    search_error = ""
    if search_fn is not None:
        try:
            sr = search_fn(q_clean, max_results=max(6, lim * 2))
        except TypeError:
            sr = search_fn(q_clean)
        except Exception as exc:
            sr = {}
            search_error = type(exc).__name__
        if isinstance(sr, dict):
            raw_results = [r for r in (sr.get("results") or []) if isinstance(r, dict)]
        elif isinstance(sr, list):
            raw_results = [r for r in sr if isinstance(r, dict)]
    elif allow_network:
        sr = _web_search_fast_http(q_clean, max_results=max(6, lim * 2), timeout_s=min(4.0, MAX_FETCH_TIMEOUT_S))
        if isinstance(sr, dict):
            raw_results = [r for r in (sr.get("results") or []) if isinstance(r, dict)]
            search_error = str(sr.get("error") or "")
    else:
        search_error = "allow_network=False"

    # Filter strictly to safe HTTPS URLs and rank by authority + query relevance
    query_tokens = _extract_query_tokens(q_clean)
    ranked: list[tuple[int, int, dict[str, Any]]] = []
    seen_urls: set[str] = set()
    rejected_urls_count = 0

    for idx, item in enumerate(raw_results):
        raw_url = str(item.get("url") or "").strip()
        if not is_safe_research_url(raw_url):
            rejected_urls_count += 1
            continue
        norm_url = _normalize_search_result_url(raw_url)
        if not norm_url or norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)
        score = _score_research_candidate(item, query_tokens)
        if score <= 0:
            rejected_urls_count += 1
            continue
        ranked.append((score, -idx, item))

    ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    selected_items = [entry[2] for entry in ranked[:lim]]

    injection_warnings: list[str] = []
    prompt_injection_detected = False
    clean_sources: list[dict[str, str]] = []

    for item in selected_items:
        url = str(item.get("url") or "").strip()
        raw_title = _strip_html_tags(str(item.get("title") or "")) or urllib.parse.urlparse(url).hostname or url
        raw_snip = _strip_html_tags(str(item.get("snippet") or ""))

        safe_title, inj_t = _sanitize_untrusted_text(raw_title, warnings_out=injection_warnings)
        safe_snip, inj_s = _sanitize_untrusted_text(raw_snip, warnings_out=injection_warnings)
        if inj_t or inj_s:
            prompt_injection_detected = True

        clean_sources.append(
            {
                "title": (safe_title or urllib.parse.urlparse(url).hostname or "Fuente verificada")[:160],
                "url": url,
                "snippet": safe_snip[:280],
            }
        )

    # 3. Bounded fetch + clean HTML stripping from top 1..2 authoritative pages
    #    with optional Playwright JS-rendering fallback on empty/JS-shell/403/503 responses.
    extracted_pages: list[dict[str, Any]] = []
    page_excerpts: list[tuple[str, str]] = []
    pages_fetched = 0
    playwright_fallback_used = False

    for src in clean_sources[:MAX_PAGES_TO_FETCH]:
        src_url = src["url"]
        raw_page_html = ""
        try:
            if fetcher is not None:
                raw_page_html = _call_injected_fetcher(fetcher, src_url, timeout_s=MAX_FETCH_TIMEOUT_S)
            elif allow_network:
                raw_page_html = _fetch_page_bounded_http(src_url, timeout_s=MAX_FETCH_TIMEOUT_S, max_bytes=MAX_FETCH_BYTES)
        except Exception:
            raw_page_html = ""

        doc = _extract_structured_doc_content(raw_page_html) if raw_page_html else {
            "title": "",
            "headings": [],
            "list_items": [],
            "paragraphs": [],
            "plain_text": "",
        }
        plain_len = len(str(doc.get("plain_text") or "").strip())

        if allow_playwright_fallback and (not raw_page_html or plain_len < 80):
            pw_doc: dict[str, Any] | None = None
            if playwright_fetcher is not None:
                pw_doc = _call_playwright_fetcher(playwright_fetcher, src_url)
            elif allow_network and fetcher is None:
                pw_doc = _call_playwright_fetcher(_analyze_page_playwright, src_url)
            if pw_doc is not None and _has_readable_doc_content(pw_doc):
                pw_plain_len = len(str(pw_doc.get("plain_text") or "").strip())
                if pw_plain_len > plain_len:
                    doc = pw_doc
                    playwright_fallback_used = True

        if not _has_readable_doc_content(doc):
            continue

        pages_fetched += 1

        # Scan full plain text with PromptInjectionGuard before trusting any excerpt
        safe_plain, inj_plain = _sanitize_untrusted_text(doc["plain_text"], warnings_out=injection_warnings)
        if inj_plain:
            prompt_injection_detected = True

        extracted_pages.append(doc)
        if safe_plain:
            page_excerpts.append((src_url, safe_plain[:600]))

    has_readable_snippets = any(bool(str(s.get("snippet") or "").strip()) for s in clean_sources)
    if pages_fetched > 0 and clean_sources:
        grounding_quality = "full"
    elif clean_sources and has_readable_snippets:
        grounding_quality = "snippet_only"
    else:
        grounding_quality = "empty"

    # 4. Distill concise actionable steps + research_context (NEVER fabricate steps when grounding is empty)
    if grounding_quality == "empty":
        action_steps: list[str] = []
    else:
        action_steps, inj_steps = _distill_action_steps(
            query=q_clean,
            target_label=effective_target_label,
            extracted_pages=extracted_pages,
            sources=clean_sources,
            warnings_out=injection_warnings,
        )
        if inj_steps:
            prompt_injection_detected = True

    top_url = clean_sources[0]["url"] if clean_sources else ""
    ok = grounding_quality in ("full", "snippet_only")

    # 5. Optional live Chrome viewing (single verified HTTPS URL in existing Chrome window)
    opened_in_chrome = False
    if open_in_chrome and top_url and is_safe_research_url(top_url):
        try:
            if opener_fn is not None:
                open_res = opener_fn(top_url)
                opened_in_chrome = _interpret_bool_or_dict_ok(open_res, extra_keys=("reused_window", "opened"))
            else:
                open_res = open_url_in_existing_chrome_window(top_url)
                opened_in_chrome = bool(isinstance(open_res, dict) and open_res.get("reused_window"))
        except Exception:
            opened_in_chrome = False

    # 6. Automatic return-to-origin / target app focus
    returned_to_app = False
    has_return_target = bool(clean_target_app or origin_hwnd > 0 or origin_title)
    if return_to_origin and has_return_target:
        _publish_skydive_status(event_bus, "Volviendo a tu app…")
        returned_to_app = _restore_focus_to_app(
            target_app=clean_target_app,
            origin_hwnd=origin_hwnd,
            origin_title=origin_title,
            focus_fn=focus_fn,
        )

    research_context = (
        _build_research_context(
            query=q_clean,
            target_label=effective_target_label,
            action_steps=action_steps,
            sources=clean_sources,
            page_excerpts=page_excerpts,
            injection_detected=prompt_injection_detected,
        )
        if ok
        else ""
    )

    if ok:
        top_host = urllib.parse.urlparse(top_url).hostname or top_url
        parts_es = [
            f"Investigué «{q_clean}» en {len(clean_sources)} fuente(s) HTTPS verificada(s) (principal: {top_host}) "
            f"y preparé {len(action_steps)} pasos concretos."
        ]
        if grounding_quality == "snippet_only":
            parts_es.append(
                "Nota: las páginas completas no pudieron descargarse; la guía se basa solo en extractos de búsqueda (snippet_only)."
            )
        if prompt_injection_detected:
            parts_es.append("Se filtró contenido sospechoso de inyección de instrucciones en la web.")
        if returned_to_app and effective_target_label:
            parts_es.append(f"Enfoque devuelto a {effective_target_label}.")
        summary_es = " ".join(parts_es)
    elif clean_sources:
        summary_es = (
            f"Incertidumbre: se encontraron {len(clean_sources)} enlace(s) HTTPS para «{q_clean}», "
            "pero no se pudo leer contenido de las páginas ni obtener extractos legibles (grounding_quality=empty). "
            "No se inventaron pasos."
        )
    else:
        reason_es = f" ({search_error})" if search_error else ""
        summary_es = f"No se encontraron fuentes HTTPS confiables para «{q_clean}»{reason_es}."

    if clean_sources:
        _publish_skydive_sources(event_bus, clean_sources, summary_es)

    return {
        "ok": ok,
        "query": q_clean,
        "target_app": clean_target_app,
        "summary_es": summary_es,
        "action_steps": action_steps,
        "sources": clean_sources,
        "opened_in_chrome": opened_in_chrome,
        "returned_to_app": returned_to_app,
        "origin_window_title": origin_title,
        "origin_hwnd": origin_hwnd,
        "top_url": top_url,
        "pages_fetched": pages_fetched,
        "grounding_quality": grounding_quality,
        "playwright_fallback_used": playwright_fallback_used,
        "rejected_urls_count": rejected_urls_count,
        "prompt_injection_detected": prompt_injection_detected,
        "injection_warnings": injection_warnings,
        "research_context": research_context,
    }


def register_research_solver_tools(registry: InMemoryToolRegistry, *, event_bus: Any = None) -> None:
    """Registers the R0 'research_and_prepare_solution' tool for Skydive research-first execution."""

    def research_and_prepare_solution_handler(args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or args.get("topic") or "").strip()
        target_app = str(args.get("target_app") or "").strip()
        open_in_chrome = bool(args.get("open_in_chrome", False))
        raw_return = args.get("return_to_origin", True)
        return_to_origin = True if raw_return is None else bool(raw_return)
        max_sources = _safe_int(args.get("max_sources"), 4, low=1, high=8)
        raw_allow_net = args.get("allow_network", True)
        allow_network = True if raw_allow_net is None else bool(raw_allow_net)
        raw_allow_pw = args.get("allow_playwright_fallback", True)
        allow_playwright_fallback = True if raw_allow_pw is None else bool(raw_allow_pw)
        return research_topic_for_task(
            query,
            target_app=target_app,
            open_in_chrome=open_in_chrome,
            return_to_origin=return_to_origin,
            max_sources=max_sources,
            allow_network=allow_network,
            allow_playwright_fallback=allow_playwright_fallback,
            event_bus=event_bus,
        )

    def verify_research_solution(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = (
            isinstance(out, dict)
            and bool(out.get("ok"))
            and bool(out.get("sources"))
            and all(str(s.get("url") or "").startswith("https://") for s in (out.get("sources") or []) if isinstance(s, dict))
        )
        return VerificationResult(
            verified=ok,
            strategy="research_sources_verified",
            evidence={
                "sources_count": len((out or {}).get("sources") or []) if isinstance(out, dict) else 0,
                "steps_count": len((out or {}).get("action_steps") or []) if isinstance(out, dict) else 0,
                "grounding_quality": str((out or {}).get("grounding_quality") or "empty") if isinstance(out, dict) else "empty",
                "returned_to_app": bool((out or {}).get("returned_to_app", False)) if isinstance(out, dict) else False,
                "prompt_injection_detected": bool((out or {}).get("prompt_injection_detected", False))
                if isinstance(out, dict)
                else False,
            },
        )

    registry.register(
        ToolSpec(
            name="research_and_prepare_solution",
            description=(
                "Investiga rápidamente en documentación oficial HTTPS cómo resolver una tarea técnica o de "
                "integración, extrae pasos verificados y devuelve el foco a la app original del usuario."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="research_sources_verified",
            parameters_schema={
                "query": "string",
                "target_app": "string",
                "open_in_chrome": "boolean",
                "return_to_origin": "boolean",
                "max_sources": "integer",
            },
        ),
        research_and_prepare_solution_handler,
        verify_research_solution,
        untrusted_output=True,
    )
