from __future__ import annotations

import html
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.core.http_lazy import LazyHttpxClient
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PromptInjectionGuard
from jarvis.tools.registry import InMemoryToolRegistry

_CAPTCHA_MARKERS = ("captcha", "recaptcha", "turnstile", "verify you are human", "hcaptcha", "cloudflare")

_CURIOSITY_FRONTIER: tuple[dict[str, str], ...] = (
    {
        "topic": "Arquitectura de agentes autónomos multi-herramienta y GraphRAG",
        "domain": "ia_agentes",
        "query": "autonomous AI agents tool use GraphRAG memory",
        "fallback_insight": (
            "Combinar memoria episódica/semántica en grafo (GraphRAG) con verificación posterior de herramientas "
            "reduce errores compuestos y mejora la consistencia multi-paso en agentes autónomos."
        ),
    },
    {
        "topic": "Gestión cuantitativa de riesgo con CVaR, exponente de Hurst y Half-Kelly",
        "domain": "finanzas",
        "query": "Conditional Value at Risk Hurst exponent Kelly criterion",
        "fallback_insight": (
            "El dimensionamiento Half-Kelly acotado por CVaR al 95% protege contra colas pesadas en regímenes "
            "persistentes (Hurst > 0.55) frente a criterios clásicos basados solo en varianza."
        ),
    },
    {
        "topic": "Automatización UIA y percepción de escritorio de baja latencia en Windows",
        "domain": "sistemas",
        "query": "Windows UI Automation SetWinEventHook desktop perception",
        "fallback_insight": (
            "Combinar SetWinEventHook orientado a eventos con lectura Win32 y UIA evita sondeos costosos "
            "en CPU/RAM y captura cambios de foco en milisegundos."
        ),
    },
    {
        "topic": "Defensa contra prompt injection indirecto en navegación web autónoma",
        "domain": "seguridad",
        "query": "indirect prompt injection defense LLM web browsing",
        "fallback_insight": (
            "Aislar todo HTML externo como datos no confiables (<untrusted_data>) y separar la política de "
            "autorización determinista del modelo de lenguaje impide la escalada de privilegios."
        ),
    },
    {
        "topic": "Consolidación de memoria sináptica y sistemas duales de aprendizaje continuo",
        "domain": "neurociencia",
        "query": "complementary learning systems memory consolidation catastrophic forgetting",
        "fallback_insight": (
            "Los sistemas complementarios equilibran aprendizaje rápido episódico con consolidación gradual "
            "semántica para evitar el olvido catastrófico al adquirir habilidades nuevas."
        ),
    },
    {
        "topic": "Microestructura de liquidez, deslizamiento y ejecución algorítmica",
        "domain": "finanzas",
        "query": "market microstructure order book liquidity slippage",
        "fallback_insight": (
            "La profundidad del libro de órdenes y el desequilibrio de flujo determinan el costo real de impacto; "
            "fragmentar órdenes según volumen y volatilidad reduce significativamente el deslizamiento."
        ),
    },
    {
        "topic": "Razonamiento neuro-simbólico y verificación formal de restricciones",
        "domain": "ciencia",
        "query": "neuro symbolic reasoning formal verification LLM",
        "fallback_insight": (
            "Integrar evaluación simbólica exacta (álgebra AST, lógica e inferencia bayesiana) con modelos "
            "neuronales elimina errores aritméticos y de consistencia lógica en cadenas largas."
        ),
    },
    {
        "topic": "Sistemas distribuidos tolerantes a fallos y recuperación por checkpoints",
        "domain": "ingenieria",
        "query": "fault tolerant distributed systems idempotency checkpoint recovery",
        "fallback_insight": (
            "La idempotencia en operaciones críticas y la reconciliación por estado persistente evitan "
            "acciones duplicadas tras desconexiones de red o reinicios abruptos."
        ),
    },
    {
        "topic": "Aprendizaje por refuerzo contextual UCB1 y muestreo de Thompson",
        "domain": "ia_agentes",
        "query": "contextual multi-armed bandit UCB1 Thompson sampling exploration",
        "fallback_insight": (
            "Equilibrar exploración y explotación mediante cotas de confianza superior (UCB1) o muestreo posterior "
            "de Thompson acelera la convergencia hacia políticas óptimas bajo incertidumbre."
        ),
    },
    {
        "topic": "Ingeniería de voz full-duplex de baja latencia y VAD adaptativo",
        "domain": "audio_voz",
        "query": "full duplex voice assistant VAD barge-in low latency acoustic echo",
        "fallback_insight": (
            "Combinar detección de actividad vocal adaptativa con cola de retención (hangover) y supresión "
            "de eco permite turnos naturales e interrupciones instantáneas sin cortar el habla."
        ),
    },
    {
        "topic": "Descubrimiento causal e inferencia contrafactual en grafos",
        "domain": "ciencia",
        "query": "causal discovery counterfactual structural causal models do-calculus",
        "fallback_insight": (
            "Distinguir correlación observacional de intervenciones estructurales permite predecir efectos "
            "de segundo y tercer orden ante cambios de régimen o políticas."
        ),
    },
    {
        "topic": "Teoría de juegos, equilibrios de Nash y diseño de mecanismos",
        "domain": "estrategia",
        "query": "game theory Nash equilibrium mechanism design incentive compatibility",
        "fallback_insight": (
            "Analizar las mejores respuestas mutuas y la compatibilidad de incentivos revela estrategias "
            "dominantes y previene equilibrios subóptimos en negociaciones y mercados."
        ),
    },
    {
        "topic": "Rendimiento asíncrono en Python, concurrencia sin bloqueos y profiling",
        "domain": "programacion",
        "query": "Python asyncio low latency concurrency event loop profiling",
        "fallback_insight": (
            "Aislar E/S bloqueante en hilos dedicados y evitar contención sobre locks compartidos mantiene "
            "el bucle asyncio receptivo por debajo de pocos milisegundos."
        ),
    },
    {
        "topic": "Meta-aprendizaje activo y generación automática de currículo",
        "domain": "aprendizaje_activo",
        "query": "active meta learning curriculum generation epistemic uncertainty",
        "fallback_insight": (
            "Priorizar ejemplos donde la incertidumbre epistémica y el impacto práctico son máximos multiplica "
            "la tasa de adquisición de conocimiento útil por iteración."
        ),
    },
)


def _strip_html(raw: str) -> str:
    no_script = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw or "", flags=re.IGNORECASE | re.DOTALL)
    clean = re.sub(r"<[^>]+>", " ", no_script)
    clean = html.unescape(clean)
    return re.sub(r"\s+", " ", clean).strip()


def _sanitize_untrusted_excerpt(source_url: str, raw_text: str, max_chars: int = 650) -> tuple[str, list[str]]:
    alerts = PromptInjectionGuard.detect(raw_text)
    if not raw_text:
        return "", alerts
    lines = re.split(r"(?<=[.!?])\s+|\n+", raw_text)
    safe_lines: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        if PromptInjectionGuard.detect(s):
            continue
        safe_lines.append(s)
    joined = redact_secrets(" ".join(safe_lines).strip())
    if not joined and alerts:
        return "[Contenido descartado por marcador de inyección de instrucciones]", alerts
    return joined[:max_chars], alerts


def _extract_key_principles(sources: list[dict[str, Any]], fallback_insight: str, max_items: int = 4) -> list[str]:
    """Extracts crisp, non-overlapping key sentences from verified background sources."""
    principles: list[str] = []
    seen_token_sets: list[set[str]] = []

    def _try_add(sentence: str) -> None:
        if len(principles) >= max_items:
            return
        s = re.sub(r"\s+", " ", (sentence or "").strip())
        if len(s) < 35 or len(s) > 240:
            return
        toks = {t for t in re.findall(r"[^\W_]{4,}", s.lower(), flags=re.UNICODE)}
        if not toks:
            return
        for prev in seen_token_sets:
            overlap = len(toks & prev) / float(max(1, min(len(toks), len(prev))))
            if overlap >= 0.65:
                return
        seen_token_sets.append(toks)
        principles.append(s)

    for src in sources:
        snip = str(src.get("snippet") or "")
        for part in re.split(r"(?<=[.!?])\s+|\n+", snip):
            _try_add(part)
            if len(principles) >= max_items:
                break
        if len(principles) >= max_items:
            break

    if not principles and fallback_insight:
        _try_add(fallback_insight)
        if not principles:
            principles.append(fallback_insight.strip()[:240])
    return principles[:max_items]


def _safe_int(value: Any, default: int) -> int:
    try:
        if isinstance(value, bool) or value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _score_source_relevance(query: str, title: str, snippet: str) -> float:
    """Scores a fetched background source by query term coverage and information density."""
    q_tokens = {t for t in re.findall(r"[^\W_]{3,}", (query or "").lower(), flags=re.UNICODE)}
    body_tokens = {t for t in re.findall(r"[^\W_]{3,}", f"{title} {snippet}".lower(), flags=re.UNICODE)}
    overlap = (len(q_tokens & body_tokens) / float(len(q_tokens))) if q_tokens else 0.0
    length_bonus = min(1.0, len((snippet or "").strip()) / 400.0)
    return round(overlap * 0.7 + length_bonus * 0.3, 4)


class AutonomousWebLearner:
    """
    Autonomous background internet learner:
    - Selects high-value topics proactively from knowledge gaps, user profile, or rotating curiosity frontier
      when given an open-ended learning request.
    - Fetches verified background sources via lightweight HTTP APIs (Wikipedia ES, arXiv, Crossref, DuckDuckGo Lite)
      WITHOUT ever opening the user's visible Chrome window or bypassing CAPTCHAs/logins.
    - Sanitizes all external content via PromptInjectionGuard and persists insights into ContinuousLearningEngine
      and DeepWorldModelEngine.
    """

    def __init__(
        self,
        *,
        learning: Any = None,
        world_model: Any = None,
        hermes: Any = None,
        adaptive_learner: Any = None,
        event_bus: Any = None,
        data_dir: Path | None = None,
        offline_only: bool = False,
        timeout_s: float = 8.0,
    ) -> None:
        self.learning = learning
        self.world_model = world_model
        self.hermes = hermes
        self.adaptive_learner = adaptive_learner
        self.event_bus = event_bus
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.offline_only = bool(offline_only)
        self._lock = threading.RLock()
        self._pending_proposals: list[dict[str, str]] = []
        self._rejected_topics: set[str] = set()
        self._http = LazyHttpxClient(
            lambda _t=timeout_s: httpx.Client(
                timeout=_t,
                follow_redirects=True,
                headers={"User-Agent": "JARVIS-AutonomousLearner/5.4 (+local-owner-assistant)"},
            )
        )

    def _emit_progress(self, stage: str, detail: str) -> None:
        if self.event_bus is None:
            return
        try:
            self.event_bus.publish(
                "agent.research_progress",
                {"stage": stage, "detail": detail[:240]},
            )
        except Exception:
            pass

    def _fetch_via_isolated_agent_browser(self, query: str, *, max_sources: int = 2) -> list[dict[str, Any]]:
        """Fetches search snippets via JARVIS's own isolated headless browser profile (`agent_research_browser`)."""
        if self.offline_only or not (query or "").strip():
            return []
        out: list[dict[str, Any]] = []
        try:
            from playwright.sync_api import sync_playwright

            profile_dir = (self.data_dir or Path("data")) / "agent_research_browser"
            profile_dir.mkdir(parents=True, exist_ok=True)
            url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
            with sync_playwright() as pw:
                ctx = pw.chromium.launch_persistent_context(
                    user_data_dir=str(profile_dir),
                    channel="chrome",
                    headless=True,
                )
                try:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=6000)
                    html_txt = page.content() or ""
                finally:
                    ctx.close()
            low_h = html_txt.lower()
            if any(m in low_h for m in _CAPTCHA_MARKERS):
                return []
            links = re.findall(
                r'<a[^>]+class=["\'][^"\']*result__a[^"\']*["\'][^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                html_txt,
                flags=re.IGNORECASE | re.DOTALL,
            )
            snips = re.findall(
                r'<a[^>]+class=["\'][^"\']*result__snippet[^"\']*["\'][^>]*>(.*?)</a>',
                html_txt,
                flags=re.IGNORECASE | re.DOTALL,
            )
            for idx, (href, raw_t) in enumerate(links[:max_sources]):
                raw_snip = _strip_html(snips[idx]) if idx < len(snips) else _strip_html(raw_t)
                snip, alerts = _sanitize_untrusted_excerpt(href, raw_snip)
                if not snip:
                    continue
                out.append({
                    "source_type": "isolated_agent_browser",
                    "title": redact_secrets(_strip_html(raw_t)[:160]),
                    "url": href,
                    "snippet": snip,
                    "wrapped_preview": PromptInjectionGuard.wrap_untrusted(href, snip),
                    "injection_alerts": alerts,
                })
        except Exception:
            return []
        return out

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def _recent_learned_blob(self) -> str:
        if self.learning is None:
            return ""
        try:
            res = self.learning.recall("", top_k=40)
            parts = [str(it.get("content") or "") for it in (res.get("lessons") or [])]
            return " ".join(parts).lower()
        except Exception:
            return ""

    def select_topics(self, topic_hint: str = "", max_topics: int = 2) -> list[dict[str, str]]:
        k = max(1, min(3, _safe_int(max_topics, 2)))
        hint = (topic_hint or "").strip()
        if hint:
            dom = "finanzas" if any(w in hint.lower() for w in ("trad", "btc", "mercad", "finan", "inver", "cvar")) else "general"
            return [{
                "topic": hint[:120],
                "domain": dom,
                "query": hint[:120],
                "reason": "pista_del_usuario",
                "fallback_insight": (
                    f"Estudio autónomo sobre {hint}: analizar principios base, variables causales críticas y riesgos prácticos."
                ),
            }]

        seen_blob = self._recent_learned_blob()
        chosen: list[dict[str, str]] = []
        seen_topics: set[str] = set()

        def _add_candidate(item: dict[str, str]) -> None:
            if len(chosen) >= k:
                return
            t_low = item["topic"].strip().lower()
            if not t_low or t_low in seen_topics:
                return
            with self._lock:
                if t_low in self._rejected_topics:
                    return
            key_words = [w for w in re.findall(r"[a-z0-9]{5,}", t_low) if w not in ("sobre", "para", "entre")]
            if key_words and sum(1 for w in key_words[:3] if w in seen_blob) >= min(2, len(key_words)):
                return
            seen_topics.add(t_low)
            chosen.append(item)

        # 1. Knowledge gaps from AdaptivePolicyLearner (if specific, not generic fallback prompt)
        if self.adaptive_learner is not None:
            try:
                gaps = self.adaptive_learner.detect_knowledge_gaps()
                for q in gaps.get("active_learning_questions") or []:
                    qs = str(q).strip()
                    if "métricas de rendimiento diario" in qs or "fuentes locales de documentos" in qs:
                        continue
                    clean_q = re.sub(r"[¿?']", "", qs)[:90].strip()
                    if clean_q:
                        _add_candidate({
                            "topic": clean_q,
                            "domain": "aprendizaje_activo",
                            "query": clean_q,
                            "reason": "brecha_epistemica_detectada",
                            "fallback_insight": f"Cierre de brecha detectada sobre '{clean_q}' mediante contraste empírico.",
                        })
            except Exception:
                pass

        # 2. User profile interests (Hermes)
        if self.hermes is not None and len(chosen) < k:
            try:
                prof_lines = self.hermes.profile.compact_summary(max_items=6)
                for pl in prof_lines:
                    low_p = pl.lower()
                    if "trading" in low_p or "cripto" in low_p or "mercado" in low_p:
                        _add_candidate(dict(_CURIOSITY_FRONTIER[1]) | {"reason": "perfil_usuario_finanzas"})
                    elif "python" in low_p or "código" in low_p or "codigo" in low_p or "ia" in low_p:
                        _add_candidate(dict(_CURIOSITY_FRONTIER[0]) | {"reason": "perfil_usuario_tecnologia"})
            except Exception:
                pass

        # 2.5 Recent user conversation interest detector
        store = getattr(self.learning, "store", None) if self.learning is not None else None
        if store is not None and len(chosen) < k and hasattr(store, "get_recent_conversation_turns"):
            try:
                turns = store.get_recent_conversation_turns(limit=12)
                user_blob = " ".join(
                    str(t.get("content") or "")
                    for t in turns[-10:]
                    if str(t.get("role") or "") == "user"
                ).lower()
                theme_map: tuple[tuple[tuple[str, ...], int], ...] = (
                    (("trading", "mercado", "btc", "riesgo", "cvar"), 1),
                    (("voz", "audio", "latencia", "micrófono", "microfono", "escuch"), 9),
                    (("whatsapp", "automat", "ventana", "antigravity"), 2),
                    (("python", "program", "agente", "código", "codigo", "async"), 12),
                    (("ciencia", "investig", "causal", "experimento"), 10),
                    (("seguridad", "prompt", "inyecci"), 3),
                )
                for keywords, idx_f in theme_map:
                    if len(chosen) >= k:
                        break
                    if idx_f < len(_CURIOSITY_FRONTIER) and any(kw in user_blob for kw in keywords):
                        _add_candidate(dict(_CURIOSITY_FRONTIER[idx_f]) | {"reason": "interes_conversacion_reciente"})
            except Exception:
                pass

        # 3. Rotating curiosity frontier catalog (never repeating already-mastered items if fresh ones exist)
        rot_idx = int(time.time() // 60) % len(_CURIOSITY_FRONTIER)
        ordered = list(_CURIOSITY_FRONTIER[rot_idx:]) + list(_CURIOSITY_FRONTIER[:rot_idx])
        for entry in ordered:
            _add_candidate(dict(entry) | {"reason": "iniciativa_propia"})

        # 4. If everything was already seen earlier, still pick next frontier entry cleanly
        if not chosen:
            chosen.append(dict(ordered[0]) | {"reason": "profundizacion_continua"})
        return chosen[:k]

    def propose_topics(self, *, topic_hint: str = "", max_topics: int = 2) -> dict[str, Any]:
        """Selects 1-2 candidate research topics and waits for explicit user approval without starting research."""
        selected = self.select_topics(topic_hint=topic_hint, max_topics=max_topics)
        with self._lock:
            self._pending_proposals = [dict(x) for x in selected]
        topic_names = [str(x.get("topic") or "").strip() for x in selected if str(x.get("topic") or "").strip()]
        joined = " y ".join(topic_names) if topic_names else "aprendizaje técnico autónomo"
        proposal_msg = (
            f"Me gustaría investigar sobre {joined}. "
            "¿Me das permiso para seguir adelante con eso o prefieres otro tema?"
        )
        return {
            "ok": True,
            "action": "propose",
            "investigation_started": False,
            "authorized_to_investigate": False,
            "requires_user_approval": True,
            "browser_opened": False,
            "persisted_count": 0,
            "proposed_topics": selected,
            "proposal_message_es": proposal_msg,
        }

    def reject_pending_topics(self, *, reason: str = "") -> dict[str, Any]:
        """Rejects the currently proposed research topics without starting any investigation."""
        with self._lock:
            rejected = [str(x.get("topic") or "").strip() for x in self._pending_proposals if str(x.get("topic") or "").strip()]
            domains = [str(x.get("domain") or "general") for x in self._pending_proposals]
            for name in rejected:
                self._rejected_topics.add(name.lower())
            self._pending_proposals.clear()
        if self.adaptive_learner is not None:
            for dom in domains or ["general"]:
                try:
                    self.adaptive_learner.record_reward(domain=dom, strategy="autonomous_topic_proposal", reward=-0.75)
                except Exception:
                    pass
        return {
            "ok": True,
            "action": "reject",
            "rejected_topics": rejected,
            "reason": (reason or "Rechazado por el usuario").strip(),
            "investigation_started": False,
            "authorized_to_investigate": False,
            "browser_opened": False,
            "persisted_count": 0,
            "message_es": "Entendido, descarto esa propuesta y no investigaré ese tema. Dime qué tema prefieres o te propongo otro.",
        }

    def get_pending_proposals(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(x) for x in self._pending_proposals]

    def fetch_background_sources(self, query: str, *, max_sources: int = 3) -> list[dict[str, Any]]:
        if self.offline_only or not (query or "").strip():
            return []
        collected: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        limit = max(1, min(5, _safe_int(max_sources, 3)))

        def _append(source_type: str, title: str, url: str, raw_snippet: str) -> None:
            if len(collected) >= limit or not url or url in seen_urls:
                return
            snippet, alerts = _sanitize_untrusted_excerpt(url, raw_snippet)
            if not snippet:
                return
            seen_urls.add(url)
            collected.append({
                "source_type": source_type,
                "title": redact_secrets(title[:160]),
                "url": url,
                "snippet": snippet,
                "wrapped_preview": PromptInjectionGuard.wrap_untrusted(url, snippet),
                "injection_alerts": alerts,
            })

        # Source 1: Wikipedia ES OpenSearch + Summary REST API
        wiki_es_hits = 0
        try:
            r = self._http.get(
                "https://es.wikipedia.org/w/api.php",
                params={"action": "opensearch", "search": query, "limit": 2, "format": "json"},
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list) and len(data) >= 4:
                    titles = data[1] or []
                    urls = data[3] or []
                    for t, u in zip(titles[:2], urls[:2]):
                        sum_url = f"https://es.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(str(t))}"
                        sr = self._http.get(sum_url)
                        extract = ""
                        if sr.status_code == 200:
                            extract = str(sr.json().get("extract") or "")
                        before_len = len(collected)
                        _append("wikipedia_es", str(t), str(u), extract)
                        if len(collected) > before_len:
                            wiki_es_hits += 1
        except Exception:
            pass

        # Source 1b: Wikipedia EN fallback for deep technical/scientific coverage when Wikipedia ES < 2 hits
        if wiki_es_hits < 2 and len(collected) < limit:
            try:
                r_en = self._http.get(
                    "https://en.wikipedia.org/w/api.php",
                    params={"action": "opensearch", "search": query, "limit": 2, "format": "json"},
                )
                if r_en.status_code == 200:
                    data_en = r_en.json()
                    if isinstance(data_en, list) and len(data_en) >= 4:
                        titles_en = data_en[1] or []
                        urls_en = data_en[3] or []
                        for t, u in zip(titles_en[:2], urls_en[:2]):
                            sum_url_en = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(str(t))}"
                            sr_en = self._http.get(sum_url_en)
                            extract_en = ""
                            if sr_en.status_code == 200:
                                extract_en = str(sr_en.json().get("extract") or "")
                            _append("wikipedia_en", str(t), str(u), extract_en)
            except Exception:
                pass

        # Source 2: DuckDuckGo Lite HTML (strict no-CAPTCHA bypass)
        if len(collected) < limit:
            try:
                dr = self._http.get("https://lite.duckduckgo.com/lite/", params={"q": query})
                if dr.status_code == 200:
                    html_txt = dr.text or ""
                    low_h = html_txt.lower()
                    if not any(m in low_h for m in _CAPTCHA_MARKERS):
                        links = re.findall(
                            r'<a[^>]+class=["\'][^"\']*result-link[^"\']*["\'][^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                            html_txt,
                            flags=re.IGNORECASE | re.DOTALL,
                        )
                        snips = re.findall(
                            r'<td[^>]+class=["\'][^"\']*result-snippet[^"\']*["\'][^>]*>(.*?)</td>',
                            html_txt,
                            flags=re.IGNORECASE | re.DOTALL,
                        )
                        for idx, (href, raw_t) in enumerate(links[:3]):
                            snip_txt = _strip_html(snips[idx]) if idx < len(snips) else _strip_html(raw_t)
                            _append("duckduckgo_lite", _strip_html(raw_t), href, snip_txt)
            except Exception:
                pass

        # Source 3: arXiv Atom API
        if len(collected) < limit:
            try:
                ar = self._http.get(
                    "https://export.arxiv.org/api/query",
                    params={"search_query": f"all:{query}", "start": 0, "max_results": 2},
                )
                if ar.status_code == 200 and "<entry>" in ar.text:
                    root = ET.fromstring(ar.text)
                    ns = {"atom": "http://www.w3.org/2005/Atom"}
                    for ent in root.findall("atom:entry", ns)[:2]:
                        t = (ent.findtext("atom:title", default="", namespaces=ns) or "").strip()
                        sm = (ent.findtext("atom:summary", default="", namespaces=ns) or "").strip()
                        u = (ent.findtext("atom:id", default="", namespaces=ns) or "").strip()
                        _append("arxiv", t, u, sm)
            except Exception:
                pass

        # Source 4: Crossref Works API
        if len(collected) < limit:
            try:
                cr = self._http.get(
                    "https://api.crossref.org/works",
                    params={"query": query, "rows": 2, "select": "DOI,title,abstract,URL"},
                )
                if cr.status_code == 200:
                    items = (cr.json().get("message") or {}).get("items") or []
                    for it in items[:2]:
                        t_list = it.get("title") or []
                        t = str(t_list[0]) if t_list else str(it.get("DOI") or "Artículo")
                        u = str(it.get("URL") or (f"https://doi.org/{it.get('DOI')}" if it.get("DOI") else ""))
                        abst = _strip_html(str(it.get("abstract") or t))
                        _append("crossref", t, u, abst)
            except Exception:
                pass

        # Source 5: Isolated headless agent browser fallback when HTTP APIs yielded < 2 sources
        if len(collected) < 2 and len(collected) < limit:
            for brow_src in self._fetch_via_isolated_agent_browser(query, max_sources=limit - len(collected)):
                _append(
                    str(brow_src.get("source_type") or "isolated_agent_browser"),
                    str(brow_src.get("title") or ""),
                    str(brow_src.get("url") or ""),
                    str(brow_src.get("snippet") or ""),
                )

        for s in collected:
            s["relevance_score"] = _score_source_relevance(query, str(s.get("title") or ""), str(s.get("snippet") or ""))
        collected.sort(key=lambda s: float(s.get("relevance_score", 0.0)), reverse=True)
        return collected[:limit]

    def learn_autonomously(
        self,
        *,
        topic_hint: str = "",
        max_topics: int = 2,
        use_web: bool = True,
        dry_run: bool = False,
        source_overrides: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        selected = self.select_topics(topic_hint=topic_hint, max_topics=max_topics)
        self._emit_progress(
            "starting",
            "Investigando en navegador aislado: " + ", ".join(x["topic"][:60] for x in selected),
        )
        chosen_topics: list[dict[str, Any]] = []
        all_sources: list[dict[str, Any]] = []
        total_alerts = 0
        persisted_count = 0
        total_principles = 0
        total_edges = 0
        rl_rewards_recorded = 0
        summary_parts: list[str] = []

        for item in selected:
            t_name = item["topic"]
            domain = item["domain"]
            query = item["query"]

            raw_sources: list[dict[str, Any]] = []
            if isinstance(source_overrides, list):
                for ov in source_overrides[:4]:
                    if not isinstance(ov, dict):
                        continue
                    u = str(ov.get("url") or "https://example.org/override")
                    t = str(ov.get("title") or t_name)
                    raw_txt = str(ov.get("snippet") or ov.get("text") or "")
                    snip, alerts = _sanitize_untrusted_excerpt(u, raw_txt)
                    total_alerts += len(alerts)
                    if snip:
                        raw_sources.append({
                            "source_type": str(ov.get("source_type") or "override"),
                            "title": redact_secrets(t[:160]),
                            "url": u,
                            "snippet": snip,
                            "wrapped_preview": PromptInjectionGuard.wrap_untrusted(u, snip),
                            "injection_alerts": alerts,
                        })
            elif use_web and not self.offline_only and not dry_run:
                raw_sources = self.fetch_background_sources(query, max_sources=3)
                for src in raw_sources:
                    total_alerts += len(src.get("injection_alerts") or [])

            top_src = f" — {raw_sources[0]['title'][:60]}" if raw_sources else ""
            self._emit_progress(
                "sources_found",
                f"{len(raw_sources)} fuentes sobre {t_name[:70]}{top_src}",
            )

            key_principles = _extract_key_principles(raw_sources, item["fallback_insight"])
            total_principles += len(key_principles)
            principles_line = " • ".join(key_principles)

            if raw_sources:
                key_points = [f"{s['title']}: {s['snippet'][:240]}" for s in raw_sources[:3]]
                distilled = (
                    f"Investigación autónoma en segundo plano sobre '{t_name}' ({len(raw_sources)} fuentes): "
                    + " | ".join(key_points)
                    + (f" || Principios clave: {principles_line}" if principles_line else "")
                )
            else:
                distilled = (
                    f"Autoaprendizaje autónomo local sobre '{t_name}': {item['fallback_insight']} "
                    + (f"Principios clave: {principles_line} " if principles_line else "")
                    + f"(criterio={item['reason']})."
                )

            mem_key = ""
            graph_edges = 0
            if not dry_run:
                if self.learning is not None:
                    l_res = self.learning.learn(
                        t_name,
                        distilled,
                        category=domain,
                        source="autonomous_web_learning",
                        confidence=0.90 if raw_sources else 0.78,
                        tags=[domain, "autonomo", item["reason"]],
                    )
                    if l_res.get("ok"):
                        mem_key = str(l_res.get("memory_key") or "")
                        persisted_count += 1
                if self.world_model is not None:
                    wm_res = self.world_model.deep_self_learn(
                        topic=t_name,
                        experience_or_text=distilled,
                        domain=domain,
                    )
                    if wm_res.get("ok"):
                        graph_edges = int(wm_res.get("total_graph_edges") or 0)
                        total_edges += graph_edges
                if self.adaptive_learner is not None:
                    try:
                        strat = "autonomous_web_multisource" if raw_sources else "autonomous_local_synthesis"
                        rw = 0.92 if len(raw_sources) >= 2 else (0.78 if raw_sources else 0.55)
                        self.adaptive_learner.record_reward(domain=domain, strategy=strat, reward=rw)
                        rl_rewards_recorded += 1
                    except Exception:
                        pass

            chosen_topics.append({
                "topic": t_name,
                "domain": domain,
                "reason": item["reason"],
                "sources_count": len(raw_sources),
                "memory_key": mem_key,
                "total_graph_edges": graph_edges,
                "key_principles": key_principles,
                "distilled_insight": distilled[:360],
            })
            all_sources.extend(raw_sources)
            summary_parts.append(f"{t_name} ({len(raw_sources)} fuentes): {distilled[:180]}")

        chosen_names = {str(c.get("topic") or "").strip().lower() for c in chosen_topics}
        seen_blob_after = self._recent_learned_blob()
        next_recommended_topics: list[str] = []
        for entry in _CURIOSITY_FRONTIER:
            if len(next_recommended_topics) >= 2:
                break
            et = entry["topic"]
            if et.lower() in chosen_names:
                continue
            kw = [w for w in re.findall(r"[a-z0-9]{5,}", et.lower()) if w not in ("sobre", "para", "entre")]
            if kw and sum(1 for w in kw[:3] if w in seen_blob_after) >= min(2, len(kw)):
                continue
            next_recommended_topics.append(et)

        learning_velocity_score = round(
            min(
                100.0,
                persisted_count * 25.0 + len(all_sources) * 10.0 + total_principles * 6.0 + min(20.0, total_edges * 2.0),
            ),
            1,
        )

        learned_summary_es = (
            "Elegí por iniciativa propia investigar sin abrir tu navegador: "
            + " || ".join(summary_parts)
        )
        return {
            "ok": True,
            "autonomous_selection": not bool((topic_hint or "").strip()),
            "browser_opened": False,
            "browser_engine": "isolated_headless_agent_browser",
            "offline_mode": bool(self.offline_only or not use_web),
            "chosen_topics": chosen_topics,
            "sources": [
                {"source_type": s["source_type"], "title": s["title"], "url": s["url"], "snippet": s["snippet"]}
                for s in all_sources[:6]
            ],
            "persisted_count": persisted_count,
            "injection_alerts": total_alerts,
            "learning_velocity_score": learning_velocity_score,
            "rl_rewards_recorded": rl_rewards_recorded,
            "next_recommended_topics": next_recommended_topics,
            "learned_summary_es": learned_summary_es,
        }


def register_autonomous_learner_tool(
    registry: InMemoryToolRegistry,
    *,
    learning: Any = None,
    world_model: Any = None,
    hermes: Any = None,
    adaptive_learner: Any = None,
    event_bus: Any = None,
    data_dir: Path | None = None,
    offline_only: bool = False,
) -> AutonomousWebLearner:
    learner = AutonomousWebLearner(
        learning=learning,
        world_model=world_model,
        hermes=hermes,
        adaptive_learner=adaptive_learner,
        event_bus=event_bus,
        data_dir=data_dir,
        offline_only=offline_only,
    )

    def handler(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "investigate").strip().lower()
        max_t = _safe_int(args.get("max_topics"), 2)
        if act == "propose" or bool(args.get("propose_only", False)):
            return learner.propose_topics(
                topic_hint=str(args.get("topic_hint") or ""),
                max_topics=max_t,
            )
        if act == "reject":
            return learner.reject_pending_topics(reason=str(args.get("reason") or ""))
        if act not in ("investigate", "approve"):
            return {
                "ok": False,
                "action": act,
                "browser_opened": False,
                "error": f"Acción de aprendizaje autónomo no soportada: '{act}'. Usa 'propose', 'approve', 'reject' o 'investigate'.",
            }
        hint = str(args.get("topic_hint") or "")
        if act == "approve" and not hint.strip():
            pending = learner.get_pending_proposals()
            if pending:
                hint = str(pending[0].get("topic") or "")
        with learner._lock:
            learner._pending_proposals.clear()
        return learner.learn_autonomously(
            topic_hint=hint,
            max_topics=max_t,
            use_web=bool(args.get("use_web", True)),
            dry_run=bool(args.get("dry_run", False)),
            source_overrides=args.get("source_overrides") if isinstance(args.get("source_overrides"), list) else None,
        )

    def verify(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and not bool(out.get("browser_opened", True))
        return VerificationResult(
            verified=ok,
            strategy="autonomous_learning_persisted",
            evidence={
                "action": (out or {}).get("action", "investigate"),
                "topics": [c.get("topic") for c in (out or {}).get("chosen_topics", (out or {}).get("proposed_topics", []))],
                "sources_count": len((out or {}).get("sources", [])),
                "persisted_count": (out or {}).get("persisted_count", 0),
                "browser_opened": (out or {}).get("browser_opened"),
            },
        )

    registry.register(
        ToolSpec(
            name="autonomous_web_self_learn",
            description=(
                "Propone temas candidatos (`action='propose'`) para esperar aprobación ('adelante'/'no'), "
                "registra rechazo (`action='reject'`), o investiga en Internet en segundo plano "
                "(`action='investigate'|'approve'`) SIN abrir el Chrome del usuario y guarda en memoria SQLite/RAG."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["background_web_fetch", "memory_write"],
            reversible=True,
            verification_strategy="autonomous_learning_persisted",
            parameters_schema={
                "action": "string",
                "topic_hint": "string",
                "max_topics": "integer",
                "use_web": "boolean",
                "dry_run": "boolean",
                "propose_only": "boolean",
                "reason": "string",
            },
        ),
        handler,
        verify,
        untrusted_output=True,
    )
    return learner
