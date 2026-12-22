from __future__ import annotations

import concurrent.futures
import ctypes
import html
import json
import os
import re
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx
import psutil

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.security.sandbox import PathSandbox, PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

CHROME_EXE = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
SW_RESTORE = 9
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002

PLATFORM_SHORTCUTS: dict[str, str] = {
    "tradingview": "https://www.tradingview.com/chart/",
    "trading": "https://www.tradingview.com/chart/",
    "binance": "https://www.binance.com",
    "google finance": "https://www.google.com/finance/",
    "yahoo finance": "https://finance.yahoo.com/",
    "investing": "https://www.investing.com/",
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "whatsapp": "https://web.whatsapp.com",
    "messenger": "https://www.messenger.com",
    "facebook": "https://www.facebook.com",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "telegram": "https://web.telegram.org",
    "x": "https://x.com/messages",
    "twitter": "https://x.com/messages",
    "discord": "https://discord.com/channels/@me",
    "linkedin": "https://www.linkedin.com/messaging/",
    "tiktok": "https://www.tiktok.com/messages",
    "threads": "https://www.threads.net",
    "reddit": "https://www.reddit.com/chat",
    "meet": "https://meet.google.com",
    "google meet": "https://meet.google.com",
    "zoom": "https://app.zoom.us/wc",
    "teams": "https://teams.microsoft.com",
    "jitsi": "https://meet.jit.si",
    "webex": "https://web.webex.com",
    "whereby": "https://whereby.com",
    "chatgpt": "https://chatgpt.com",
    "github": "https://github.com",
    "netflix": "https://www.netflix.com",
    "spotify": "https://open.spotify.com",
    "youtube music": "https://music.youtube.com",
    "soundcloud": "https://soundcloud.com",
    "vimeo": "https://vimeo.com",
    "twitch": "https://www.twitch.tv",
    "kick": "https://kick.com",
    "prime video": "https://www.primevideo.com",
    "disney+": "https://www.disneyplus.com",
    "disney plus": "https://www.disneyplus.com",
    "amazon": "https://www.amazon.com",
    "canva": "https://www.canva.com",
    "notion": "https://www.notion.so",
    "drive": "https://drive.google.com",
    "maps": "https://maps.google.com",
    "google flow": "https://labs.google/fx/tools/flow",
    "flow google": "https://labs.google/fx/tools/flow",
    "labs flow": "https://labs.google/fx/tools/flow",
    "veo flow": "https://labs.google/fx/tools/flow",
    "flow.google": "https://flow.google",
    "openrouter": "https://openrouter.ai",
    "together ai": "https://www.together.ai",
    "together.ai": "https://together.ai",
    "perplexity": "https://www.perplexity.ai",
    "deepseek": "https://chat.deepseek.com",
    "huggingface": "https://huggingface.co",
    "wikipedia": "https://es.wikipedia.org",
    "google ai studio": "https://aistudio.google.com",
    "ai studio": "https://aistudio.google.com",
    "neal.fun": "https://neal.fun",
    "you.com": "https://you.com",
    "poe.com": "https://poe.com",
    "claude.ai": "https://claude.ai",
    "cloudflare": "https://dash.cloudflare.com",
    "yunamo": "https://yunamo.com",
    "nodeloc": "https://www.nodeloc.com",
    "vercel": "https://vercel.com",
    "netlify": "https://app.netlify.com",
    "namecheap": "https://www.namecheap.com",
    "godaddy": "https://www.godaddy.com",
    "porkbun": "https://porkbun.com",
    "dynadot": "https://www.dynadot.com",
    "hostinger": "https://hpanel.hostinger.com",
    "supabase": "https://supabase.com/dashboard",
    "firebase": "https://console.firebase.google.com",
    "digitalocean": "https://cloud.digitalocean.com",
    "render": "https://dashboard.render.com",
    "railway": "https://railway.app",
}

DEFAULT_PROFILE_ALIASES: dict[str, str] = {
    "chanchito": "Profile 1",
    "cerdito": "Profile 1",
    "tu chrome": "Default",
    "predeterminado": "Default",
    "principal": "Default",
    "default": "Default",
}

_CAPTCHA_MARKERS = ("captcha", "recaptcha", "turnstile", "verify you are human", "hcaptcha")
_DISALLOWED_URL_SCHEMES = frozenset({"javascript", "vbscript", "data", "file", "about", "blob", "chrome", "edge"})
_TRACKING_QUERY_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "ref_url",
        "si",
        "spm",
        "ved",
        "usg",
    }
)

OFFICIAL_SUPPORT_PORTALS: dict[str, tuple[str, str]] = {
    "paypal": ("PayPal", "https://www.paypal.com/cshelp/personal"),
    "amazon": ("Amazon", "https://www.amazon.com/gp/help/customer/display.html"),
    "mercado libre": ("Mercado Libre", "https://www.mercadolibre.com.pe/ayuda"),
    "mercadolibre": ("Mercado Libre", "https://www.mercadolibre.com.pe/ayuda"),
    "facebook": ("Facebook", "https://www.facebook.com/help/"),
    "meta": ("Meta", "https://www.facebook.com/help/"),
    "instagram": ("Instagram", "https://help.instagram.com/"),
    "google": ("Google", "https://support.google.com/"),
    "youtube": ("YouTube", "https://support.google.com/youtube/"),
    "netflix": ("Netflix", "https://help.netflix.com/"),
    "spotify": ("Spotify", "https://support.spotify.com/"),
    "apple": ("Apple", "https://support.apple.com/"),
    "microsoft": ("Microsoft", "https://support.microsoft.com/"),
    "openai": ("OpenAI", "https://help.openai.com/"),
    "chatgpt": ("OpenAI", "https://help.openai.com/"),
    "steam": ("Steam", "https://help.steampowered.com/"),
    "uber": ("Uber", "https://help.uber.com/"),
    "rappi": ("Rappi", "https://ayuda.rappi.com/"),
    "cloudflare": ("Cloudflare", "https://support.cloudflare.com/"),
    "namecheap": ("Namecheap", "https://www.namecheap.com/support/"),
    "hostinger": ("Hostinger", "https://support.hostinger.com/"),
    "discord": ("Discord", "https://support.discord.com/"),
    "whatsapp": ("WhatsApp", "https://faq.whatsapp.com/"),
    "x": ("X", "https://help.x.com/"),
    "twitter": ("X", "https://help.x.com/"),
    "x/twitter": ("X", "https://help.x.com/"),
    "movistar": ("Movistar", "https://www.movistar.com.pe/atencion-al-cliente/ayuda"),
    "claro": ("Claro", "https://www.claro.com.pe/personas/ayuda/"),
    "entel": ("Entel", "https://www.entel.pe/ayuda/"),
    "bcp": ("BCP", "https://www.viabcp.com/ayuda-bcp"),
    "banco de credito": ("BCP", "https://www.viabcp.com/ayuda-bcp"),
    "viabcp": ("BCP", "https://www.viabcp.com/ayuda-bcp"),
    "bbva": ("BBVA", "https://www.bbva.pe/personas/ayuda.html"),
    "bbva peru": ("BBVA", "https://www.bbva.pe/personas/ayuda.html"),
    "interbank": ("Interbank", "https://interbank.pe/centro-de-ayuda"),
}

_SUPPORT_JUNK_DOMAINS = frozenset(
    {
        "wikipedia.org",
        "news.google.com",
        "google.com",
        "googleadservices.com",
        "doubleclick.net",
        "googlesyndication.com",
        "duckduckgo.com",
        "bing.com",
        "yahoo.com",
        "reddit.com",
        "quora.com",
        "youtube.com",
        "youtu.be",
        "tiktok.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "pinterest.com",
        "linkedin.com",
        "trustpilot.com",
        "pissedconsumer.com",
        "gethuman.com",
        "tuquejasuma.com",
        "reclamos.cl",
        "reclamos.pe",
        "complaintboard.com",
        "scamadviser.com",
        "sitejabber.com",
        "consumeraffairs.com",
        "blogspot.com",
        "wordpress.com",
        "medium.com",
        "sites.google.com",
        "wixsite.com",
        "bit.ly",
        "tinyurl.com",
        "t.co",
        "ow.ly",
        "rb.gy",
        "is.gd",
        "linktr.ee",
    }
)
_SUPPORT_SUSPICIOUS_TLDS = frozenset({".xyz", ".top", ".click", ".buzz", ".tk", ".ml", ".ga", ".cf", ".gq", ".icu"})
_OFFICIAL_SUPPORT_SUBDOMAINS = (
    "help.",
    "support.",
    "ayuda.",
    "soporte.",
    "faq.",
    "reclamos.",
    "atencion.",
    "clientes.",
    "contact.",
    "contacto.",
    "centroayuda.",
)
_OFFICIAL_SUPPORT_PATHS = (
    "/help",
    "/support",
    "/ayuda",
    "/soporte",
    "/reclamos",
    "/reclamaciones",
    "/libro-de-reclamaciones",
    "/contacto",
    "/contact",
    "/atencion",
    "/centro-de-ayuda",
    "/cshelp",
    "/faq",
    "/refund",
    "/reembolso",
    "/claims",
)
_SUPPORT_QUERY_STOPWORDS = frozenset(
    {
        "soporte",
        "oficial",
        "ayuda",
        "reclamos",
        "reclamo",
        "reembolso",
        "reembolsos",
        "devolucion",
        "devoluciones",
        "contacto",
        "contactar",
        "atencion",
        "cliente",
        "clientes",
        "centro",
        "portal",
        "servicio",
        "tecnico",
        "support",
        "help",
        "official",
        "refund",
        "refunds",
        "claim",
        "claims",
        "contact",
        "customer",
        "service",
        "center",
        "centre",
        "de",
        "del",
        "la",
        "el",
        "los",
        "las",
        "para",
        "por",
        "en",
        "con",
        "mi",
        "un",
        "una",
        "the",
        "for",
        "of",
        "to",
        "my",
        "a",
        "an",
    }
)
_IPV4_HOST_RE = re.compile(r"^\d+(?:\.\d+){3}$")
_SENSITIVE_FIELD_RE = re.compile(
    r"(?:pass(?:word|wd|code)?|pwd|secret|token|cvv|cvc|pin|card[\s_-]?num)",
    flags=re.IGNORECASE,
)
_EXTRACT_FORM_FIELDS_JS = """els => els.slice(0, 40).map(e => {
    const style = window.getComputedStyle ? window.getComputedStyle(e) : null;
    const rect = e.getBoundingClientRect ? e.getBoundingClientRect() : {width: 1, height: 1};
    const hidden = (e.type || '').toLowerCase() === 'hidden'
        || (style && (style.display === 'none' || style.visibility === 'hidden'))
        || (rect.width === 0 && rect.height === 0 && e.offsetParent === null);
    if (hidden) return null;
    const tag = (e.tagName || '').toLowerCase();
    const type = (e.type || '').toLowerCase();
    const id = e.id || '';
    let label = '';
    if (id) {
        const lbl = document.querySelector('label[for="' + id.replace(/"/g, '\\\\"') + '"]');
        if (lbl) label = (lbl.innerText || lbl.textContent || '').trim();
    }
    if (!label && e.closest) {
        const parentLbl = e.closest('label');
        if (parentLbl) label = (parentLbl.innerText || parentLbl.textContent || '').trim();
    }
    if (!label) {
        label = (e.getAttribute && (e.getAttribute('aria-label') || e.getAttribute('placeholder'))) || '';
    }
    if (!label && tag === 'button') {
        label = (e.innerText || e.textContent || '').trim();
    }
    const isPassword = type === 'password';
    const item = {
        tag,
        type,
        name: e.name || '',
        id,
        label: String(label || '').trim().slice(0, 120),
        placeholder: String(e.placeholder || '').slice(0, 120),
        required: Boolean(e.required),
        value: isPassword ? '' : String(e.value || '').slice(0, 200),
        visible: true,
    };
    if (type === 'checkbox' || type === 'radio') {
        item.checked = Boolean(e.checked);
    }
    if (tag === 'select' && e.options) {
        item.options = Array.from(e.options).slice(0, 25).map(o => ({
            value: String(o.value || ''),
            label: String(o.text || o.label || '').trim(),
            selected: Boolean(o.selected),
        }));
    }
    return item;
}).filter(Boolean)"""

_BROWSER_OPEN_LOCK = threading.RLock()
_RECENT_BROWSER_OPENS: dict[tuple[str, str], tuple[float, int]] = {}
_BROWSER_OPEN_DEDUP_WINDOW_S: float = 6.0
_LAST_BLANK_TAB_REUSE_TS: float = 0.0
_BLANK_TAB_REUSE_COOLDOWN_S: float = 4.0
_BLANK_NEW_TAB_MARKERS: tuple[str, ...] = ("nueva pestaña", "nueva pestana", "new tab")
_DEFAULT_SUBPROCESS_POPEN = subprocess.Popen
_DEFAULT_CTYPES_WINDLL = getattr(ctypes, "windll", None)
_DEFAULT_CHROME_EXE = CHROME_EXE
_INITIAL_LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "").strip()
_IGNORED_CHROME_PROFILES = frozenset({"system profile", "guest profile"})


def _safe_int(val: Any, default: int, *, low: int, high: int) -> int:
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _safe_timeout(val: Any, default: float = 4.5) -> float:
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    if not (parsed == parsed) or parsed in (float("inf"), float("-inf")):
        return default
    return max(0.5, min(30.0, parsed))


def reset_browser_open_state() -> None:
    """Resets recent browser open deduplication cache and blank-tab reuse cooldown (for isolated tests)."""
    global _LAST_BLANK_TAB_REUSE_TS
    with _BROWSER_OPEN_LOCK:
        _RECENT_BROWSER_OPENS.clear()
        _LAST_BLANK_TAB_REUSE_TS = 0.0


def clear_recent_browser_opens() -> None:
    """Clears the recent URL open deduplication cache and blank-tab cooldown (for isolated tests)."""
    reset_browser_open_state()


def _normalize_browser_dedupe_url(url: str) -> str:
    p = urllib.parse.urlparse((url or "").strip())
    scheme = (p.scheme or "https").lower()
    netloc = (p.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if (scheme == "https" and netloc.endswith(":443")) or (scheme == "http" and netloc.endswith(":80")):
        netloc = netloc.rsplit(":", 1)[0]
    path = (p.path or "").rstrip("/")
    query = f"?{p.query}" if p.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _chrome_local_state_path() -> Path | None:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return None
    return Path(local_app_data) / "Google" / "Chrome" / "User Data" / "Local State"


def list_chrome_profiles() -> dict[str, dict[str, str]]:
    local_state = _chrome_local_state_path()
    if local_state is None or not local_state.is_file():
        return {}
    try:
        payload = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(payload, dict):
            return {}
        ic = (payload.get("profile") or {}).get("info_cache")
        if not isinstance(ic, dict):
            return {}
        out: dict[str, dict[str, str]] = {}
        for dir_id, meta in ic.items():
            if not isinstance(meta, dict):
                continue
            out[str(dir_id)] = {
                "name": str(meta.get("name") or ""),
                "user_name": str(meta.get("user_name") or ""),
                "gaia_name": str(meta.get("gaia_name") or ""),
            }
        return out
    except Exception:
        return {}


def get_last_used_chrome_profile(*, local_state_path: Path | None = None) -> tuple[str, str] | None:
    """
    Reads Chrome's `Local State` (`profile.last_used` / `profile.last_active_profiles`) so fresh
    launches preserve the user's real active Chrome profile, bookmarks bar, and sessions.
    Returns `(profile_directory, display_label)` or `None` if unavailable.
    """
    local_state = Path(local_state_path) if local_state_path is not None else _chrome_local_state_path()
    if local_state is None or not local_state.is_file():
        return None
    try:
        payload = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(payload, dict):
            return None
        profile_block = payload.get("profile")
        if not isinstance(profile_block, dict):
            return None
        info_cache = profile_block.get("info_cache")
        info_dict = info_cache if isinstance(info_cache, dict) else {}

        candidates: list[str] = []
        raw_last_used = str(profile_block.get("last_used") or "").strip()
        if raw_last_used:
            candidates.append(raw_last_used)
        raw_active = profile_block.get("last_active_profiles")
        if isinstance(raw_active, list):
            for entry in raw_active:
                clean = str(entry or "").strip()
                if clean and clean not in candidates:
                    candidates.append(clean)

        for cand in candidates:
            if cand.lower() in _IGNORED_CHROME_PROFILES:
                continue
            if info_dict:
                meta = info_dict.get(cand)
                if not isinstance(meta, dict):
                    continue
                label = str(meta.get("user_name") or meta.get("name") or cand).strip() or cand
                return cand, label
            return cand, cand
        return None
    except Exception:
        return None


_DEFAULT_GET_LAST_USED_PROFILE = get_last_used_chrome_profile


def _should_auto_resolve_local_state_profile() -> bool:
    """
    Uses Chrome's `Local State` in production and in tests that set `LOCALAPPDATA` or mock
    `get_last_used_chrome_profile`, without leaking host machine profiles into unrelated
    isolated unit tests that only mock `subprocess.Popen`.
    """
    if get_last_used_chrome_profile is not _DEFAULT_GET_LAST_USED_PROFILE:
        return True
    if os.environ.get("LOCALAPPDATA", "").strip() != _INITIAL_LOCALAPPDATA:
        return True
    if subprocess.Popen is not _DEFAULT_SUBPROCESS_POPEN:
        return False
    return True


def _resolve_launch_chrome_profile(
    profile_dir: str,
    profile_hint: str,
    resolved_label: str,
) -> tuple[str, str]:
    if profile_dir or profile_hint:
        return profile_dir, resolved_label
    if _should_auto_resolve_local_state_profile():
        detected = get_last_used_chrome_profile()
        if detected:
            return detected
    return profile_dir, resolved_label


def _normalize_fuzzy_token(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower().strip()).replace("john", "jhon")


def resolve_chrome_profile(
    profile_hint: str,
    extra_aliases: dict[str, str] | None = None,
    *,
    profiles_map: dict[str, dict[str, str]] | None = None,
) -> tuple[str, str] | None:
    """
    Resolves spoken profile name, visual alias ('chanchito'), or email (with 'john'<->'jhon' normalization)
    to `(profile_directory, display_label)`.
    """
    q = re.sub(r"\s+", " ", (profile_hint or "").strip().lower())
    if not q:
        return None
    profiles = profiles_map if profiles_map is not None else list_chrome_profiles()
    aliases = dict(DEFAULT_PROFILE_ALIASES)
    if extra_aliases:
        aliases.update({re.sub(r"\s+", " ", str(k).strip().lower()): str(v).strip() for k, v in extra_aliases.items() if str(k).strip()})

    # Exact alias match first, then longest-alias substring match for deterministic precedence
    if q in aliases:
        target_dir = aliases[q]
        meta = profiles.get(target_dir)
        label = (meta or {}).get("user_name") or (meta or {}).get("name") or target_dir
        return target_dir, label

    for alias in sorted(aliases, key=len, reverse=True):
        if alias and alias in q:
            target_dir = aliases[alias]
            meta = profiles.get(target_dir)
            label = (meta or {}).get("user_name") or (meta or {}).get("name") or target_dir
            return target_dir, label

    if not profiles:
        return None

    for dir_id, m in profiles.items():
        if not isinstance(m, dict):
            continue
        fields = [dir_id.lower(), m.get("name", "").lower(), m.get("gaia_name", "").lower(), m.get("user_name", "").lower()]
        if q in fields:
            return dir_id, m.get("user_name") or m.get("name") or dir_id

    q_norm = _normalize_fuzzy_token(q)
    for dir_id, m in profiles.items():
        if not isinstance(m, dict):
            continue
        blob = _normalize_fuzzy_token(f"{dir_id} {m.get('name', '')} {m.get('gaia_name', '')} {m.get('user_name', '')}")
        if q_norm in blob:
            return dir_id, m.get("user_name") or m.get("name") or dir_id

    if "@" in q_norm:
        prefix = q_norm.split("@", 1)[0]
        for dir_id, m in profiles.items():
            if not isinstance(m, dict):
                continue
            u_norm = _normalize_fuzzy_token(m.get("user_name", ""))
            if prefix and prefix in u_norm:
                return dir_id, m.get("user_name") or m.get("name") or dir_id

    return None


def _bring_hwnd_to_foreground(user32: Any, hwnd: int) -> bool:
    """
    Focuses a Win32 HWND cleanly without triggering Chrome's Alt-menu trap (`VK_MENU`):
    1) Restore if minimized (`SW_RESTORE`).
    2) Direct `SetForegroundWindow(hwnd)` (+ `BringWindowToTop` if available), checking `GetForegroundWindow()`.
    3) If still not foreground, briefly `AttachThreadInput` around `SetForegroundWindow` (always detaching in `finally`).
    4) ONLY if focus STILL failed, fall back to a brief `VK_MENU` unlock pulse around `SetForegroundWindow`.
    """
    target_hwnd = int(hwnd)
    if target_hwnd <= 0:
        return False

    is_iconic_fn = getattr(user32, "IsIconic", None)
    show_win_fn = getattr(user32, "ShowWindow", None)
    if callable(is_iconic_fn) and callable(show_win_fn):
        try:
            if is_iconic_fn(target_hwnd):
                show_win_fn(target_hwnd, SW_RESTORE)
        except Exception:
            pass

    bring_top_fn = getattr(user32, "BringWindowToTop", None)
    get_fg_fn = getattr(user32, "GetForegroundWindow", None)

    def _try_direct_focus() -> bool:
        ok_set = bool(user32.SetForegroundWindow(target_hwnd))
        if callable(bring_top_fn):
            try:
                bring_top_fn(target_hwnd)
            except Exception:
                pass
        if callable(get_fg_fn):
            try:
                return int(get_fg_fn() or 0) == target_hwnd
            except Exception:
                return ok_set
        return ok_set

    if _try_direct_focus():
        return True

    attach_fn = getattr(user32, "AttachThreadInput", None)
    get_tid_fn = getattr(user32, "GetWindowThreadProcessId", None)
    if callable(attach_fn) and callable(get_tid_fn):
        cur_tid = 0
        try:
            k32 = getattr(ctypes.windll, "kernel32", None)
            get_cur_tid = getattr(k32, "GetCurrentThreadId", None) if k32 is not None else None
            if callable(get_cur_tid):
                cur_tid = int(get_cur_tid() or 0)
        except Exception:
            cur_tid = 0
        if cur_tid <= 0:
            try:
                cur_tid = int(threading.get_native_id())
            except Exception:
                cur_tid = 1

        fg_hwnd = 0
        if callable(get_fg_fn):
            try:
                fg_hwnd = int(get_fg_fn() or 0)
            except Exception:
                fg_hwnd = 0

        fg_tid = 0
        target_tid = 0
        try:
            if fg_hwnd > 0:
                fg_pid = ctypes.c_ulong(0)
                fg_tid = int(get_tid_fn(fg_hwnd, ctypes.byref(fg_pid)) or 0)
        except Exception:
            fg_tid = 0
        try:
            tgt_pid = ctypes.c_ulong(0)
            target_tid = int(get_tid_fn(target_hwnd, ctypes.byref(tgt_pid)) or 0)
        except Exception:
            target_tid = 0

        attached_fg = False
        attached_target = False
        try:
            if fg_tid > 0 and fg_tid != cur_tid:
                try:
                    attached_fg = bool(attach_fn(cur_tid, fg_tid, True))
                except Exception:
                    attached_fg = False
            if target_tid > 0 and target_tid != cur_tid and target_tid != fg_tid:
                try:
                    attached_target = bool(attach_fn(cur_tid, target_tid, True))
                except Exception:
                    attached_target = False

            if (attached_fg or attached_target) and _try_direct_focus():
                return True
        finally:
            if attached_target:
                try:
                    attach_fn(cur_tid, target_tid, False)
                except Exception:
                    pass
            if attached_fg:
                try:
                    attach_fn(cur_tid, fg_tid, False)
                except Exception:
                    pass

    keybd_fn = getattr(user32, "keybd_event", None)
    if callable(keybd_fn):
        keybd_fn(VK_MENU, 0, 0, 0)
        try:
            if _try_direct_focus():
                return True
        finally:
            keybd_fn(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        if callable(get_fg_fn):
            try:
                if int(get_fg_fn() or 0) == target_hwnd:
                    return True
            except Exception:
                pass
    return False


def focus_chrome_foreground(title_hint: str = "") -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    hint = (title_hint or "").strip().lower()
    found: dict[str, int] = {"matched_hwnd": 0, "fallback_hwnd": 0}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd: int, _lp: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            ln = user32.GetWindowTextLengthW(hwnd)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                low = buf.value.lower()
                if "chrome" in low:
                    if not hint:
                        found["fallback_hwnd"] = hwnd
                        return False
                    if hint in low:
                        found["matched_hwnd"] = hwnd
                        return False
                    if not found["fallback_hwnd"]:
                        found["fallback_hwnd"] = hwnd
        return True

    try:
        user32.EnumWindows(_cb, 0)
        hwnd = found["matched_hwnd"] or found["fallback_hwnd"]
        if hwnd:
            return _bring_hwnd_to_foreground(user32, int(hwnd))
    except Exception:
        pass
    return False


def _find_visible_chrome_hwnd_and_pid() -> tuple[int, int, str]:
    """Returns (hwnd, pid, title) for the first visible Google Chrome window, or (0, 0, '')."""
    if os.name != "nt":
        return 0, 0, ""
    user32 = ctypes.windll.user32
    found: dict[str, Any] = {"hwnd": 0, "title": ""}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd: int, _lp: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            ln = user32.GetWindowTextLengthW(hwnd)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                title = buf.value.strip()
                if "chrome" in title.lower():
                    found["hwnd"] = int(hwnd)
                    found["title"] = title
                    return False
        return True

    try:
        user32.EnumWindows(_cb, 0)
        hwnd = int(found["hwnd"] or 0)
        if not hwnd:
            return 0, 0, ""
        pid = 0
        try:
            pid_dw = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
            pid = int(pid_dw.value or 0)
        except Exception:
            pid = 0
        return hwnd, pid, str(found["title"] or "")
    except Exception:
        return 0, 0, ""


def _is_chrome_window_open() -> bool:
    """Checks if at least one visible Google Chrome window is open on Windows without launching anything."""
    hwnd, _pid, _title = _find_visible_chrome_hwnd_and_pid()
    return hwnd != 0


def _get_foreground_window_title() -> str:
    """Returns the title of the currently focused Win32 foreground window."""
    if os.name != "nt":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return ""
        ln = int(user32.GetWindowTextLengthW(hwnd) or 0)
        if ln <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(ln + 1)
        user32.GetWindowTextW(hwnd, buf, ln + 1)
        return str(buf.value or "").strip()
    except Exception:
        return ""


def _get_active_chrome_pid() -> int:
    """Returns the active Chrome window PID on Windows, or 0 if unavailable."""
    if os.name != "nt":
        return 0
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if hwnd:
            ln = int(user32.GetWindowTextLengthW(hwnd) or 0)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                if "chrome" in str(buf.value or "").lower():
                    pid_dw = ctypes.c_ulong(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
                    if int(pid_dw.value or 0) > 0:
                        return int(pid_dw.value)
    except Exception:
        pass
    _hwnd, pid, _title = _find_visible_chrome_hwnd_and_pid()
    if pid > 0:
        return pid
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if "chrome" in str(proc.info.get("name") or "").lower():
                    return _safe_int(proc.info.get("pid"), 0, low=0, high=10_000_000)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        pass
    return 0


def _is_blank_new_tab_title(title: str) -> bool:
    low = re.sub(r"\s+", " ", (title or "").strip().lower())
    return any(marker in low for marker in _BLANK_NEW_TAB_MARKERS)


_BROWSER_WINDOW_SUFFIXES: tuple[str, ...] = (
    " - google chrome",
    " — google chrome",
    " - chromium",
    " — chromium",
    " - microsoft edge",
    " — microsoft edge",
    " - mozilla firefox",
    " — mozilla firefox",
    " - brave",
    " — brave",
    " - opera",
    " — opera",
)

_URL_HOST_TITLE_ALIASES: dict[str, tuple[str, ...]] = {
    "youtube.com": ("youtube",),
    "youtu.be": ("youtube",),
    "music.youtube.com": ("youtube music", "music.youtube.com"),
    "open.spotify.com": ("spotify",),
    "spotify.com": ("spotify",),
    "soundcloud.com": ("soundcloud",),
    "vimeo.com": ("vimeo",),
    "kick.com": ("kick",),
    "primevideo.com": ("prime video", "primevideo"),
    "disneyplus.com": ("disney+", "disney plus", "disneyplus"),
    "facebook.com": ("facebook",),
    "fb.com": ("facebook",),
    "messenger.com": ("messenger",),
    "instagram.com": ("instagram",),
    "mail.google.com": ("gmail", "mail.google.com"),
    "web.whatsapp.com": ("whatsapp",),
    "whatsapp.com": ("whatsapp",),
    "web.telegram.org": ("telegram",),
    "telegram.org": ("telegram",),
    "netflix.com": ("netflix",),
    "twitch.tv": ("twitch",),
    "tiktok.com": ("tiktok",),
    "dash.cloudflare.com": ("cloudflare",),
    "cloudflare.com": ("cloudflare",),
    "chatgpt.com": ("chatgpt",),
    "chat.openai.com": ("chatgpt",),
    "claude.ai": ("claude",),
    "github.com": ("github",),
    "discord.com": ("discord",),
    "reddit.com": ("reddit",),
    "linkedin.com": ("linkedin",),
    "threads.net": ("threads",),
    "drive.google.com": ("google drive", "drive.google.com"),
    "docs.google.com": ("google docs", "documentos de google", "docs.google.com"),
    "maps.google.com": ("google maps", "maps.google.com"),
    "meet.google.com": ("google meet", "meet.google.com"),
    "aistudio.google.com": ("google ai studio", "ai studio", "aistudio.google.com"),
    "console.firebase.google.com": ("firebase",),
    "tradingview.com": ("tradingview",),
    "binance.com": ("binance",),
    "amazon.com": ("amazon",),
    "canva.com": ("canva",),
    "notion.so": ("notion",),
    "perplexity.ai": ("perplexity",),
    "chat.deepseek.com": ("deepseek",),
    "wikipedia.org": ("wikipedia",),
    "google.com": ("google",),
}

_X_TITLE_RE = re.compile(r"(?:^|/\s*|[-—|]\s+)x(?:\s+[-—|]\s+.*|\s*$)")
_GENERIC_HOST_LABELS = frozenset(
    {
        "com",
        "org",
        "net",
        "io",
        "ai",
        "co",
        "app",
        "dev",
        "tv",
        "so",
        "gg",
        "me",
        "pe",
        "es",
        "www",
        "web",
        "mail",
        "m",
        "open",
        "dash",
        "console",
        "chat",
        "music",
    }
)


def _strip_browser_window_suffix(window_title: str) -> str:
    tl = re.sub(r"\s+", " ", (window_title or "").strip().lower())
    for sfx in _BROWSER_WINDOW_SUFFIXES:
        if tl.endswith(sfx):
            return tl[: -len(sfx)].strip()
    if tl in ("google chrome", "microsoft edge", "mozilla firefox", "brave", "chromium"):
        return ""
    return tl


def _token_in_page_title(token: str, page_title: str) -> bool:
    tok = (token or "").strip().lower()
    if not tok or not page_title:
        return False
    if tok == "disney+":
        return "disney+" in page_title
    if len(tok) <= 4 and tok.isalnum():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", page_title))
    return tok in page_title


def title_matches_url_host(window_title: str, target_url: str) -> bool:
    """Returns True when a browser window title matches the website host/service of target_url."""
    page_title = _strip_browser_window_suffix(window_title)
    if not page_title or _is_blank_new_tab_title(page_title):
        return False

    raw_target = (target_url or "").strip()
    if not raw_target:
        return False
    low_target = raw_target.lower()
    if low_target in PLATFORM_SHORTCUTS:
        raw_target = PLATFORM_SHORTCUTS[low_target]
    elif "://" not in raw_target and "." in raw_target and " " not in raw_target:
        raw_target = "https://" + raw_target

    parsed = urllib.parse.urlparse(raw_target)
    host = (parsed.netloc or "").lower().split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return False

    if host in ("x.com", "twitter.com"):
        if "twitter" in page_title or "x.com" in page_title:
            return True
        return bool(_X_TITLE_RE.search(page_title))

    if host == "music.youtube.com":
        return any(_token_in_page_title(tok, page_title) for tok in _URL_HOST_TITLE_ALIASES[host])

    if host in ("youtube.com", "youtu.be"):
        if "youtube music" in page_title:
            return False
        return "youtube" in page_title

    if host == "google.com":
        if any(
            sub in page_title
            for sub in ("gmail", "google drive", "google docs", "google maps", "google meet", "ai studio")
        ):
            return False
        return _token_in_page_title("google", page_title)

    if host in page_title:
        return True

    if host in _URL_HOST_TITLE_ALIASES:
        return any(_token_in_page_title(tok, page_title) for tok in _URL_HOST_TITLE_ALIASES[host])

    host_parts = [p for p in host.split(".") if p]
    if len(host_parts) >= 3:
        parent = ".".join(host_parts[-2:])
        if parent in ("x.com", "twitter.com"):
            return "twitter" in page_title or "x.com" in page_title or bool(_X_TITLE_RE.search(page_title))
        if parent == "youtube.com":
            if "youtube music" in page_title:
                return False
            return "youtube" in page_title
        if parent in _URL_HOST_TITLE_ALIASES and parent != "google.com":
            return any(_token_in_page_title(tok, page_title) for tok in _URL_HOST_TITLE_ALIASES[parent])

    meaningful = [p for p in host_parts if p not in _GENERIC_HOST_LABELS]
    if meaningful:
        root_tok = max(meaningful, key=len)
        if len(root_tok) >= 4 and _token_in_page_title(root_tok, page_title):
            return True
    return False


def _send_browser_hotkey(combo: str) -> bool:
    """Dispatches a Win32 keyboard shortcut to the active Chrome window."""
    if os.name != "nt":
        return False
    from jarvis.tools.windows_control import send_vk_combo

    return bool(send_vk_combo(combo))


def _paste_url_into_address_bar(url: str) -> bool:
    """Writes URL to the Windows clipboard and pastes via Ctrl+V, with SendInput fallback."""
    if os.name != "nt" or not url:
        return False
    try:
        from jarvis.perception.desktop_controller import manage_clipboard

        clip_res = manage_clipboard(action="write", text=url)
        if isinstance(clip_res, dict) and clip_res.get("ok") and _send_browser_hotkey("ctrl+v"):
            return True
    except Exception:
        pass
    try:
        from jarvis.tools.windows_control import send_unicode_text

        return int(send_unicode_text(url)) > 0
    except Exception:
        return False


def _open_url_in_existing_chrome_window(
    target_url: str,
    *,
    allow_blank_reuse: bool = True,
    allow_same_site_inplace: bool = False,
    focus_window: bool = True,
) -> dict[str, Any]:
    """
    Reuses the existing Chrome window on Windows instead of spawning a second Chrome window:
    - Blank New Tab ('Nueva pestaña' / 'New Tab'): navigates in place (Ctrl+L -> paste URL -> Enter)
      ONLY when `allow_blank_reuse` is True and `_BLANK_TAB_REUSE_COOLDOWN_S` has elapsed since the
      previous blank-tab reuse (prevents overwriting a still-loading tab during rapid/batch opens).
    - Same-site active tab: when `allow_same_site_inplace` is True and `title_matches_url_host` matches,
      navigates in place via Ctrl+L (`tab_mode="reused_same_site_tab"`) without opening duplicate tabs.
    - Otherwise: opens ONE fresh tab inside the same Chrome window (Ctrl+T -> paste URL -> Enter).
    """
    global _LAST_BLANK_TAB_REUSE_TS
    if os.name != "nt":
        return {"reused_window": False, "focused": False, "pid": 0}
    try:
        if focus_window:
            focused = bool(focus_chrome_foreground())
            if not focused:
                return {"reused_window": False, "focused": False, "pid": 0}
            time.sleep(0.08)
        else:
            focused = True

        with _BROWSER_OPEN_LOCK:
            title = _get_foreground_window_title()
            now_mono = time.monotonic()
            cooldown_elapsed = (
                _LAST_BLANK_TAB_REUSE_TS <= 0.0
                or (now_mono - _LAST_BLANK_TAB_REUSE_TS) >= _BLANK_TAB_REUSE_COOLDOWN_S
            )
            blank_inplace = bool(allow_blank_reuse and _is_blank_new_tab_title(title) and cooldown_elapsed)
            same_site_inplace = bool(
                not blank_inplace
                and allow_same_site_inplace
                and title_matches_url_host(title, target_url)
            )
            in_place = blank_inplace or same_site_inplace
            nav_combo = "ctrl+l" if in_place else "ctrl+t"

            if not _send_browser_hotkey(nav_combo):
                return {"reused_window": False, "focused": focused, "pid": 0}
            if blank_inplace:
                _LAST_BLANK_TAB_REUSE_TS = time.monotonic()

        time.sleep(0.06 if in_place else 0.12)

        if not _paste_url_into_address_bar(target_url):
            return {"reused_window": False, "focused": focused, "pid": 0}
        time.sleep(0.06)

        if not _send_browser_hotkey("enter"):
            return {"reused_window": False, "focused": focused, "pid": 0}
        time.sleep(0.1)

        if blank_inplace:
            tab_mode = "reused_blank_tab"
        elif same_site_inplace:
            tab_mode = "reused_same_site_tab"
        else:
            tab_mode = "new_tab_same_window"

        pid = _get_active_chrome_pid()
        return {
            "reused_window": True,
            "focused": True,
            "pid": pid,
            "tab_mode": tab_mode,
            "previous_title": title,
        }
    except Exception:
        return {"reused_window": False, "focused": False, "pid": 0}


def open_url_in_existing_chrome_window(
    target_url: str,
    *,
    allow_blank_reuse: bool = True,
    allow_same_site_inplace: bool = False,
    focus_window: bool = True,
) -> dict[str, Any]:
    """Opens a single URL inside the user's existing Chrome window without spawning a duplicate window."""
    return _open_url_in_existing_chrome_window(
        target_url,
        allow_blank_reuse=allow_blank_reuse,
        allow_same_site_inplace=allow_same_site_inplace,
        focus_window=focus_window,
    )


def _open_urls_in_existing_chrome_window(target_urls: list[str]) -> dict[str, Any]:
    """
    Opens multiple URLs sequentially as separate tabs inside ONE already-open Chrome window.
    Focuses Chrome once, allows blank-tab reuse at most for URL #1 (subject to cooldown), and
    forces `allow_blank_reuse=False` (Ctrl+T) with 0.15s pacing for URL #2..N to prevent overwrites.
    """
    if os.name != "nt" or not target_urls:
        return {"reused_window": False, "focused": False, "pid": 0, "opened_urls": [], "remaining_urls": list(target_urls)}
    try:
        focused = bool(focus_chrome_foreground())
        if not focused:
            return {"reused_window": False, "focused": False, "pid": 0, "opened_urls": [], "remaining_urls": list(target_urls)}
        time.sleep(0.08)

        opened_urls: list[str] = []
        tab_modes: list[str] = []
        last_pid = 0
        for idx, url in enumerate(target_urls):
            step = _open_url_in_existing_chrome_window(
                url,
                allow_blank_reuse=(idx == 0),
                focus_window=False,
            )
            if not step.get("reused_window"):
                return {
                    "reused_window": len(opened_urls) > 0,
                    "focused": focused,
                    "pid": last_pid,
                    "opened_urls": opened_urls,
                    "remaining_urls": target_urls[idx:],
                    "tab_modes": tab_modes,
                }
            opened_urls.append(url)
            tab_modes.append(str(step.get("tab_mode") or "new_tab_same_window"))
            step_pid = _safe_int(step.get("pid"), 0, low=0, high=10_000_000)
            if step_pid > 0:
                last_pid = step_pid
            if idx + 1 < len(target_urls):
                time.sleep(0.15)

        return {
            "reused_window": True,
            "focused": True,
            "pid": last_pid or _get_active_chrome_pid(),
            "opened_urls": opened_urls,
            "remaining_urls": [],
            "tab_modes": tab_modes,
        }
    except Exception:
        return {"reused_window": False, "focused": False, "pid": 0, "opened_urls": [], "remaining_urls": list(target_urls)}


_DEFAULT_IS_CHROME_WINDOW_OPEN = _is_chrome_window_open
_DEFAULT_OPEN_IN_EXISTING_CHROME = _open_url_in_existing_chrome_window
_DEFAULT_OPEN_URLS_IN_EXISTING_CHROME = _open_urls_in_existing_chrome_window


def _can_reuse_existing_chrome_window() -> bool:
    """Checks whether an existing Chrome window is open and safe to reuse."""
    if os.name != "nt":
        return False
    # Preserve isolated tests that monkeypatch subprocess.Popen without mocking Win32 window
    # inspection/reuse helpers so they never hijack a developer's real desktop Chrome window.
    if (
        subprocess.Popen is not _DEFAULT_SUBPROCESS_POPEN
        and _is_chrome_window_open is _DEFAULT_IS_CHROME_WINDOW_OPEN
        and _open_url_in_existing_chrome_window is _DEFAULT_OPEN_IN_EXISTING_CHROME
        and _open_urls_in_existing_chrome_window is _DEFAULT_OPEN_URLS_IN_EXISTING_CHROME
        and getattr(ctypes, "windll", None) is _DEFAULT_CTYPES_WINDLL
    ):
        return False
    return bool(_is_chrome_window_open())


def _resolve_batch_urls(raw_urls: Any) -> list[str]:
    """Resolves, validates (http/https only), and deduplicates a list of URLs/sites preserving order."""
    if not isinstance(raw_urls, (list, tuple)):
        return []
    resolved_urls: list[str] = []
    seen: set[str] = set()
    for entry in raw_urls:
        candidate = str(entry or "").strip()
        if not candidate:
            continue
        target = _resolve_target_url(candidate, "")
        parsed = urllib.parse.urlparse(target)
        if parsed.scheme not in ("https", "http"):
            raise ValueError("Solo se permiten URLs http/https válidas.")
        norm_key = _normalize_browser_dedupe_url(target)
        if norm_key in seen:
            continue
        seen.add(norm_key)
        resolved_urls.append(target)
    return resolved_urls


def _resolve_target_url(raw_url: str, query: str) -> str:
    candidate = (raw_url or "").strip()
    if candidate:
        low = candidate.lower()
        if low in PLATFORM_SHORTCUTS:
            return PLATFORM_SHORTCUTS[low]
        parsed = urllib.parse.urlparse(candidate)
        scheme = (parsed.scheme or "").lower()
        if scheme in _DISALLOWED_URL_SCHEMES:
            return candidate
        if scheme in ("http", "https"):
            if parsed.netloc:
                return candidate
            return "https://www.google.com"
        if "." in candidate and " " not in candidate and "@" not in candidate and "://" not in candidate:
            return "https://" + candidate
        for key in sorted(PLATFORM_SHORTCUTS, key=len, reverse=True):
            if re.search(rf"\b{re.escape(key)}\b", low):
                return PLATFORM_SHORTCUTS[key]
        return "https://www.google.com/search?q=" + urllib.parse.quote_plus(candidate)

    if (query or "").strip():
        return "https://www.google.com/search?q=" + urllib.parse.quote_plus(query.strip())
    return "https://www.google.com"


def _analyze_page_playwright(url: str, *, html_override: str | None = None, headless: bool = True) -> dict[str, Any]:
    """
    Uses Playwright with the installed Google Chrome binary (`channel='chrome'`) to inspect DOM,
    headings, visible text, links, and interactive controls without bypassing CAPTCHAs.
    """
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=headless)
        try:
            page = browser.new_page()
            if html_override is not None:
                page.set_content(html_override)
                final_url = url or "about:blank"
            else:
                page.goto(url, wait_until="domcontentloaded", timeout=12000)
                final_url = page.url

            title = page.title()
            body_text = (page.locator("body").inner_text(timeout=4000) or "")[:8000]
            low_body = body_text.lower()
            blocked_captcha = any(m in low_body for m in _CAPTCHA_MARKERS)

            headings = page.eval_on_selector_all(
                "h1, h2, h3",
                "els => els.slice(0, 15).map(e => (e.innerText || '').trim()).filter(Boolean)",
            )
            links = page.eval_on_selector_all(
                "a[href]",
                "els => els.slice(0, 15).map(e => ({text: (e.innerText || '').trim(), href: e.href}))",
            )
            inputs = page.eval_on_selector_all(
                "input, button, textarea, select",
                "els => els.slice(0, 20).map(e => ({tag: e.tagName, type: e.type || '', name: e.name || '', id: e.id || '', text: (e.innerText || e.value || '').trim()}))",
            )

            return {
                "ok": True,
                "url": final_url,
                "title": title,
                "blocked_by_captcha_or_auth": blocked_captcha,
                "headings": headings,
                "links": links,
                "controls": inputs,
                "wrapped_text": PromptInjectionGuard.wrap_untrusted(final_url, body_text),
            }
        finally:
            browser.close()


def _clean_ddg_href(raw_href: str) -> str:
    clean = html.unescape((raw_href or "").strip())
    if not clean:
        return ""
    if clean.startswith("//"):
        clean = "https:" + clean
    parsed = urllib.parse.urlparse(clean)
    qs = urllib.parse.parse_qs(parsed.query)
    if "uddg" in qs and qs["uddg"]:
        return urllib.parse.unquote(qs["uddg"][0])
    return clean


def _strip_html_tags(raw: str) -> str:
    text = raw or ""
    if not text:
        return ""
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    # Unescape once before tag stripping to catch RSS-encoded HTML (e.g. &lt;a href=...&gt;)
    text = html.unescape(text)
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    no_tags = re.sub(r"<[^>]+>", " ", text)
    cleaned = html.unescape(no_tags).replace("\xa0", " ")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_search_result_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    p = urllib.parse.urlparse(raw)
    netloc = (p.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    if netloc.endswith(":443") or netloc.endswith(":80"):
        netloc = netloc.rsplit(":", 1)[0]
    path = urllib.parse.unquote(p.path or "").rstrip("/").lower()
    kept_pairs: list[tuple[str, str]] = []
    if p.query:
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=False):
            kl = k.lower()
            if kl.startswith("utm_") or kl in _TRACKING_QUERY_PARAMS:
                continue
            kept_pairs.append((kl, v))
        kept_pairs.sort()
    query_norm = urllib.parse.urlencode(kept_pairs)
    return f"{netloc}{path}" + (f"?{query_norm}" if query_norm else "")


def _normalize_title_dedupe_key(title: str) -> str:
    t = _strip_html_tags(title).lower()
    t = re.sub(r"\s*\(wikipedia\)\s*$", "", t)
    t = re.sub(r"[^\w\s]", " ", t, flags=re.UNICODE)
    return re.sub(r"\s+", " ", t).strip()


def _parse_ddg_html_results(text: str, max_results: int) -> tuple[list[dict[str, str]], bool]:
    if any(m in text.lower() for m in _CAPTCHA_MARKERS):
        return [], True
    anchor_re = re.compile(
        r'<a([^>]*class=["\'][^"\']*result__a[^"\']*["\'][^>]*)>(.*?)</a>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    snippet_re = re.compile(
        r'<(?:a|div|span)[^>]*class=["\'][^"\']*result__snippet[^"\']*["\'][^>]*>(.*?)</(?:a|div|span)>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    anchor_matches = list(anchor_re.finditer(text))
    items: list[dict[str, str]] = []
    for idx, m_anchor in enumerate(anchor_matches):
        attrs = m_anchor.group(1)
        m_href = re.search(r'href=["\']([^"\']+)["\']', attrs, flags=re.IGNORECASE)
        if not m_href:
            continue
        resolved_url = _clean_ddg_href(m_href.group(1))
        low_u = resolved_url.lower()
        if not resolved_url.startswith(("http://", "https://")) or "duckduckgo.com/y.js" in low_u or "bing.com/aclick" in low_u:
            continue
        title = _strip_html_tags(m_anchor.group(2))
        if not title:
            continue
        next_start = anchor_matches[idx + 1].start() if idx + 1 < len(anchor_matches) else len(text)
        block = text[m_anchor.end() : next_start]
        m_snip = snippet_re.search(block)
        snip = _strip_html_tags(m_snip.group(1)) if m_snip else ""
        items.append({"title": title, "url": resolved_url, "snippet": snip[:320], "source": "duckduckgo"})
        if len(items) >= max_results:
            break
    return items, False


def _query_ddg_http(client: Any, q_clean: str, max_results: int, timeout_s: float) -> tuple[list[dict[str, str]], bool, str | None]:
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(q_clean)
    try:
        resp = client.get(url, timeout=timeout_s)
        text = str(getattr(resp, "text", "") or "")
        if any(m in text.lower() for m in _CAPTCHA_MARKERS):
            return [], True, None
        status = int(getattr(resp, "status_code", 0) or 0)
        if status != 200 or not text:
            return [], False, f"http_{status}" if status else "empty_response"
        items, blocked = _parse_ddg_html_results(text, max_results)
        return items, blocked, None
    except Exception as exc:
        return [], False, type(exc).__name__


def _query_gnews_rss(client: Any, q_clean: str, timeout_s: float) -> tuple[list[dict[str, str]], str | None]:
    rss_url = (
        "https://news.google.com/rss/search?q="
        + urllib.parse.quote_plus(q_clean)
        + "&hl=es-419&gl=PE&ceid=PE:es-419"
    )
    try:
        resp = client.get(rss_url, timeout=timeout_s)
        text = str(getattr(resp, "text", "") or "")
        status = int(getattr(resp, "status_code", 0) or 0)
        if status != 200:
            return [], f"http_{status}" if status else "empty_response"
        if "<item" not in text.lower():
            return [], None
        root = ET.fromstring(text)
        out_n: list[dict[str, str]] = []
        for item_el in root.findall(".//item")[:5]:
            title = _strip_html_tags(item_el.findtext("title") or "")
            link = (item_el.findtext("link") or "").strip()
            desc = _strip_html_tags(item_el.findtext("description") or "")
            pub = (item_el.findtext("pubDate") or "").strip()
            if not title or not link.startswith(("http://", "https://")):
                continue
            if desc and _normalize_title_dedupe_key(desc).startswith(_normalize_title_dedupe_key(title)):
                desc = desc[len(title) :].strip(" -–—:|")
            snip = f"{desc[:180]} ({pub})" if pub and desc else (desc[:180] or pub)
            out_n.append({"title": title, "url": link, "snippet": snip[:240], "source": "google_news"})
        return out_n, None
    except Exception as exc:
        return [], type(exc).__name__


def _query_wikipedia_api(client: Any, q_clean: str, lang: str, timeout_s: float) -> tuple[list[dict[str, str]], str | None]:
    api_url = (
        f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&format=json&utf8=1"
        f"&srlimit=3&srsearch={urllib.parse.quote_plus(q_clean)}"
    )
    try:
        resp = client.get(api_url, timeout=timeout_s)
        status = int(getattr(resp, "status_code", 0) or 0)
        if status != 200:
            return [], f"http_{status}" if status else "empty_response"
        payload = resp.json()
        if not isinstance(payload, dict):
            return [], "invalid_json"
        hits = (payload.get("query") or {}).get("search") or []
        out_w: list[dict[str, str]] = []
        for h in hits[:3]:
            if not isinstance(h, dict):
                continue
            title = _strip_html_tags(str(h.get("title") or ""))
            if not title:
                continue
            page_url = f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
            snip = _strip_html_tags(str(h.get("snippet") or ""))
            out_w.append({"title": f"{title} (Wikipedia)", "url": page_url, "snippet": snip[:260], "source": f"wikipedia_{lang}"})
        return out_w, None
    except Exception as exc:
        return [], type(exc).__name__


def _deduplicate_search_results(candidates: list[dict[str, str]], max_results: int) -> list[dict[str, str]]:
    combined: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for item in candidates:
        raw_url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not raw_url.startswith(("http://", "https://")) or not title:
            continue
        u_key = _normalize_search_result_url(raw_url)
        t_key = _normalize_title_dedupe_key(title)
        if not u_key or u_key in seen_urls:
            continue
        if t_key and len(t_key) >= 12 and t_key in seen_titles:
            continue
        seen_urls.add(u_key)
        if t_key:
            seen_titles.add(t_key)
        combined.append(item)
        if len(combined) >= max_results:
            break
    return combined


def _web_search_fast_http(
    query: str,
    max_results: int = 6,
    *,
    timeout_s: float = 4.5,
    http_client: Any = None,
) -> dict[str, Any]:
    """Fast zero-browser HTTP web search querying DuckDuckGo HTML, Google News RSS, and Wikipedia concurrently."""
    q_clean = re.sub(r"\s+", " ", (query or "").strip())
    if not q_clean:
        return {"ok": False, "query": "", "count": 0, "results": [], "error": "Consulta vacía."}

    lim = _safe_int(max_results, 6, low=1, high=25)
    t_s = _safe_timeout(timeout_s, 4.5)
    headers = {
        "User-Agent": "NOVA-Assistant/4.0 (local-research-agent) httpx",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=t_s, follow_redirects=True, headers=headers)

    ddg_items: list[dict[str, str]] = []
    gn_items: list[dict[str, str]] = []
    es_items: list[dict[str, str]] = []
    en_items: list[dict[str, str]] = []
    blocked = False
    source_errors: dict[str, str] = {}
    wait_budget = max(1.0, t_s + 1.5)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            f_ddg = pool.submit(_query_ddg_http, client, q_clean, lim, t_s)
            f_gn = pool.submit(_query_gnews_rss, client, q_clean, t_s)
            f_es = pool.submit(_query_wikipedia_api, client, q_clean, "es", t_s)
            f_en = pool.submit(_query_wikipedia_api, client, q_clean, "en", t_s)

            try:
                ddg_items, blocked, err_ddg = f_ddg.result(timeout=wait_budget)
                if err_ddg:
                    source_errors["duckduckgo"] = err_ddg
            except Exception as exc:
                source_errors["duckduckgo"] = type(exc).__name__

            for src_key, fut, target_ref in (
                ("google_news", f_gn, gn_items),
                ("wikipedia_es", f_es, es_items),
                ("wikipedia_en", f_en, en_items),
            ):
                try:
                    items, err_s = fut.result(timeout=wait_budget)
                    target_ref.extend(items)
                    if err_s:
                        source_errors[src_key] = err_s
                except Exception as exc:
                    source_errors[src_key] = type(exc).__name__
    finally:
        if own_client:
            try:
                client.close()
            except Exception:
                pass

    if blocked and not gn_items and not es_items and not en_items:
        return {
            "ok": False,
            "blocked_by_captcha": True,
            "query": q_clean,
            "count": 0,
            "results": [],
            "engine": "fast_http",
            "source_errors": source_errors,
        }

    combined = _deduplicate_search_results([*ddg_items, *gn_items, *es_items, *en_items], lim)
    sources_used = sorted({str(item.get("source") or "") for item in combined if item.get("source")})

    out: dict[str, Any] = {
        "ok": len(combined) > 0,
        "query": q_clean,
        "count": len(combined),
        "results": combined,
        "blocked_by_captcha": blocked,
        "engine": "fast_http",
        "sources_used": sources_used,
    }
    if source_errors:
        out["source_errors"] = source_errors
    if not combined and source_errors:
        out["error"] = "Sin resultados disponibles por errores o timeouts de red."
    return out


def _fold_support_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").strip().lower())
    no_acc = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", no_acc).strip()


def _is_junk_support_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw:
        return True
    parsed = urllib.parse.urlparse(raw)
    if (parsed.scheme or "").lower() != "https":
        return True
    host = (parsed.hostname or "").lower().strip(".")
    if not host or "." not in host or ":" in host or _IPV4_HOST_RE.match(host):
        return True
    low_u = raw.lower()
    if any(marker in low_u for marker in ("/aclick", "/ads/", "adurl=", "doubleclick", "duckduckgo.com/y.js")):
        return True
    for junk in _SUPPORT_JUNK_DOMAINS:
        if host == junk or host.endswith("." + junk):
            return True
    if any(host.endswith(tld) for tld in _SUPPORT_SUSPICIOUS_TLDS):
        return True
    return False


def _score_support_candidate(item: dict[str, Any], service_tokens: list[str]) -> int:
    url = str(item.get("url") or "").strip()
    if _is_junk_support_url(url):
        return 0
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    host_no_www = host[4:] if host.startswith("www.") else host
    host_compact = host_no_www.replace("-", "").replace(".", "")
    path = (parsed.path or "").lower()
    title_f = _fold_support_text(str(item.get("title") or ""))

    joined_service = "".join(service_tokens)
    host_hits = sum(1 for tok in service_tokens if len(tok) >= 2 and tok in host_no_www)
    joined_in_host = bool(len(joined_service) >= 4 and joined_service in host_compact)
    if service_tokens and host_hits == 0 and not joined_in_host:
        return 0

    score = 20 + (host_hits * 35) + (25 if joined_in_host else 0)
    if any(host_no_www.startswith(pref) for pref in _OFFICIAL_SUPPORT_SUBDOMAINS):
        score += 40
    if any(marker in path for marker in _OFFICIAL_SUPPORT_PATHS):
        score += 30
    if any(tok in title_f for tok in ("support", "help", "soporte", "ayuda", "reclamo", "oficial", "official", "contact")):
        score += 10
    if parsed.query and len(urllib.parse.parse_qsl(parsed.query)) > 3:
        score -= 15
    return max(0, score)


def find_official_support_url(service_or_topic: str, *, allow_web_search: bool = True) -> dict[str, Any]:
    """
    Resolves the official HTTPS support, help-center, or claims portal URL for a service/topic.
    Checks the curated official support directory first, then optionally searches the web while
    preferring official domains (`help.`, `support.`, `/ayuda`, `/reclamos`) and rejecting junk/non-HTTPS URLs.
    """
    cleaned = re.sub(r"\s+", " ", (service_or_topic or "").strip())
    if not cleaned:
        return {"ok": False, "url": "", "source": "none", "service": "", "error": "Servicio o tema vacío."}

    folded = _fold_support_text(cleaned)
    if folded in OFFICIAL_SUPPORT_PORTALS:
        canon, url = OFFICIAL_SUPPORT_PORTALS[folded]
        return {"ok": True, "url": url, "source": "curated", "service": canon}

    tokens = re.findall(r"[a-z0-9]+", folded)
    service_tokens = [tok for tok in tokens if tok not in _SUPPORT_QUERY_STOPWORDS]
    stripped_service = " ".join(service_tokens)
    if stripped_service and stripped_service in OFFICIAL_SUPPORT_PORTALS:
        canon, url = OFFICIAL_SUPPORT_PORTALS[stripped_service]
        return {"ok": True, "url": url, "source": "curated", "service": canon}

    for key in sorted(OFFICIAL_SUPPORT_PORTALS, key=len, reverse=True):
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", folded):
            canon, url = OFFICIAL_SUPPORT_PORTALS[key]
            return {"ok": True, "url": url, "source": "curated", "service": canon}

    if not allow_web_search:
        return {
            "ok": False,
            "url": "",
            "source": "curated",
            "service": cleaned,
            "error": "No se encontró portal oficial en el mapa curado.",
        }

    search_res = _web_search_fast_http(f"{cleaned} soporte oficial ayuda reclamos", max_results=8)
    raw_results = list(search_res.get("results") or []) if isinstance(search_res, dict) else []
    ranked: list[tuple[int, int, dict[str, Any]]] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        score = _score_support_candidate(item, service_tokens)
        if score <= 0:
            continue
        item_url = str(item.get("url") or "").strip()
        ranked.append((score, -len(item_url), item))

    if not ranked:
        return {
            "ok": False,
            "url": "",
            "source": "web_search",
            "service": cleaned,
            "error": "No se encontró un portal oficial HTTPS confiable.",
        }

    ranked.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    best = ranked[0][2]
    return {
        "ok": True,
        "url": str(best.get("url") or "").strip(),
        "source": "web_search",
        "service": cleaned,
        "title": str(best.get("title") or "").strip(),
        "candidates": [str(entry[2].get("url") or "").strip() for entry in ranked[:3]],
    }


def _web_search_playwright(query: str, max_results: int = 6) -> dict[str, Any]:
    q_clean = (query or "").strip()
    if not q_clean:
        return {"ok": False, "query": "", "count": 0, "results": [], "error": "Consulta vacía.", "engine": "playwright"}
    lim = _safe_int(max_results, 6, low=1, high=25)
    try:
        from playwright.sync_api import sync_playwright

        search_url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(q_clean)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.goto(search_url, wait_until="domcontentloaded", timeout=12000)
                body_low = (page.locator("body").inner_text(timeout=3000) or "").lower()
                if any(m in body_low for m in _CAPTCHA_MARKERS):
                    return {"ok": False, "blocked_by_captcha": True, "query": q_clean, "count": 0, "results": [], "engine": "playwright"}

                raw_results = page.eval_on_selector_all(
                    ".result",
                    """els => els.slice(0, 12).map(e => {
                        const a = e.querySelector('.result__a');
                        const s = e.querySelector('.result__snippet');
                        return {
                            title: a ? (a.innerText || '').trim() : '',
                            url: a ? a.href : '',
                            snippet: s ? (s.innerText || '').trim() : '',
                            source: 'duckduckgo_playwright'
                        };
                    }).filter(x => x.title && x.url)""",
                )
                cleaned = [
                    {
                        "title": _strip_html_tags(str(r.get("title") or "")),
                        "url": _clean_ddg_href(str(r.get("url") or "")),
                        "snippet": _strip_html_tags(str(r.get("snippet") or "")),
                        "source": "duckduckgo_playwright",
                    }
                    for r in (raw_results or [])
                    if isinstance(r, dict)
                ]
                deduped = _deduplicate_search_results(cleaned, lim)
                return {"ok": len(deduped) > 0, "query": q_clean, "count": len(deduped), "results": deduped, "engine": "playwright"}
            finally:
                browser.close()
    except Exception as exc:
        return {"ok": False, "query": q_clean, "count": 0, "results": [], "error": f"Error Playwright: {type(exc).__name__}", "engine": "playwright"}


def _sanitize_extracted_form_fields(raw_fields: Any) -> list[dict[str, Any]]:
    """Normalizes extracted form fields and guarantees password/secret values are never exposed."""
    if not isinstance(raw_fields, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw_fields[:40]:
        if not isinstance(item, dict):
            continue
        if item.get("visible") is False:
            continue
        ftype = str(item.get("type") or "").strip().lower()
        if ftype == "hidden":
            continue
        name = str(item.get("name") or "").strip()
        fid = str(item.get("id") or "").strip()
        label = str(item.get("label") or "").strip()
        sensitive = ftype == "password" or bool(_SENSITIVE_FIELD_RE.search(f"{name} {fid} {label}"))
        entry: dict[str, Any] = {
            "tag": str(item.get("tag") or "").strip().lower(),
            "type": ftype,
            "name": name,
            "id": fid,
            "label": label,
            "placeholder": str(item.get("placeholder") or "").strip(),
            "required": bool(item.get("required", False)),
            "value": "" if sensitive else str(item.get("value") or "")[:200],
        }
        if sensitive:
            entry["sensitive"] = True
        if "checked" in item:
            entry["checked"] = bool(item.get("checked"))
        if isinstance(item.get("options"), list):
            entry["options"] = [
                {
                    "value": str(opt.get("value") or ""),
                    "label": str(opt.get("label") or "").strip(),
                    "selected": bool(opt.get("selected", False)),
                }
                for opt in item["options"][:25]
                if isinstance(opt, dict)
            ]
        cleaned.append(entry)
    return cleaned


def _execute_playwright_steps_on_page(
    page: Any,
    steps: list[dict[str, Any]],
    *,
    sandbox: PathSandbox | None = None,
) -> dict[str, Any]:
    executed: list[dict[str, Any]] = []
    extracted_fields: list[dict[str, Any]] | None = None

    for st in steps[:20]:
        if not isinstance(st, dict):
            raise ValueError("Cada paso Playwright debe ser un diccionario.")
        act = str(st.get("action") or "").strip().lower()
        sel = str(st.get("selector") or "").strip()
        raw_val = st.get("value") if st.get("value") is not None else st.get("text")
        val = str(raw_val or "")
        step_timeout = _safe_int(st.get("timeout_ms"), 5000, low=200, high=15000)

        if act == "click":
            page.locator(sel).first.click(timeout=step_timeout)
            executed.append({"action": act, "selector": sel})
        elif act == "fill":
            loc = page.locator(sel).first
            if st.get("clear_first") and callable(getattr(loc, "clear", None)):
                loc.clear(timeout=step_timeout)
            loc.fill(val, timeout=step_timeout)
            executed.append({"action": act, "selector": sel})
        elif act in ("select_option", "select"):
            loc = page.locator(sel).first
            label = str(st.get("label") or "").strip()
            if label:
                loc.select_option(label=label, timeout=step_timeout)
                executed.append({"action": "select_option", "selector": sel, "label": label})
            elif st.get("index") is not None:
                idx = _safe_int(st.get("index"), 0, low=0, high=500)
                loc.select_option(index=idx, timeout=step_timeout)
                executed.append({"action": "select_option", "selector": sel, "index": idx})
            elif val:
                try:
                    loc.select_option(value=val, timeout=step_timeout)
                except Exception:
                    loc.select_option(label=val, timeout=step_timeout)
                executed.append({"action": "select_option", "selector": sel, "value": val})
            else:
                raise ValueError("select_option requiere 'label', 'value' o 'index'.")
        elif act == "check":
            page.locator(sel).first.check(timeout=step_timeout)
            executed.append({"action": act, "selector": sel})
        elif act == "uncheck":
            page.locator(sel).first.uncheck(timeout=step_timeout)
            executed.append({"action": act, "selector": sel})
        elif act == "press":
            key = str(st.get("key") or val or "Enter").strip() or "Enter"
            if sel:
                page.locator(sel).first.press(key, timeout=step_timeout)
            else:
                page.keyboard.press(key)
            executed.append({"action": act, "selector": sel, "key": key})
        elif act == "hover":
            page.locator(sel).first.hover(timeout=step_timeout)
            executed.append({"action": act, "selector": sel})
        elif act == "wait_for_selector":
            state = str(st.get("state") or "visible").strip() or "visible"
            w_timeout = _safe_int(st.get("timeout_ms") or st.get("ms"), 5000, low=100, high=15000)
            page.wait_for_selector(sel, state=state, timeout=w_timeout)
            executed.append({"action": act, "selector": sel, "state": state})
        elif act == "extract_form_fields":
            scope = sel or "input, select, textarea, button"
            raw_fields = page.eval_on_selector_all(scope, _EXTRACT_FORM_FIELDS_JS)
            extracted_fields = _sanitize_extracted_form_fields(raw_fields)
            executed.append({"action": act, "selector": scope, "fields_count": len(extracted_fields)})
        elif act == "upload" and sandbox is not None:
            safe_up = sandbox.validate(val, require_exists=True)
            page.locator(sel).first.set_input_files(str(safe_up))
            executed.append({"action": act, "selector": sel})
        elif act == "wait":
            page.wait_for_timeout(min(3000, _safe_int(st.get("ms"), 400, low=10, high=3000)))
            executed.append({"action": act, "selector": sel})
        else:
            raise ValueError(f"Acción Playwright no soportada: {act}")

    out: dict[str, Any] = {
        "ok": True,
        "final_url": page.url,
        "title": page.title(),
        "body_preview": (page.locator("body").inner_text(timeout=3000) or "")[:1500],
        "steps_executed": executed,
    }
    if extracted_fields is not None:
        out["form_fields"] = extracted_fields
    return out


def _run_playwright_steps(
    url: str,
    steps: list[dict[str, Any]],
    *,
    html_override: str | None = None,
    sandbox: PathSandbox | None = None,
    headless: bool = True,
    page_override: Any = None,
) -> dict[str, Any]:
    if page_override is not None:
        if html_override is not None and callable(getattr(page_override, "set_content", None)):
            page_override.set_content(html_override)
        elif url and url != "about:blank" and callable(getattr(page_override, "goto", None)):
            page_override.goto(url, wait_until="domcontentloaded", timeout=12000)
        return _execute_playwright_steps_on_page(page_override, steps, sandbox=sandbox)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=headless)
        try:
            page = browser.new_page()
            if html_override is not None:
                page.set_content(html_override)
            else:
                page.goto(url, wait_until="domcontentloaded", timeout=12000)
            return _execute_playwright_steps_on_page(page, steps, sandbox=sandbox)
        finally:
            browser.close()


def register_browser_tools(registry: InMemoryToolRegistry, *, sandbox: PathSandbox | None = None) -> None:
    def get_profiles(_args: dict[str, Any]) -> dict[str, Any]:
        profs = list_chrome_profiles()
        return {"count": len(profs), "profiles": profs}

    def verify_profiles(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and "profiles" in out
        return VerificationResult(verified=ok, strategy="chrome_local_state", evidence={"count": (out or {}).get("count", 0)})

    def open_browser_url(args: dict[str, Any]) -> dict[str, Any]:
        raw_url = str(args.get("url") or "").strip()
        raw_urls = args.get("urls")
        query = str(args.get("query") or "").strip()
        profile_dir = str(args.get("profile_directory") or "").strip()
        profile_hint = str(args.get("profile_hint") or "").strip()
        force_reopen = bool(args.get("force_reopen", False))
        raw_reuse = args.get("reuse_window", True)
        reuse_window = True if raw_reuse is None else bool(raw_reuse)

        resolved_label = profile_dir or "default"
        if not profile_dir and profile_hint:
            matched = resolve_chrome_profile(profile_hint)
            if matched:
                profile_dir, resolved_label = matched

        batch_urls = _resolve_batch_urls(raw_urls)
        if len(batch_urls) >= 2:
            if not CHROME_EXE.exists():
                raise FileNotFoundError("Google Chrome no instalado en la ruta esperada.")

            profile_key = (profile_dir or "default").lower()
            with _BROWSER_OPEN_LOCK:
                now = time.monotonic()
                stale_before = now - max(30.0, _BROWSER_OPEN_DEDUP_WINDOW_S * 3)
                for k in [k for k, (ts, _pid) in _RECENT_BROWSER_OPENS.items() if ts < stale_before]:
                    _RECENT_BROWSER_OPENS.pop(k, None)

                remaining_for_popen = list(batch_urls)
                if reuse_window and not profile_dir and _can_reuse_existing_chrome_window():
                    reused = _open_urls_in_existing_chrome_window(batch_urls)
                    opened_in_existing = list(reused.get("opened_urls") or [])
                    remaining_for_popen = list(reused.get("remaining_urls") or [])
                    if reused.get("reused_window") and not remaining_for_popen:
                        reused_pid = _safe_int(reused.get("pid"), 0, low=0, high=10_000_000)
                        done_ts = time.monotonic()
                        for u in batch_urls:
                            _RECENT_BROWSER_OPENS[(_normalize_browser_dedupe_url(u), profile_key)] = (done_ts, reused_pid)
                        return {
                            "opened": batch_urls[0],
                            "opened_urls": batch_urls,
                            "count": len(batch_urls),
                            "profile_directory": profile_dir or "default",
                            "profile_label": resolved_label,
                            "pid": reused_pid,
                            "focused": bool(reused.get("focused", True)),
                            "deduplicated": False,
                            "reused_window": True,
                            "tab_modes": list(reused.get("tab_modes") or []),
                        }
                    if opened_in_existing:
                        partial_pid = _safe_int(reused.get("pid"), 0, low=0, high=10_000_000)
                        partial_ts = time.monotonic()
                        for u in opened_in_existing:
                            _RECENT_BROWSER_OPENS[(_normalize_browser_dedupe_url(u), profile_key)] = (partial_ts, partial_pid)

                launch_profile_dir, launch_profile_label = _resolve_launch_chrome_profile(
                    profile_dir, profile_hint, resolved_label
                )
                cmd = [str(CHROME_EXE)]
                if launch_profile_dir:
                    cmd.append(f"--profile-directory={launch_profile_dir}")
                cmd.extend(remaining_for_popen)
                proc = subprocess.Popen(cmd, shell=False)
                launch_ts = time.monotonic()
                for u in remaining_for_popen:
                    _RECENT_BROWSER_OPENS[(_normalize_browser_dedupe_url(u), profile_key)] = (launch_ts, proc.pid)

            time.sleep(0.15)
            focused = focus_chrome_foreground()
            return {
                "opened": batch_urls[0],
                "opened_urls": batch_urls,
                "count": len(batch_urls),
                "profile_directory": launch_profile_dir or "default",
                "profile_label": launch_profile_label,
                "pid": proc.pid,
                "focused": focused,
                "deduplicated": False,
                "reused_window": False,
            }

        target_url = batch_urls[0] if len(batch_urls) == 1 else _resolve_target_url(raw_url, query)
        parsed = urllib.parse.urlparse(target_url)
        if parsed.scheme not in ("https", "http"):
            raise ValueError("Solo se permiten URLs http/https válidas.")
        if not CHROME_EXE.exists():
            raise FileNotFoundError("Google Chrome no instalado en la ruta esperada.")

        dedupe_key = (_normalize_browser_dedupe_url(target_url), (profile_dir or "default").lower())
        with _BROWSER_OPEN_LOCK:
            now = time.monotonic()
            stale_before = now - max(30.0, _BROWSER_OPEN_DEDUP_WINDOW_S * 3)
            for k in [k for k, (ts, _pid) in _RECENT_BROWSER_OPENS.items() if ts < stale_before]:
                _RECENT_BROWSER_OPENS.pop(k, None)
            prev = _RECENT_BROWSER_OPENS.get(dedupe_key)
            if not force_reopen and prev is not None and (now - prev[0]) < _BROWSER_OPEN_DEDUP_WINDOW_S:
                prev_ts, prev_pid = prev
                focused = focus_chrome_foreground()
                return {
                    "opened": target_url,
                    "profile_directory": profile_dir or "default",
                    "profile_label": resolved_label,
                    "pid": prev_pid,
                    "focused": focused,
                    "deduplicated": True,
                    "already_opened_ago_s": round(now - prev_ts, 2),
                    "note": "Sitio ya abierto hace unos segundos; se evitó abrir una segunda ventana/pestaña duplicada.",
                }

            if reuse_window and not profile_dir and _can_reuse_existing_chrome_window():
                reused = _open_url_in_existing_chrome_window(target_url)
                if reused.get("reused_window"):
                    reused_pid = _safe_int(reused.get("pid"), 0, low=0, high=10_000_000)
                    _RECENT_BROWSER_OPENS[dedupe_key] = (time.monotonic(), reused_pid)
                    out_reused: dict[str, Any] = {
                        "opened": target_url,
                        "profile_directory": profile_dir or "default",
                        "profile_label": resolved_label,
                        "pid": reused_pid,
                        "focused": bool(reused.get("focused", True)),
                        "deduplicated": False,
                        "reused_window": True,
                        "tab_mode": str(reused.get("tab_mode") or "new_tab_same_window"),
                    }
                    if len(batch_urls) == 1:
                        out_reused["opened_urls"] = [target_url]
                        out_reused["count"] = 1
                    return out_reused

            launch_profile_dir, launch_profile_label = _resolve_launch_chrome_profile(
                profile_dir, profile_hint, resolved_label
            )
            cmd = [str(CHROME_EXE)]
            if launch_profile_dir:
                cmd.append(f"--profile-directory={launch_profile_dir}")
            cmd.append(target_url)
            proc = subprocess.Popen(cmd, shell=False)
            _RECENT_BROWSER_OPENS[dedupe_key] = (time.monotonic(), proc.pid)

        time.sleep(0.15)
        focused = focus_chrome_foreground()
        out_launched: dict[str, Any] = {
            "opened": target_url,
            "profile_directory": launch_profile_dir or "default",
            "profile_label": launch_profile_label,
            "pid": proc.pid,
            "focused": focused,
            "deduplicated": False,
            "reused_window": False,
        }
        if len(batch_urls) == 1:
            out_launched["opened_urls"] = [target_url]
            out_launched["count"] = 1
        return out_launched

    def verify_browser_open(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="chrome_process_active")
        pid = _safe_int(out.get("pid"), 0, low=0, high=10_000_000)
        chrome_running = pid > 0 and psutil.pid_exists(pid)
        if not chrome_running:
            for p in psutil.process_iter(["name"]):
                try:
                    if "chrome" in str(p.info.get("name") or "").lower():
                        chrome_running = True
                        break
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    continue
        reused_ok = bool(out.get("focused")) and (bool(out.get("reused_window")) or bool(out.get("deduplicated")))
        evidence: dict[str, Any] = {
            "opened": out.get("opened"),
            "profile_directory": out.get("profile_directory"),
            "profile_label": out.get("profile_label"),
            "chrome_running": chrome_running,
            "reused_window": bool(out.get("reused_window", False)),
        }
        if isinstance(out.get("opened_urls"), list):
            evidence["opened_urls"] = list(out["opened_urls"])
            evidence["count"] = len(out["opened_urls"])
        return VerificationResult(
            verified=bool(chrome_running or reused_ok),
            strategy="chrome_process_active",
            evidence=evidence,
        )

    def analyze_web_handler(args: dict[str, Any]) -> dict[str, Any]:
        return _analyze_page_playwright(
            str(args.get("url") or "https://www.google.com"),
            html_override=args.get("html_override"),
            headless=bool(args.get("headless", True)),
        )

    def verify_web_page(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="playwright_dom_readback",
            evidence={"url": (out or {}).get("url"), "title": (out or {}).get("title")},
        )

    def web_search_handler(args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or "").strip()
        lim = _safe_int(args.get("max_results"), 6, low=1, high=25)
        fast_res = _web_search_fast_http(q, max_results=lim)
        if fast_res.get("ok") or fast_res.get("blocked_by_captcha") or not bool(args.get("use_playwright_fallback", False)):
            return fast_res
        return _web_search_playwright(q, max_results=lim)

    def verify_web_search(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="playwright_search_results",
            evidence={"count": (out or {}).get("count", 0)},
        )

    def pw_steps_handler(args: dict[str, Any]) -> dict[str, Any]:
        return _run_playwright_steps(
            str(args.get("url") or "about:blank"),
            list(args.get("steps") or []),
            html_override=args.get("html_override"),
            sandbox=sandbox,
            headless=bool(args.get("headless", True)),
        )

    def verify_pw_steps(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="playwright_post_action_dom",
            evidence={"final_url": (out or {}).get("final_url"), "steps": len((out or {}).get("steps_executed", []))},
        )

    def find_support_portal_handler(args: dict[str, Any]) -> dict[str, Any]:
        service_or_topic = str(args.get("service_or_topic") or args.get("service") or args.get("query") or "").strip()
        allow_ws = True if args.get("allow_web_search") is None else bool(args.get("allow_web_search"))
        return find_official_support_url(service_or_topic, allow_web_search=allow_ws)

    def verify_support_portal(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and str(out.get("url") or "").startswith("https://")
        return VerificationResult(
            verified=ok,
            strategy="official_support_url_verified",
            evidence={"url": (out or {}).get("url"), "source": (out or {}).get("source")},
        )

    def send_external_message(args: dict[str, Any]) -> dict[str, Any]:
        platform = str(args.get("platform") or "")
        recipient = str(args.get("recipient") or "")
        message = str(args.get("message") or "")
        return {
            "status": "prepared_with_human_approval",
            "platform": platform,
            "recipient": recipient,
            "chars": len(message),
        }

    registry.register(
        ToolSpec(
            name="get_chrome_profiles",
            description="Lista los perfiles reales de Google Chrome descubiertos en el equipo.",
            risk_level=RiskLevel.R0,
            verification_strategy="chrome_local_state",
        ),
        get_profiles,
        verify_profiles,
    )
    registry.register(
        ToolSpec(
            name="open_browser_url",
            description="Abre una o varias URLs, búsquedas o plataformas en una sola ventana de Chrome por directorio, correo o alias.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_navigation"],
            verification_strategy="chrome_process_active",
            parameters_schema={
                "url": "string",
                "urls": "array",
                "query": "string",
                "profile_directory": "string",
                "profile_hint": "string",
                "reuse_window": "boolean",
            },
        ),
        open_browser_url,
        verify_browser_open,
    )
    registry.register(
        ToolSpec(
            name="analyze_web_page",
            description="Carga e interpreta el DOM real de una página web con Playwright + Chrome (título, encabezados, enlaces y formularios).",
            risk_level=RiskLevel.R0,
            verification_strategy="playwright_dom_readback",
            parameters_schema={"url": "string"},
        ),
        analyze_web_handler,
        verify_web_page,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="web_search",
            description="Realiza búsqueda rápida en Internet en vivo (DuckDuckGo + Wikipedia sin abrir Chrome) devolviendo resultados verificables.",
            risk_level=RiskLevel.R0,
            verification_strategy="playwright_search_results",
            parameters_schema={"query": "string", "max_results": "integer", "use_playwright_fallback": "boolean"},
        ),
        web_search_handler,
        verify_web_search,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="playwright_multi_step",
            description="Ejecuta interacciones web multipaso (clic, fill, select_option, check/uncheck, press, hover, wait_for_selector, extract_form_fields, subidas autorizadas) en Playwright Chrome verificando DOM.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_interaction"],
            verification_strategy="playwright_post_action_dom",
            parameters_schema={"url": "string", "steps": "array"},
        ),
        pw_steps_handler,
        verify_pw_steps,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="find_official_support_portal",
            description="Encuentra el portal HTTPS oficial de soporte, ayuda o reclamos para una plataforma o servicio sin enlaces sospechosos.",
            risk_level=RiskLevel.R0,
            verification_strategy="official_support_url_verified",
            parameters_schema={"service_or_topic": "string", "allow_web_search": "boolean"},
        ),
        find_support_portal_handler,
        verify_support_portal,
        untrusted_output=True,
    )
    registry.register(
        ToolSpec(
            name="send_external_message",
            description="Envía un mensaje externo (WhatsApp/Messenger/Correo). R2: requiere aprobación explícita.",
            risk_level=RiskLevel.R2,
            side_effects=["external_communication"],
            verification_strategy="none",
            parameters_schema={"platform": "string", "recipient": "string", "message": "string"},
        ),
        send_external_message,
    )
