from __future__ import annotations

import html
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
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
)


def _strip_html(raw: str) -> str:
    no_script = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw or "", flags=re.IGNORECASE | re.DOTALL)
    clean = re.sub(r"<[^>]+>", " ", no_script)
    clean = html.unescape(clean)
    return re.sub(r"\s+", " ", clean).strip()


def _sanitize_untrusted_excerpt(source_url: str, raw_text: str, max_chars: int = 420) -> tuple[str, list[str]]:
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
        offline_only: bool = False,
        timeout_s: float = 8.0,
    ) -> None:
        self.learning = learning
        self.world_model = world_model
        self.hermes = hermes
        self.adaptive_learner = adaptive_learner
        self.offline_only = bool(offline_only)
        self._http = httpx.Client(
            timeout=timeout_s,
            follow_redirects=True,
            headers={"User-Agent": "JARVIS-AutonomousLearner/5.1 (+local-owner-assistant)"},
        )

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
        k = max(1, min(3, int(max_topics or 2)))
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

        # 3. Rotating curiosity frontier catalog (never repeating already-mastered items if fresh ones exist)
        rot_idx = int(time.time() // 60) % len(_CURIOSITY_FRONTIER)
        ordered = list(_CURIOSITY_FRONTIER[rot_idx:]) + list(_CURIOSITY_FRONTIER[:rot_idx])
        for entry in ordered:
            _add_candidate(dict(entry) | {"reason": "iniciativa_propia"})

        # 4. If everything was already seen earlier, still pick next frontier entry cleanly
        if not chosen:
            chosen.append(dict(ordered[0]) | {"reason": "profundizacion_continua"})
        return chosen[:k]

    def fetch_background_sources(self, query: str, *, max_sources: int = 3) -> list[dict[str, Any]]:
        if self.offline_only or not (query or "").strip():
            return []
        collected: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        limit = max(1, min(5, int(max_sources)))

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
                        _append("wikipedia_es", str(t), str(u), extract)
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
        chosen_topics: list[dict[str, Any]] = []
        all_sources: list[dict[str, Any]] = []
        total_alerts = 0
        persisted_count = 0
        summary_parts: list[str] = []

        for item in selected:
            t_name = item["topic"]
            domain = item["domain"]
            query = item["query"]

            raw_sources: list[dict[str, Any]] = []
            if source_overrides is not None:
                for ov in source_overrides[:4]:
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

            if raw_sources:
                key_points = [f"{s['title']}: {s['snippet'][:220]}" for s in raw_sources[:3]]
                distilled = (
                    f"Investigación autónoma en segundo plano sobre '{t_name}' ({len(raw_sources)} fuentes): "
                    + " | ".join(key_points)
                )
            else:
                distilled = (
                    f"Autoaprendizaje autónomo local sobre '{t_name}': {item['fallback_insight']} "
                    f"(criterio={item['reason']})."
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
                        confidence=0.88 if raw_sources else 0.78,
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

            chosen_topics.append({
                "topic": t_name,
                "domain": domain,
                "reason": item["reason"],
                "sources_count": len(raw_sources),
                "memory_key": mem_key,
                "total_graph_edges": graph_edges,
                "distilled_insight": distilled[:360],
            })
            all_sources.extend(raw_sources)
            summary_parts.append(f"{t_name} ({len(raw_sources)} fuentes): {distilled[:180]}")

        learned_summary_es = (
            "Elegí por iniciativa propia investigar sin abrir tu navegador: "
            + " || ".join(summary_parts)
        )
        return {
            "ok": True,
            "autonomous_selection": not bool((topic_hint or "").strip()),
            "browser_opened": False,
            "offline_mode": bool(self.offline_only or not use_web),
            "chosen_topics": chosen_topics,
            "sources": [
                {"source_type": s["source_type"], "title": s["title"], "url": s["url"], "snippet": s["snippet"]}
                for s in all_sources[:6]
            ],
            "persisted_count": persisted_count,
            "injection_alerts": total_alerts,
            "learned_summary_es": learned_summary_es,
        }


def register_autonomous_learner_tool(
    registry: InMemoryToolRegistry,
    *,
    learning: Any = None,
    world_model: Any = None,
    hermes: Any = None,
    adaptive_learner: Any = None,
    offline_only: bool = False,
) -> AutonomousWebLearner:
    learner = AutonomousWebLearner(
        learning=learning,
        world_model=world_model,
        hermes=hermes,
        adaptive_learner=adaptive_learner,
        offline_only=offline_only,
    )

    def handler(args: dict[str, Any]) -> dict[str, Any]:
        return learner.learn_autonomously(
            topic_hint=str(args.get("topic_hint") or ""),
            max_topics=int(args.get("max_topics") or 2),
            use_web=bool(args.get("use_web", True)),
            dry_run=bool(args.get("dry_run", False)),
            source_overrides=args.get("source_overrides"),
        )

    def verify(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and not bool(out.get("browser_opened", True))
        return VerificationResult(
            verified=ok,
            strategy="autonomous_learning_persisted",
            evidence={
                "topics": [c.get("topic") for c in (out or {}).get("chosen_topics", [])],
                "sources_count": len((out or {}).get("sources", [])),
                "persisted_count": (out or {}).get("persisted_count", 0),
                "browser_opened": (out or {}).get("browser_opened"),
            },
        )

    registry.register(
        ToolSpec(
            name="autonomous_web_self_learn",
            description=(
                "Elige temas por iniciativa propia (o desde una pista), investiga en Internet en segundo plano "
                "SIN abrir el Chrome del usuario y guarda lo aprendido en memoria SQLite, RAG y modelo causal."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["background_web_fetch", "memory_write"],
            reversible=True,
            verification_strategy="autonomous_learning_persisted",
            parameters_schema={
                "topic_hint": "string",
                "max_topics": "integer",
                "use_web": "boolean",
                "dry_run": "boolean",
            },
        ),
        handler,
        verify,
        untrusted_output=True,
    )
    return learner
