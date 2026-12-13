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
    "twitch": "https://www.twitch.tv",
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

_BROWSER_OPEN_LOCK = threading.Lock()
_RECENT_BROWSER_OPENS: dict[tuple[str, str], tuple[float, int]] = {}
_BROWSER_OPEN_DEDUP_WINDOW_S: float = 6.0


def clear_recent_browser_opens() -> None:
    """Clears the recent URL open deduplication cache (for isolated tests)."""
    with _BROWSER_OPEN_LOCK:
        _RECENT_BROWSER_OPENS.clear()


def _normalize_browser_dedupe_url(url: str) -> str:
    p = urllib.parse.urlparse((url or "").strip())
    scheme = (p.scheme or "https").lower()
    netloc = (p.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = (p.path or "").rstrip("/")
    query = f"?{p.query}" if p.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def list_chrome_profiles() -> dict[str, dict[str, str]]:
    local_state = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
    if not local_state.exists():
        return {}
    try:
        ic = json.loads(local_state.read_text(encoding="utf-8")).get("profile", {}).get("info_cache", {})
        return {
            dir_id: {
                "name": str(meta.get("name") or ""),
                "user_name": str(meta.get("user_name") or ""),
                "gaia_name": str(meta.get("gaia_name") or ""),
            }
            for dir_id, meta in ic.items()
        }
    except Exception:
        return {}


def _normalize_fuzzy_token(text: str) -> str:
    return text.lower().strip().replace("john", "jhon")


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
    q = (profile_hint or "").strip().lower()
    if not q:
        return None
    profiles = profiles_map if profiles_map is not None else list_chrome_profiles()
    aliases = dict(DEFAULT_PROFILE_ALIASES)
    if extra_aliases:
        aliases.update({k.lower(): v for k, v in extra_aliases.items()})

    for alias, target_dir in aliases.items():
        if alias == q or alias in q:
            meta = profiles.get(target_dir)
            label = (meta or {}).get("user_name") or (meta or {}).get("name") or target_dir
            return target_dir, label

    if not profiles:
        return None

    for dir_id, m in profiles.items():
        fields = [dir_id.lower(), m.get("name", "").lower(), m.get("gaia_name", "").lower(), m.get("user_name", "").lower()]
        if q in fields:
            return dir_id, m.get("user_name") or m.get("name") or dir_id

    q_norm = _normalize_fuzzy_token(q)
    for dir_id, m in profiles.items():
        blob = _normalize_fuzzy_token(f"{dir_id} {m.get('name', '')} {m.get('gaia_name', '')} {m.get('user_name', '')}")
        if q_norm in blob:
            return dir_id, m.get("user_name") or m.get("name") or dir_id

    if "@" in q_norm:
        prefix = q_norm.split("@", 1)[0]
        for dir_id, m in profiles.items():
            u_norm = _normalize_fuzzy_token(m.get("user_name", ""))
            if prefix and prefix in u_norm:
                return dir_id, m.get("user_name") or m.get("name") or dir_id

    return None


def focus_chrome_foreground() -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.windll.user32
    found = {"hwnd": 0}

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd: int, _lp: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            ln = user32.GetWindowTextLengthW(hwnd)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                if "Chrome" in buf.value:
                    found["hwnd"] = hwnd
                    return False
        return True

    try:
        user32.EnumWindows(_cb, 0)
        hwnd = found["hwnd"]
        if hwnd:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            return True
    except Exception:
        pass
    return False


def _resolve_target_url(raw_url: str, query: str) -> str:
    candidate = (raw_url or "").strip()
    if candidate:
        low = candidate.lower()
        if low in PLATFORM_SHORTCUTS:
            return PLATFORM_SHORTCUTS[low]
        parsed = urllib.parse.urlparse(candidate)
        if parsed.scheme in ("http", "https"):
            return candidate
        if "." in candidate and " " not in candidate and "@" not in candidate:
            return "https://" + candidate
        for key in sorted(PLATFORM_SHORTCUTS, key=len, reverse=True):
            if re.search(rf"\b{re.escape(key)}\b", low):
                return PLATFORM_SHORTCUTS[key]
        return "https://www.google.com/search?q=" + urllib.parse.quote_plus(candidate)

    if query.strip():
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
    no_tags = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(no_tags)).strip()


def _web_search_fast_http(
    query: str,
    max_results: int = 6,
    *,
    timeout_s: float = 4.5,
    http_client: Any = None,
) -> dict[str, Any]:
    """Fast zero-browser HTTP web search querying DuckDuckGo HTML and Wikipedia concurrently."""
    q_clean = (query or "").strip()
    if not q_clean:
        return {"ok": False, "query": "", "count": 0, "results": [], "error": "Consulta vacía."}

    headers = {
        "User-Agent": "NOVA-Assistant/4.0 (local-research-agent) httpx",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=timeout_s, follow_redirects=True, headers=headers)

    def _query_ddg() -> tuple[list[dict[str, str]], bool]:
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(q_clean)
        try:
            resp = client.get(url, timeout=timeout_s)
            text = str(getattr(resp, "text", "") or "")
            if any(m in text.lower() for m in _CAPTCHA_MARKERS):
                return [], True
            if int(getattr(resp, "status_code", 0) or 0) != 200 or not text:
                return [], False
            anchors = re.findall(
                r'<a[^>]*class=["\'][^"\']*result__a[^"\']*["\'][^>]*>(.*?)</a>',
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            raw_anchor_tags = re.findall(
                r'<a[^>]*class=["\'][^"\']*result__a[^"\']*["\'][^>]*>',
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            snippets = re.findall(
                r'<(?:a|div|span)[^>]*class=["\'][^"\']*result__snippet[^"\']*["\'][^>]*>(.*?)</(?:a|div|span)>',
                text,
                flags=re.IGNORECASE | re.DOTALL,
            )
            items: list[dict[str, str]] = []
            for idx, tag in enumerate(raw_anchor_tags):
                m_href = re.search(r'href=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
                if not m_href:
                    continue
                resolved_url = _clean_ddg_href(m_href.group(1))
                low_u = resolved_url.lower()
                if not resolved_url.startswith(("http://", "https://")) or "duckduckgo.com/y.js" in low_u or "bing.com/aclick" in low_u:
                    continue
                raw_title = anchors[idx] if idx < len(anchors) else ""
                title = _strip_html_tags(raw_title)
                snip = _strip_html_tags(snippets[idx]) if idx < len(snippets) else ""
                if title:
                    items.append({"title": title, "url": resolved_url, "snippet": snip, "source": "duckduckgo"})
                    if len(items) >= max_results:
                        break
            return items, False
        except Exception:
            return [], False

    def _query_gnews() -> list[dict[str, str]]:
        rss_url = (
            "https://news.google.com/rss/search?q="
            + urllib.parse.quote_plus(q_clean)
            + "&hl=es-419&gl=PE&ceid=PE:es-419"
        )
        try:
            resp = client.get(rss_url, timeout=timeout_s)
            text = str(getattr(resp, "text", "") or "")
            if int(getattr(resp, "status_code", 0) or 0) != 200 or "<item>" not in text:
                return []
            root = ET.fromstring(text)
            out_n: list[dict[str, str]] = []
            for item_el in root.findall(".//item")[:4]:
                title = _strip_html_tags(item_el.findtext("title") or "")
                link = (item_el.findtext("link") or "").strip()
                desc = _strip_html_tags(item_el.findtext("description") or "")
                pub = (item_el.findtext("pubDate") or "").strip()
                if title and link.startswith(("http://", "https://")):
                    snip = f"{desc[:180]} ({pub})" if pub and desc else (desc[:180] or pub)
                    out_n.append({"title": title, "url": link, "snippet": snip, "source": "google_news"})
            return out_n
        except Exception:
            return []

    def _query_wiki(lang: str) -> list[dict[str, str]]:
        api_url = (
            f"https://{lang}.wikipedia.org/w/api.php?action=query&list=search&format=json&utf8=1"
            f"&srlimit=3&srsearch={urllib.parse.quote_plus(q_clean)}"
        )
        try:
            resp = client.get(api_url, timeout=timeout_s)
            if int(getattr(resp, "status_code", 0) or 0) != 200:
                return []
            payload = resp.json()
            hits = (payload.get("query") or {}).get("search") or []
            out_w: list[dict[str, str]] = []
            for h in hits[:3]:
                title = str(h.get("title") or "").strip()
                if not title:
                    continue
                page_url = f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                snip = _strip_html_tags(str(h.get("snippet") or ""))
                out_w.append({"title": f"{title} (Wikipedia)", "url": page_url, "snippet": snip, "source": f"wikipedia_{lang}"})
            return out_w
        except Exception:
            return []

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            f_ddg = pool.submit(_query_ddg)
            f_gn = pool.submit(_query_gnews)
            f_es = pool.submit(_query_wiki, "es")
            f_en = pool.submit(_query_wiki, "en")
            ddg_items, blocked = f_ddg.result()
            gn_items = f_gn.result()
            es_items = f_es.result()
            en_items = f_en.result()
    finally:
        if own_client:
            try:
                client.close()
            except Exception:
                pass

    if blocked and not gn_items and not es_items and not en_items:
        return {"ok": False, "blocked_by_captcha": True, "query": q_clean, "count": 0, "results": [], "engine": "fast_http"}

    combined: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for item in [*ddg_items, *gn_items, *es_items, *en_items]:
        u_key = item["url"].rstrip("/").lower()
        if u_key in seen_urls:
            continue
        seen_urls.add(u_key)
        combined.append(item)
        if len(combined) >= max_results:
            break

    return {
        "ok": len(combined) > 0,
        "query": q_clean,
        "count": len(combined),
        "results": combined,
        "blocked_by_captcha": blocked,
        "engine": "fast_http",
    }


def _web_search_playwright(query: str, max_results: int = 6) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    search_url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query.strip())
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page()
            page.goto(search_url, wait_until="domcontentloaded", timeout=12000)
            body_low = (page.locator("body").inner_text(timeout=3000) or "").lower()
            if any(m in body_low for m in _CAPTCHA_MARKERS):
                return {"ok": False, "blocked_by_captcha": True, "query": query, "results": []}

            results = page.eval_on_selector_all(
                ".result",
                """els => els.slice(0, 10).map(e => {
                    const a = e.querySelector('.result__a');
                    const s = e.querySelector('.result__snippet');
                    return {
                        title: a ? (a.innerText || '').trim() : '',
                        url: a ? a.href : '',
                        snippet: s ? (s.innerText || '').trim() : ''
                    };
                }).filter(x => x.title && x.url)""",
            )
            return {"ok": True, "query": query, "count": len(results[:max_results]), "results": results[:max_results]}
        finally:
            browser.close()


def _run_playwright_steps(
    url: str,
    steps: list[dict[str, Any]],
    *,
    html_override: str | None = None,
    sandbox: PathSandbox | None = None,
    headless: bool = True,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=headless)
        try:
            page = browser.new_page()
            if html_override is not None:
                page.set_content(html_override)
            else:
                page.goto(url, wait_until="domcontentloaded", timeout=12000)

            executed: list[dict[str, Any]] = []
            for st in steps[:10]:
                act = str(st.get("action") or "").lower()
                sel = str(st.get("selector") or "")
                val = str(st.get("value") or "")
                if act == "click":
                    page.locator(sel).first.click(timeout=5000)
                elif act == "fill":
                    page.locator(sel).first.fill(val, timeout=5000)
                elif act == "press":
                    page.locator(sel).first.press(val or "Enter", timeout=5000)
                elif act == "upload" and sandbox is not None:
                    safe_up = sandbox.validate(val, require_exists=True)
                    page.locator(sel).first.set_input_files(str(safe_up))
                elif act == "wait":
                    page.wait_for_timeout(min(3000, int(st.get("ms") or 400)))
                else:
                    raise ValueError(f"Acción Playwright no soportada: {act}")
                executed.append({"action": act, "selector": sel})

            return {
                "ok": True,
                "final_url": page.url,
                "title": page.title(),
                "body_preview": (page.locator("body").inner_text(timeout=3000) or "")[:1500],
                "steps_executed": executed,
            }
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
        query = str(args.get("query") or "").strip()
        profile_dir = str(args.get("profile_directory") or "").strip()
        profile_hint = str(args.get("profile_hint") or "").strip()
        force_reopen = bool(args.get("force_reopen", False))

        resolved_label = profile_dir or "default"
        if not profile_dir and profile_hint:
            matched = resolve_chrome_profile(profile_hint)
            if matched:
                profile_dir, resolved_label = matched

        target_url = _resolve_target_url(raw_url, query)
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

            cmd = [str(CHROME_EXE)]
            if profile_dir:
                cmd.append(f"--profile-directory={profile_dir}")
            cmd.append(target_url)
            proc = subprocess.Popen(cmd, shell=False)
            _RECENT_BROWSER_OPENS[dedupe_key] = (time.monotonic(), proc.pid)

        time.sleep(0.15)
        focused = focus_chrome_foreground()
        return {
            "opened": target_url,
            "profile_directory": profile_dir or "default",
            "profile_label": resolved_label,
            "pid": proc.pid,
            "focused": focused,
            "deduplicated": False,
        }

    def verify_browser_open(_args: dict[str, Any], out: Any) -> VerificationResult:
        if not isinstance(out, dict):
            return VerificationResult(verified=False, strategy="chrome_process_active")
        pid = int(out.get("pid") or 0)
        chrome_running = psutil.pid_exists(pid) or any(
            "chrome" in (p.info.get("name") or "").lower() for p in psutil.process_iter(["name"])
        )
        return VerificationResult(
            verified=bool(chrome_running),
            strategy="chrome_process_active",
            evidence={
                "opened": out.get("opened"),
                "profile_directory": out.get("profile_directory"),
                "profile_label": out.get("profile_label"),
                "chrome_running": chrome_running,
            },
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
        lim = int(args.get("max_results") or 6)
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
            description="Abre una URL, búsqueda o plataforma en un perfil de Chrome específico por directorio, correo o alias.",
            risk_level=RiskLevel.R1,
            side_effects=["browser_navigation"],
            verification_strategy="chrome_process_active",
            parameters_schema={"url": "string", "query": "string", "profile_directory": "string", "profile_hint": "string"},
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
            description="Ejecuta interacciones web multipaso (clic, formularios, subidas autorizadas) en Playwright Chrome verificando DOM.",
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
            name="send_external_message",
            description="Envía un mensaje externo (WhatsApp/Messenger/Correo). R2: requiere aprobación explícita.",
            risk_level=RiskLevel.R2,
            side_effects=["external_communication"],
            verification_strategy="none",
            parameters_schema={"platform": "string", "recipient": "string", "message": "string"},
        ),
        send_external_message,
    )
