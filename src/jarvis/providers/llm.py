from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from jarvis.core.interfaces import SecretStore
from jarvis.memory.learning import parse_learning_instruction
from jarvis.observability.metrics import MetricsRegistry
from jarvis.tools.google_flow_anime import parse_anime_request_params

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
        r"|,\s*(?=(?:abre|abrir|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|inicia|ejecuta|enfoca)\b)"
        r"|\s+y\s+(?=(?:abre|abrir|entra(?:\s+directamente)?\s+(?:a|en)|ve\s+a|inicia|ejecuta|enfoca)\b)",
        flags=re.IGNORECASE,
    )
    _SEQUENTIAL_RE = re.compile(r"^\s*(?:y\s+)?(?:luego|despu[eé]s)\s*$", flags=re.IGNORECASE)
    _NON_SPLIT_PREFIXES = (
        "aprende", "capta", "captura", "recuerda siempre", "guarda esta regla",
        "ten en cuenta", "crea una skill", "crea skill", "mejora la skill", "parcha la skill",
        "genera un video", "crea un video", "haz un video", "produce un video",
    )
    _WEB_SITE_PATTERNS: tuple[tuple[str, str], ...] = (
        ("tradingview", "https://www.tradingview.com/chart/"),
        ("binance", "https://www.binance.com"),
        ("facebook", "https://www.facebook.com"),
        ("youtube", "https://www.youtube.com"),
        ("instagram", "https://www.instagram.com/direct/inbox/"),
        ("whatsapp", "https://web.whatsapp.com"),
        ("messenger", "https://www.messenger.com"),
        ("gmail", "https://mail.google.com"),
        ("chatgpt", "https://chatgpt.com"),
        ("github", "https://github.com"),
        ("twitter", "https://x.com/messages"),
        ("x.com", "https://x.com/messages"),
        ("discord", "https://discord.com/channels/@me"),
        ("linkedin", "https://www.linkedin.com/messaging/"),
        ("tiktok", "https://www.tiktok.com/messages"),
        ("reddit", "https://www.reddit.com/chat"),
        ("netflix", "https://www.netflix.com"),
        ("spotify", "https://open.spotify.com"),
        ("twitch", "https://www.twitch.tv"),
        ("amazon", "https://www.amazon.com"),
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
        low = clean.lower()
        matches: list[tuple[int, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        occupied_spans: list[tuple[int, int]] = [
            (m.start(), m.end()) for m in re.finditer(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+", clean)
        ]

        def _overlaps(start: int, end: int) -> bool:
            return any(s < end and start < e for s, e in occupied_spans)

        def _record(start: int, end: int, url: str) -> None:
            occupied_spans.append((start, end))
            key = cls._url_dedupe_key(url)
            if key not in seen_keys:
                seen_keys.add(key)
                matches.append((start, url))

        for m in re.finditer(r"https?://[^\s'\",;]+", clean, flags=re.IGNORECASE):
            url = m.group(0).rstrip(").;:,")
            _record(m.start(), m.end(), url)

        for m in re.finditer(r"\bwww\.[a-z0-9\-]+(?:\.[a-z]{2,})+(?:/[^\s'\",;]*)?", clean, flags=re.IGNORECASE):
            if _overlaps(m.start(), m.end()):
                continue
            raw_dom = m.group(0).rstrip(").;:,")
            host_part, *rest = raw_dom.split("/", 1)
            url = f"https://{host_part.lower()}" + (f"/{rest[0]}" if rest else "")
            _record(m.start(), m.end(), url)

        for m in cls._BARE_DOMAIN_RE.finditer(clean):
            if _overlaps(m.start(), m.end()):
                continue
            raw_dom = m.group(1).rstrip(").;:,")
            host_part, *rest = raw_dom.split("/", 1)
            url = f"https://{host_part.lower()}" + (f"/{rest[0]}" if rest else "")
            _record(m.start(), m.end(), url)

        for kw, url in cls._WEB_SITE_PATTERNS:
            for m in re.finditer(rf"\b{re.escape(kw)}\b", low):
                if _overlaps(m.start(), m.end()):
                    continue
                _record(m.start(), m.end(), url)
                break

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
        low = clean.lower()
        if any(low.startswith(p) for p in self._NON_SPLIT_PREFIXES):
            return [(clean, False)] if clean else []

        # Collect quoted spans so connectors inside literals are never split
        quote_spans = [(m.start(), m.end()) for m in re.finditer(r"['\"][^'\"]*['\"]", clean)]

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
        return parts[:6] if parts else ([(clean, False)] if clean else [])

    def _plan_clauses(self, goal_text: str) -> tuple[list[dict[str, Any]], bool]:
        clauses = self._split_compound_clauses(goal_text)
        if len(clauses) <= 1:
            return self._plan_single_clause(goal_text, step_prefix="s"), True

        all_steps: list[dict[str, Any]] = []
        last_step_ids: list[str] = []
        complete = True
        for idx, (clause, is_seq) in enumerate(clauses, start=1):
            c_steps = self._plan_single_clause(clause, step_prefix="s")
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

    def _plan_single_clause(self, goal_text: str, *, step_prefix: str = "s") -> list[dict[str, Any]]:
        # Strip quoted paths/literals before keyword matching so path names (e.g. pytest temp dirs) never hijack intent
        unquoted_low = re.sub(r"['\"][^'\"]*['\"]", " ", goal_text).lower()
        non_url_low = re.sub(r"https?://\S+|\bwww\.\S+", " ", unquoted_low)
        non_url_low = self._BARE_DOMAIN_RE.sub(" ", non_url_low)
        steps: list[dict[str, Any]] = []

        # Deterministic intent extraction for offline / fallback planning (covering all Section 13 & v2 workflows)
        if any(
            k in unquoted_low
            for k in ("nota de voz", "mensaje de voz", "mensaje de audio", "audio por whatsapp", "audio en whatsapp", "audio a ")
        ) and ("whatsapp" in unquoted_low or "voz" in unquoted_low or "audio" in unquoted_low):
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
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Sintetizar y enviar nota de voz por WhatsApp",
                "tool_name": "send_whatsapp_voice_note",
                "arguments": {
                    "recipient": recipient,
                    "message": msg_txt or "Hola",
                    "send": True,
                },
                "expected_outcome": "Nota de voz sintetizada y enviada en WhatsApp Web",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("en qué pestaña", "en que pestana", "qué pestaña", "que pestana")):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Consultar al instante la pestaña o ventana activa",
                "tool_name": "get_instant_active_tab",
                "arguments": {},
                "expected_outcome": "Nombre exacto de la pestaña y aplicación en foco",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "whatsapp",
                "messenger",
                "facebook",
                "instagram",
                "telegram",
                "twitter",
                "discord",
                "linkedin",
                "tiktok",
                "red social",
                "redes sociales",
            )
        ) and any(w in unquoted_low for w in ("escribe", "escribir", "manda", "envía", "envia", "dile", "pon ")):
            plat = "active"
            for cand in ("whatsapp", "messenger", "facebook", "instagram", "telegram", "twitter", "discord", "linkedin", "tiktok"):
                if cand in unquoted_low:
                    plat = cand
                    break
            m_txt = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            m_diciendo = re.search(r"\b(?:diciendo|mensaje|texto)\s*:?\s*(.+)$", goal_text, flags=re.IGNORECASE)
            if m_txt:
                msg_txt = m_txt.group(1)
            elif m_diciendo:
                msg_txt = m_diciendo.group(1).strip()
            else:
                msg_txt = re.sub(r".*?\b(escribe|dile|manda|envía|envia|pon)\b\s*", "", goal_text, flags=re.IGNORECASE).strip()
            m_rec = re.search(
                r"\ba\s+([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,32}?)(?=\s+(?:diciendo|por|en|el mensaje|['\"])|$)",
                goal_text,
                flags=re.IGNORECASE,
            )
            recipient = m_rec.group(1).strip() if m_rec else ""
            if recipient.lower() in ("whatsapp", "messenger", "facebook", "instagram", "telegram", "twitter", "discord", "linkedin", "tiktok"):
                recipient = ""
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Escribir/enviar mensaje en {plat} usando Chrome propio",
                "tool_name": "send_social_message",
                "arguments": {
                    "platform": plat,
                    "recipient": recipient,
                    "message": msg_txt or "Hola",
                    "send": any(w in unquoted_low for w in ("envía", "envia", "manda")),
                },
                "expected_outcome": "Mensaje escrito/enviado en la red social solicitada",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("crea una skill", "crea skill", "mejora la skill", "parcha la skill", "actualiza la skill")):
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
            act = "patch" if any(w in unquoted_low for w in ("mejora", "parcha", "actualiza")) else "create"
            steps.append({
                "step_id": "s1",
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
            })
        elif any(k in unquoted_low for k in ("lista skills", "qué skills", "que skills", "mis habilidades", "habilidades aprendidas")):
            steps.append({
                "step_id": "s1",
                "title": "Listar índice ligero de skills Hermes",
                "tool_name": "skill_manage",
                "arguments": {"action": "list"},
                "expected_outcome": "Catálogo de habilidades disponibles",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("ver skill", "muestra skill", "abre skill")):
            s_name = re.sub(r".*?\b(?:ver|muestra|abre)\s+skill\b\s*", "", goal_text, flags=re.IGNORECASE).strip()
            steps.append({
                "step_id": "s1",
                "title": f"Cargar skill Hermes bajo demanda ({s_name or 'ultima'})",
                "tool_name": "skill_view",
                "arguments": {"name": s_name or "workflow"},
                "expected_outcome": "Manual SKILL.md completo cargado",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "busca en sesiones",
                "sesiones pasadas",
                "qué hicimos",
                "que hicimos",
                "de qué estábamos hablando",
                "de que estabamos hablando",
                "de qué hablamos",
                "de que hablamos",
                "qué hablamos",
                "que hablamos",
                "qué platicamos",
                "que platicamos",
                "hablamos hace un rato",
                "platicamos hace un rato",
            )
        ):
            steps.append({
                "step_id": "s1",
                "title": "Buscar historial cross-session Hermes",
                "tool_name": "session_search",
                "arguments": {"query": goal_text, "limit": 8},
                "expected_outcome": "Misiones previas, recuerdos y skills coincidentes",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("perfil de usuario", "mi perfil")) and not any(
            w in unquoted_low
            for w in (
                "chrome",
                "meet",
                "zoom",
                "teams",
                "jitsi",
                "webex",
                "whereby",
                "chanchito",
                "llamada",
                "reunión",
                "reunion",
            )
        ):
            steps.append({
                "step_id": "s1",
                "title": "Consultar modelo evolutivo de perfil de usuario",
                "tool_name": "user_profile_model",
                "arguments": {"action": "view"},
                "expected_outcome": "Preferencias y hábitos del usuario",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("delega a", "delega al", "subagente")):
            role, tool_name, tool_args = "memory", "session_search", {"query": goal_text}
            if "critic" in unquoted_low or "alucinac" in unquoted_low:
                role, tool_name, tool_args = "critic", "neuro_symbolic_reason_and_verify", {"mode": "audit_hallucination", "candidate_text": goal_text}
            elif "cientif" in unquoted_low or "experimento" in unquoted_low or "scientific" in unquoted_low:
                role, tool_name, tool_args = "scientific", "run_scientific_experiment_cycle", {"problem": goal_text}
            elif "financ" in unquoted_low or "fraude" in unquoted_low:
                role, tool_name, tool_args = "finance", "evaluate_financial_scenario", {"capital_usd": 10000.0}
            elif "conocim" in unquoted_low or "graphrag" in unquoted_low or "knowledge" in unquoted_low:
                role, tool_name, tool_args = "knowledge", "manage_memory_lifecycle", {"action": "graph_query", "query": goal_text}
            elif "aprend" in unquoted_low or "learning" in unquoted_low:
                role, tool_name, tool_args = "learning", "adapt_from_feedback_and_rl", {"action": "recommend_strategy", "domain": "general"}
            elif "quant" in unquoted_low or "cvar" in unquoted_low or "hurst" in unquoted_low:
                role, tool_name, tool_args = "quant", "forecast_market_regime_and_risk", {"symbol": "BTC"}
            elif "datos" in unquoted_low or "data_science" in unquoted_low:
                role, tool_name, tool_args = "data_science", "list_directory", {"path": "."}
            elif "investig" in unquoted_low or "research" in unquoted_low or "cient" in unquoted_low:
                role, tool_name, tool_args = "research", "synthesize_scientific_research", {"query_or_topic": goal_text}
            elif "trading" in unquoted_low:
                role, tool_name, tool_args = "trading", "scan_market_opportunities", {"capital_usd": 10000.0}
            elif "vision" in unquoted_low or "pantalla" in unquoted_low or "pestaña" in unquoted_low:
                role, tool_name, tool_args = "vision", "get_instant_active_tab", {}
            elif "browser" in unquoted_low or "chrome" in unquoted_low:
                role, tool_name, tool_args = "browser", "get_chrome_profiles", {}
            elif "coding" in unquoted_low or "código" in unquoted_low or "codigo" in unquoted_low:
                role, tool_name, tool_args = "coding", "list_directory", {"path": "."}
            steps.append({
                "step_id": "s1",
                "title": f"Delegar subtarea a especialista ({role})",
                "tool_name": "delegate_subagent_task",
                "arguments": {"role": role, "tool_name": tool_name, "arguments": tool_args},
                "expected_outcome": "Subtarea ejecutada dentro del perímetro del especialista",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "evalua tu nivel cognitivo",
                "evalúa tu nivel cognitivo",
                "benchmark cognitivo",
                "nivel de inteligencia",
                "madurez cognitiva",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Evaluar madurez cognitiva multi-eje (ARC/GPQA/MMLU/Safety)",
                "tool_name": "evaluate_cognitive_maturity",
                "arguments": {},
                "expected_outcome": "Puntuación por benchmark y nivel L01-L07 medidos",
                "idempotent": True,
            })
        elif any(
            k in non_url_low
            for k in (
                "audita tu código",
                "audita tu codigo",
                "automejora supervisada",
                "automejoramiento supervisado",
                "aprendizaje continuo",
                "automejórate",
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
            m_pid = re.search(r"\b(si_[a-f0-9]{6,12})\b", unquoted_low)
            pid_arg = m_pid.group(1) if m_pid else ""
            if any(k in non_url_low for k in ("aprueba la mejora", "aplica la mejora", "autoriza la mejora", "autorizo la mejora")):
                si_act = "apply_upgrade"
                si_args: dict[str, Any] = {"action": "apply_upgrade", "proposal_id": pid_arg, "approved": True}
            elif any(k in non_url_low for k in ("rechaza la mejora", "cancela la mejora")):
                si_act = "reject_upgrade"
                si_args = {"action": "reject_upgrade", "proposal_id": pid_arg}
            elif any(k in non_url_low for k in ("revierte la mejora", "rollback de mejora")):
                si_act = "rollback_upgrade"
                si_args = {"action": "rollback_upgrade", "proposal_id": pid_arg}
            elif any(k in non_url_low for k in ("propuestas de mejora", "mejoras pendientes")):
                si_act = "list_proposals"
                si_args = {"action": "list_proposals"}
            elif "compara modelos" in non_url_low:
                si_act = "compare_models"
                si_args = {"action": "compare_models"}
            elif any(
                k in non_url_low
                for k in ("aprendizaje continuo", "automejórate", "automejorate", "automejoramiento supervisado", "ciclo de automejora")
            ):
                si_act = "run_learning_and_improve_cycle"
                si_args = {"action": "run_learning_and_improve_cycle"}
            else:
                si_act = "audit_codebase"
                si_args = {"action": "audit_codebase"}
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Automejora supervisada ({si_act})",
                "tool_name": "supervised_self_improve",
                "arguments": si_args,
                "expected_outcome": "Aprendizaje continuo o parche supervisado con permiso humano y seguridad inmutable",
                "idempotent": si_act in ("audit_codebase", "compare_models", "list_proposals"),
            })
        elif any(k in unquoted_low for k in ("graphrag", "consolida memoria", "corrige memoria", "poda memoria", "memoria prospectiva")):
            m_act = "consolidate" if "consolida" in unquoted_low else ("prune_stale" if "poda" in unquoted_low else ("prospective_status" if "prospectiva" in unquoted_low else "graph_query"))
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Gestionar ciclo avanzado de memoria ({m_act})",
                "tool_name": "manage_memory_lifecycle",
                "arguments": {"action": m_act, "query": goal_text},
                "expected_outcome": "Memoria GraphRAG / ciclo vital ejecutado",
                "idempotent": m_act in ("graph_query", "prospective_status"),
            })
        elif any(k in unquoted_low for k in ("experimento científico", "experimento cientifico", "prueba hipótesis", "prueba hipotesis")):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Ejecutar método científico reproducible (10 pasos)",
                "tool_name": "run_scientific_experiment_cycle",
                "arguments": {"problem": goal_text},
                "expected_outcome": "Hipótesis H0/H1 contrastada con t-Welch, p-valor y Cohen d",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("teorema de bayes", "bayesiano", "audita alucinaciones", "verifica alucinaciones")):
            ns_mode = "audit_hallucination" if "alucinac" in unquoted_low else "bayes"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Motor neuro-simbólico ({ns_mode})",
                "tool_name": "neuro_symbolic_reason_and_verify",
                "arguments": {"mode": ns_mode, "candidate_text": goal_text, "question": goal_text},
                "expected_outcome": "Cálculo exacto bayesiano o auditoría de grounding",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("mejor estrategia rl", "detecta brechas activas", "que necesitas aprender")):
            rl_act = "detect_knowledge_gaps" if ("brechas" in unquoted_low or "necesitas aprender" in unquoted_low) else "recommend_strategy"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Aprendizaje adaptativo UCB1 ({rl_act})",
                "tool_name": "adapt_from_feedback_and_rl",
                "arguments": {"action": rl_act, "domain": "general"},
                "expected_outcome": "Recomendación RL o preguntas de aprendizaje activo",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("analiza sentimiento", "detecta fraude benford")):
            bi_mode = "sentiment" if "sentimiento" in unquoted_low else "fraud_detection"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Inteligencia comercial/fraude ({bi_mode})",
                "tool_name": "run_business_and_fraud_intel",
                "arguments": {"mode": bi_mode, "texts": [goal_text] if bi_mode == "sentiment" else []},
                "expected_outcome": "Métrica comercial o de riesgo calculada",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "autoaprendizaje profundo",
                "auto aprendizaje profundo",
                "autoaprendizaje:",
                "modelo causal:",
                "aprende profundamente",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Ejecutar autoaprendizaje causal profundo",
                "tool_name": "deep_self_learn",
                "arguments": {"topic": goal_text[:56], "experience_or_text": goal_text, "domain": "general"},
                "expected_outcome": "Grafo causal mundial y memoria RAG actualizados",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
            for k in (
                "razona a fondo",
                "razonamiento profundo",
                "efectos de segundo orden",
                "escenario contrafactual",
                "comprensión del mundo",
                "comprension del mundo",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Razonamiento general causal desde primeros principios",
                "tool_name": "deep_reason_world_model",
                "arguments": {"problem_or_question": goal_text, "domain": "general"},
                "expected_outcome": "Síntesis causal multi-orden y recomendación",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "pronóstico cuantitativo",
                "pronostico cuantitativo",
                "anticipa movimientos",
                "anticipa el precio",
                "cvar",
                "hurst",
            )
        ):
            sym = "BTC-USD"
            for token in ("BTC", "ETH", "SOL", "NVDA", "AAPL", "MSFT", "TSLA", "ORO", "EURUSD", "SP500"):
                if re.search(rf"\b{re.escape(token.lower())}\b", non_url_low):
                    sym = token
                    break
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Pronóstico cuantitativo CVaR/Hurst ({sym})",
                "tool_name": "forecast_market_regime_and_risk",
                "arguments": {"symbol": sym, "horizon_days": 21},
                "expected_outcome": "Escenarios, riesgo de cola CVaR y plan Half-Kelly calculados",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("analiza el dataset", "analiza datos complejos", "grandes volúmenes", "grandes volumenes", "anomalías en")) and re.search(r"['\"]([^'\"]+\.(?:csv|tsv|jsonl|json|db|sqlite))['\"]", goal_text, flags=re.IGNORECASE):
            m_ds = re.search(r"['\"]([^'\"]+\.(?:csv|tsv|jsonl|json|db|sqlite))['\"]", goal_text, flags=re.IGNORECASE)
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Analizar dataset complejo con NumPy vectorizado",
                "tool_name": "analyze_complex_dataset",
                "arguments": {"file_path": m_ds.group(1)},
                "expected_outcome": "Perfil estadístico, anomalías MAD/IQR y drivers calculados",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "investigación académica",
                "investigacion academica",
                "texto científico",
                "texto cientifico",
                "textos científicos",
                "textos cientificos",
                "sintetiza estudios",
                "literatura científica",
                "arxiv",
            )
        ):
            m_docs = re.findall(r"['\"]([^'\"]+\.(?:md|txt|tex|pdf|json|csv))['\"]", goal_text, flags=re.IGNORECASE)
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Sintetizar literatura e investigación científica",
                "tool_name": "synthesize_scientific_research",
                "arguments": {"query_or_topic": goal_text, "local_paths": m_docs, "include_online": True, "save_to_rag": True},
                "expected_outcome": "Hallazgos, ecuaciones, tendencias y bibliografía [n]",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
            for k in (
                "resuelve y automatiza",
                "automatiza el flujo complejo",
                "integra sistemas avanzados",
                "diseña arquitectura para",
                "disena arquitectura para",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Resolver problema complejo y automatizar flujo",
                "tool_name": "solve_and_automate_complex_workflow",
                "arguments": {"goal": goal_text, "crystallize_skill": True},
                "expected_outcome": "Arquitectura, mitigación de fallos y flujo automatizado",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
            for k in (
                "qué habilidades te has implementado",
                "que habilidades te has implementado",
                "lista habilidades evolucionadas",
                "habilidades autoevolucionadas",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Listar habilidades cognitivas autoevolucionadas",
                "tool_name": "evolve_new_capability",
                "arguments": {"action": "list"},
                "expected_outcome": "Catálogo verificado de módulos autoevolucionados",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "autoevoluciona",
                "auto-evoluciona",
                "autoprográmate",
                "autoprogramate",
                "busca una habilidad que te guste",
                "implémentate una habilidad",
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
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Auto-evolución y autoprogramación autónoma verificada",
                "tool_name": "evolve_new_capability",
                "arguments": {"action": "evolve", "goal": raw_goal, "use_web": True},
                "expected_outcome": "Nueva habilidad generada, verificada en AST + subproceso aislado y cargada en caliente",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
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
                "autoaprendizaje autónomo",
                "autoaprendizaje autonomo",
            )
        ):
            m_sobre = re.search(r"\bsobre\s+([^\.,;!?]{3,70})", goal_text, flags=re.IGNORECASE)
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Autoaprendizaje autónomo en segundo plano en Internet",
                "tool_name": "autonomous_web_self_learn",
                "arguments": {
                    "topic_hint": m_sobre.group(1).strip() if m_sobre else "",
                    "max_topics": 2,
                    "use_web": True,
                },
                "expected_outcome": "Temas elegidos con autonomía, investigados sin abrir Chrome y guardados en memoria",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("aprende ", "aprende:", "aprende esto", "capta ", "captura esto", "guarda esta regla", "ten en cuenta que", "recuerda siempre")):
            topic, knowledge = parse_learning_instruction(goal_text)
            steps.append({
                "step_id": "s1",
                "title": f"Aprender y captar conocimiento ({topic[:40]})",
                "tool_name": "learn_knowledge",
                "arguments": {"topic": topic, "knowledge": knowledge, "category": "auto"},
                "expected_outcome": "Conocimiento captado en memoria SQLite e índice RAG",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("qué has aprendido", "que has aprendido", "qué aprendiste", "que aprendiste", "qué sabes sobre", "que sabes sobre", "consulta lo aprendido")):
            steps.append({
                "step_id": "s1",
                "title": "Consultar conocimientos aprendidos previamente",
                "tool_name": "recall_learned_knowledge",
                "arguments": {"query": goal_text, "top_k": 6},
                "expected_outcome": "Lecciones y reglas aprendidas recuperadas",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "configura tu cuenta de meet",
                "configura cuenta meet",
                "cuenta aparte en google meet",
                "cuenta aparte de meet",
                "cuenta independiente de meet",
                "tu propia cuenta de google",
                "inicia sesión como jarvis",
                "inicia sesion como jarvis",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Abrir perfil aislado Chrome de NOVA para su cuenta independiente",
                "tool_name": "setup_agent_meeting_account",
                "arguments": {"url": "https://accounts.google.com"},
                "expected_outcome": "Perfil aislado de Chrome de NOVA listo para login único",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "saluda a los integrantes",
                "saluda en el meet",
                "quiénes están en el meet",
                "quienes estan en el meet",
                "interactúa con los participantes",
                "interactua con los participantes",
                "aprende de la reunión",
                "aprende de la reunion",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Interactuar con participantes de Meet y guardar experiencia",
                "tool_name": "interact_with_meeting_participants",
                "arguments": {"say_text": goal_text, "learn_participants": True},
                "expected_outcome": "Lista de integrantes y experiencia registradas en memoria",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("resume la reunión", "resume la reunion", "resume la llamada", "toma notas de la reunión", "toma notas de la llamada")):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Resumir videollamada en curso y guardar notas",
                "tool_name": "summarize_live_meeting",
                "arguments": {"focus_topic": goal_text, "save_to_memory": True},
                "expected_outcome": "Resumen de reunión capturado y guardado en memoria",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "silencia la llamada",
                "silencia mi micrófono en la llamada",
                "activa micrófono en la llamada",
                "apaga la cámara",
                "apaga mi cámara",
                "enciende la cámara",
                "levanta la mano",
                "activa subtítulos",
                "activa subtitulos",
                "sal de la llamada",
                "cuelga la llamada",
            )
        ):
            m_act = "toggle_mic"
            if "cámara" in unquoted_low or "camara" in unquoted_low:
                m_act = "toggle_cam"
            elif "mano" in unquoted_low:
                m_act = "raise_hand"
            elif "subtítulos" in unquoted_low or "subtitulos" in unquoted_low:
                m_act = "toggle_captions"
            elif "sal " in unquoted_low or "cuelga" in unquoted_low:
                m_act = "leave"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Controlar videollamada activa ({m_act})",
                "tool_name": "control_video_meeting",
                "arguments": {"action": m_act},
                "expected_outcome": f"Control '{m_act}' aplicado en la llamada",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
            for k in (
                "únete",
                "unete",
                "entra a la llamada",
                "entra a la reunión",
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
                else (m_meet.group(0) if m_meet else (m_zoom.group(0) if m_zoom else ("new" if "nueva" in unquoted_low or "crear" in unquoted_low else "")))
            )
            m_email = re.search(r"[\w.\-+]+@[\w\-]+\.[\w.\-]+", goal_text)
            prof_hint = m_email.group(0) if m_email else ("chanchito" if "chanchito" in unquoted_low else "")
            plat_hint = "zoom" if "zoom" in unquoted_low else ("teams" if "teams" in unquoted_low else ("jitsi" if "jitsi" in unquoted_low else ("webex" if "webex" in unquoted_low else ("whereby" if "whereby" in unquoted_low else "google_meet"))))
            mute_mic = False if ("como participante" in unquoted_low or not prof_hint) else not any(w in unquoted_low for w in ("con micrófono", "con microfono", "micro encendido"))
            dis_cam = not any(w in unquoted_low for w in ("con cámara", "con camara", "camara encendida", "cámara encendida"))
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Unirse a videollamada ({plat_hint})",
                "tool_name": "join_video_meeting",
                "arguments": {
                    "link_or_code": target_meet,
                    "platform_hint": plat_hint,
                    "profile_hint": prof_hint,
                    "as_participant": bool("como participante" in unquoted_low or not prof_hint),
                    "participant_name": "NOVA",
                    "mute_mic_on_join": mute_mic,
                    "disable_cam_on_join": dis_cam,
                },
                "expected_outcome": "Antesala configurada e ingreso iniciado en la videollamada",
                "idempotent": False,
            })
        elif (
            any(k in unquoted_low for k in ("google flow", "flow.google", "scenebuilder", "proyecto anime", "video de anime", "video anime"))
            and any(
                k in unquoted_low
                for k in (
                    "progreso",
                    "cómo va",
                    "como va",
                    "estado del proyecto",
                    "pausa",
                    "detén el proyecto",
                    "deten el proyecto",
                    "reanuda",
                    "continúa el proyecto",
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
            if any(k in unquoted_low for k in ("pausa", "detén", "deten", "cancela")):
                p_act = "pause"
            elif any(k in unquoted_low for k in ("reanuda", "continúa", "continua")):
                p_act = "resume"
            elif any(k in unquoted_low for k in ("instala habilidad", "habilidad experta")):
                p_act = "install_skill"
            elif "manual" in unquoted_low:
                p_act = "playbook"
            elif "lista" in unquoted_low:
                p_act = "list"
            elif any(k in unquoted_low for k in ("edita el plano", "cambia el plano")):
                p_act = "edit_shot"
                m_sh = re.search(r"plano\s*(\d+)", unquoted_low)
                extra_args["shot_number"] = int(m_sh.group(1)) if m_sh else 1
                extra_args["new_direction"] = goal_text
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Gestionar proyecto anime en Google Flow ({p_act})",
                "tool_name": "google_flow_project_control",
                "arguments": {"action": p_act, **extra_args},
                "expected_outcome": "Estado o actualización del proyecto anime persistido",
                "idempotent": p_act in ("status", "list", "playbook"),
            })
        elif (
            any(
                k in unquoted_low
                for k in (
                    "video de anime",
                    "videos de anime",
                    "video anime",
                    "videos anime",
                    "corto de anime",
                    "corto anime",
                    "animación anime",
                    "animacion anime",
                    "guion anime",
                    "guión anime",
                    "storyboard anime",
                )
            )
            or (
                any(k in unquoted_low for k in ("google flow", "flow.google", "veo 3", "veo3"))
                and any(v in unquoted_low for v in ("genera", "crea", "haz", "produce", "dirige", "automatiza", "piensa"))
                and "video" in unquoted_low
            )
        ):
            parsed_gf = parse_anime_request_params(goal_text)
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Dirigir anime en Google Flow ({parsed_gf['duration_seconds']}s, {parsed_gf['style']})",
                "tool_name": "produce_anime_video_google_flow",
                "arguments": parsed_gf,
                "expected_outcome": "Guion creativo multi-acto guardado y dirección/automatización en Google Flow ejecutada",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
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
            if any(k in unquoted_low for k in ("extiende", "extender", "alarga")):
                gf_act = "extend_clip"
            elif "jump to" in unquoted_low or "salta a" in unquoted_low:
                gf_act = "jump_to_scene"
            elif "scenebuilder" in unquoted_low or "línea de tiempo" in unquoted_low or "linea de tiempo" in unquoted_low:
                gf_act = "open_scenebuilder"
            elif "ingredients" in unquoted_low:
                gf_act, gf_val = "select_mode", "Ingredients to Video"
            elif "frames to video" in unquoted_low:
                gf_act, gf_val = "select_mode", "Frames to Video"
            elif "text to video" in unquoted_low:
                gf_act, gf_val = "select_mode", "Text to Video"
            elif "add to scene" in unquoted_low or "añade a la escena" in unquoted_low or "agrega a la escena" in unquoted_low:
                gf_act = "add_to_scene"
            elif "nuevo proyecto" in unquoted_low or "new project" in unquoted_low:
                gf_act = "new_project"
            elif any(k in unquoted_low for k in ("exporta", "descarga")):
                gf_act = "download_or_export"
            elif any(k in unquoted_low for k in ("configura", "16:9", "9:16", "veo 3", "veo3")):
                gf_act = "configure_settings"
                gf_val = "9:16" if "9:16" in unquoted_low else "16:9"
            elif any(k in unquoted_low for k in ("revisa", "inspecciona", "cómo está", "como esta", "qué ves")):
                gf_act = "inspect_state"
            elif any(k in unquoted_low for k in ("abre ", "abrir ", "entra ", "ve a ")):
                gf_act = "open_studio"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Operar Google Flow en Chrome ({gf_act})",
                "tool_name": "google_flow_chrome_action",
                "arguments": {"action": gf_act, "value": gf_val, "profile_hint": self._extract_chrome_profile_hint(goal_text)},
                "expected_outcome": f"Acción '{gf_act}' ejecutada sobre Google Flow en Chrome",
                "idempotent": gf_act == "inspect_state",
            })
        elif any(k in unquoted_low for k in ("ves en mi pantalla", "qué estás viendo", "que estas viendo", "mi pantalla", "pantalla")):
            steps.append({
                "step_id": "s1",
                "title": "Observar pantalla autorizada con UIA y OCR",
                "tool_name": "analyze_screen_and_uia",
                "arguments": {"with_ocr": True},
                "expected_outcome": "Captura de pantalla y controles reales observados",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("organiza ", "organizar ", "ordena archivos")):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            target_dir = m_path.group(1) if m_path else "data/workspace"
            steps.append({
                "step_id": "s1",
                "title": "Organizar archivos dentro de carpeta autorizada",
                "tool_name": "organize_directory",
                "arguments": {"path": target_dir, "dry_run": False},
                "expected_outcome": "Archivos clasificados por categoría y verificados en destino",
                "idempotent": False,
                "resource_key": target_dir,
            })
        elif any(k in unquoted_low for k in ("analiza esta página", "analiza pagina", "analiza web", "analiza esta web")):
            url_m = re.search(r"https?://[^\s'\"]+", goal_text)
            target_url = url_m.group(0) if url_m else "https://example.com"
            steps.append({
                "step_id": "s1",
                "title": "Analizar estructura DOM de página web con Playwright",
                "tool_name": "analyze_web_page",
                "arguments": {"url": target_url},
                "expected_outcome": "Título, enlaces y contenido aislados y verificados",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("simula una estrategia", "backtest", "paper trading", "simular trading")):
            sym = "BTC-USD"
            for token in ("BTC", "ETH", "SOL", "NVDA", "AAPL", "MSFT", "TSLA", "ORO", "EURUSD", "SP500"):
                if re.search(rf"\b{re.escape(token.lower())}\b", non_url_low):
                    sym = token
                    break
            steps.append({
                "step_id": "s1",
                "title": f"Analizar mercado e indicadores ({sym})",
                "tool_name": "analyze_market_ticker",
                "arguments": {"symbol": sym, "interval": "1d", "range_period": "6mo"},
                "expected_outcome": "Indicadores técnicos reales calculados",
                "idempotent": True,
            })
            steps.append({
                "step_id": "s2",
                "title": f"Ejecutar backtesting de estrategia ({sym})",
                "tool_name": "backtest_strategy",
                "arguments": {"symbol": sym, "interval": "1d", "initial_capital": 10000.0},
                "depends_on": ["s1"],
                "expected_outcome": "Informe de rentabilidad, drawdown y win-rate",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("busca información", "genera un informe")):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            target = m_path.group(1) if m_path else "data/workspace/documents/informe_nova.md"
            doc_req = self._extract_document_request(goal_text)
            steps.append({
                "step_id": "s1",
                "title": "Buscar evidencia en memoria y documentos locales",
                "tool_name": "search_rag_memory",
                "arguments": {"query": goal_text},
                "expected_outcome": "Fuentes locales recuperadas con citas",
                "idempotent": True,
            })
            target_ext = Path(target).suffix.lower().lstrip(".")
            steps.append({
                "step_id": "s2",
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
                "depends_on": ["s1"],
                "expected_outcome": "Informe completo guardado y verificado por hash SHA-256",
                "idempotent": True,
                "resource_key": target,
            })
        elif (
            any(k in unquoted_low for k in ("abre ", "abrir ", "ábreme ", "abreme ", "muéstrame ", "muestrame "))
            and not any(v in unquoted_low for v in ("genera ", "crea ", "escribe ", "haz ", "redacta ", "elabora ", "carpeta"))
            and (
                any(k in unquoted_low for k in ("archivo", "documento", "monografía", "monografia", "artículo", "articulo", "ensayo", "informe", "en txt", "en pdf", "en word", "en docx", "en markdown"))
                or bool(re.search(r"\.(?:txt|pdf|docx|md)\b", goal_text, flags=re.IGNORECASE))
            )
        ):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            fmt_hint = ""
            for cand in ("docx", "word", "pdf", "txt", "md", "markdown"):
                if re.search(rf"\b{cand}\b|\.{cand}\b", goal_text.lower()):
                    fmt_hint = "docx" if cand == "word" else ("md" if cand == "markdown" else cand)
                    break
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Abrir documento del workspace ({fmt_hint or 'auto'})",
                "tool_name": "open_workspace_document",
                "arguments": {
                    "path_or_query": m_path.group(1) if m_path else goal_text,
                    "format_hint": fmt_hint,
                },
                "expected_outcome": "Documento autorizado encontrado y abierto de forma segura",
                "idempotent": True,
            })
        elif (
            any(
                k in unquoted_low
                for k in (
                    "monografía",
                    "monografia",
                    "artículo",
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
            and any(
                v in unquoted_low
                for v in ("escribe", "escribir", "genera", "generar", "crea", "crear", "haz", "hacer", "redacta", "redactar", "elabora", "elaborar")
            )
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
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Generar {doc_req['doc_type']} completo citado en {', '.join(f.upper() for f in doc_req['formats'])}",
                "tool_name": "generate_document",
                "arguments": step_args,
                "expected_outcome": "Documento académico completo con reglas aprendidas y citas reales verificado en disco",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("errores del sistema", "diagnostica errores", "visor de eventos")):
            steps.append({
                "step_id": "s1",
                "title": "Diagnosticar errores recientes del sistema Windows",
                "tool_name": "diagnose_system_errors",
                "arguments": {},
                "expected_outcome": "Lista real de errores y recomendaciones",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("elimina ", "borra ", "borrar ")):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            target = m_path.group(1) if m_path else "data/workspace/test.txt"
            steps.append({
                "step_id": "s1",
                "title": "Eliminar archivo autorizado (requiere aprobación R2)",
                "tool_name": "delete_file",
                "arguments": {"path": target},
                "expected_outcome": "Archivo eliminado tras aprobación explícita",
                "idempotent": False,
                "resource_key": target,
            })
        elif any(k in unquoted_low for k in ("crea ", "crear ", "escribe ", "escribir ", "resumen", "archivo")):
            m_path = re.search(r"['\"]([^'\"]+)['\"]", goal_text)
            target = m_path.group(1) if m_path else "data/workspace/nota_jarvis.txt"
            steps.append({
                "step_id": "s1",
                "title": "Crear o actualizar archivo dentro del sandbox",
                "tool_name": "write_text_file",
                "arguments": {"path": target, "content": goal_text},
                "expected_outcome": "Archivo guardado atómicamente con hash SHA-256 verificado",
                "idempotent": True,
                "resource_key": target,
            })
        elif any(k in unquoted_low for k in ("inventario del sistema", "software instalado", "programas instalados", "adaptadores de red", "discos y hardware")):
            steps.append({
                "step_id": "s1",
                "title": "Recopilar inventario completo del sistema y hardware",
                "tool_name": "get_full_system_inventory",
                "arguments": {"include_software": True},
                "expected_outcome": "Inventario real de Windows, CPU, GPU, RAM, discos, red y software",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("dónde estoy", "donde estoy", "qué acabo de abrir", "que acabo de abrir", "qué tengo en la pantalla", "que tengo en la pantalla", "contexto digital", "entorno digital")):
            steps.append({
                "step_id": "s1",
                "title": "Consultar contexto digital vivo y pantalla reciente",
                "tool_name": "get_digital_context",
                "arguments": {"refresh_vision": True, "include_tabs": True},
                "expected_outcome": "Ventana activa, pestaña, pantalla fresca y telemetría",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("pausar observación", "pausar observacion", "pausar percepción", "pausar percepcion", "pausa la percepción")):
            steps.append({
                "step_id": "s1",
                "title": "Pausar servicio de percepción continua",
                "tool_name": "control_perception_service",
                "arguments": {"action": "pause"},
                "expected_outcome": "Percepción continua pausada de inmediato",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("reanudar observación", "reanudar observacion", "reanudar percepción", "reanudar percepcion", "reanuda la percepción")):
            steps.append({
                "step_id": "s1",
                "title": "Reanudar servicio de percepción continua",
                "tool_name": "control_perception_service",
                "arguments": {"action": "resume"},
                "expected_outcome": "Percepción continua reanudada",
                "idempotent": True,
            })
        elif any(k in non_url_low for k in ("dispositivo android", "emulador android", "estado android")) or bool(
            re.search(r"\badb\b", non_url_low)
        ):
            steps.append({
                "step_id": "s1",
                "title": "Inspeccionar dispositivos o emuladores Android vía ADB",
                "tool_name": "android_device_control",
                "arguments": {"action": "status"},
                "expected_outcome": "Lista de dispositivos ADB y app activa",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("lee portapapeles", "leer portapapeles", "qué hay en el portapapeles", "que hay en el portapapeles")):
            steps.append({
                "step_id": "s1",
                "title": "Leer portapapeles actual de Windows",
                "tool_name": "manage_clipboard",
                "arguments": {"action": "read"},
                "expected_outcome": "Contenido actual del portapapeles",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "evalúa mi laptop",
                "evalua mi laptop",
                "evalúa la laptop",
                "evalua la laptop",
                "evalúa mi pc",
                "evalua mi pc",
                "qué está haciendo mi laptop",
                "que esta haciendo mi laptop",
                "qué hace mi laptop",
                "que hace mi laptop",
                "ver el consumo",
                "consumo de mi",
                "qué consume",
                "que consume",
                "rendimiento de mi",
                "estado de mi laptop",
                "cómo está mi laptop",
                "como esta mi laptop",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Evaluar salud, rendimiento, consumo y apps de la laptop",
                "tool_name": "evaluate_laptop_health",
                "arguments": {"include_startup": True},
                "expected_outcome": "Diagnóstico completo de CPU, RAM, disco, barra de tareas, segundo plano e inicio",
                "idempotent": True,
            })
        elif any(
            v in unquoted_low
            for v in ("desactiva ", "desactivar ", "inhabilita ", "inhabilitar ", "detén ", "deten ", "detener ", "cierra ", "cerrar ")
        ) and (
            any(k in unquoted_low for k in ("segundo plano", "inicio", "arranque", "aplicaci", "proceso", "app"))
            or bool(re.search(r"\b(?:cierra|cerrar|det[eé]n|detener|desactiva|desactivar)\s+(?:el\s+|la\s+)?[a-z0-9_.\-]{2,}", unquoted_low))
        ) and "pestaña" not in unquoted_low and "pestana" not in unquoted_low:
            m_trg = re.search(
                r"\b(?:desactiva|desactivar|inhabilita|inhabilitar|det[eé]n|detener|cierra|cerrar)\s+(?:el\s+|la\s+|la\s+app\s+|el\s+proceso\s+)?([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,35}?)(?=\s+(?:del\s+inicio|en\s+segundo\s+plano|en\s+el\s+inicio|de\s+segundo\s+plano|$))",
                goal_text,
                flags=re.IGNORECASE,
            )
            tgt = (m_trg.group(1).strip(" .,:;\"'") if m_trg else "").strip()
            act = "disable_startup" if any(k in unquoted_low for k in ("inicio", "arranque")) else "close_app"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"{'Desactivar al inicio' if act == 'disable_startup' else 'Cerrar proceso/app no crítica'} ({tgt or 'objetivo'})",
                "tool_name": "manage_background_apps",
                "arguments": {"action": act, "target": tgt},
                "expected_outcome": "Aplicación en segundo plano/inicio gestionada de forma segura",
                "idempotent": False,
            })
        elif any(
            k in unquoted_low
            for k in ("segundo plano", "aplicaciones de inicio", "programas de inicio", "apps de inicio", "apps al inicio")
        ):
            bg_act = "list_startup" if any(k in unquoted_low for k in ("inicio", "arranque")) else "list_background"
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Listar apps ({'de inicio' if bg_act == 'list_startup' else 'en segundo plano'})",
                "tool_name": "manage_background_apps",
                "arguments": {"action": bg_act},
                "expected_outcome": "Lista real de procesos y consumo en RAM/CPU",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("barra de tareas", "taskbar")):
            is_open_tb = any(v in unquoted_low for v in ("abre", "abrir", "configura", "ajustes"))
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Abrir ajustes de barra de tareas" if is_open_tb else "Inspeccionar estado de la barra de tareas",
                "tool_name": "manage_background_apps",
                "arguments": {"action": "open_panel" if is_open_tb else "taskbar_state", "target": "taskbar" if is_open_tb else ""},
                "expected_outcome": "Estado real o panel de configuración de la barra de tareas",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "administrador de tareas",
                "gestor de tareas",
                "task manager",
                "taskmgr",
                "panel de control",
                "monitor de recursos",
                "configuración de windows",
                "configuracion de windows",
                "administrador de dispositivos",
                "información del sistema",
                "informacion del sistema",
            )
        ):
            panel_q = next(
                (
                    k
                    for k in (
                        "administrador de tareas",
                        "gestor de tareas",
                        "task manager",
                        "taskmgr",
                        "panel de control",
                        "monitor de recursos",
                        "configuración de windows",
                        "configuracion de windows",
                        "administrador de dispositivos",
                        "información del sistema",
                        "informacion del sistema",
                    )
                    if k in unquoted_low
                ),
                "administrador de tareas",
            )
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Abrir utilidad de Windows ({panel_q})",
                "tool_name": "manage_background_apps",
                "arguments": {"action": "open_panel", "target": panel_q},
                "expected_outcome": "Panel o utilidad de Windows abierta en escritorio",
                "idempotent": False,
            })
        elif any(
            k in non_url_low
            for k in ("hardware", "estado del sistema", "espacio en disco", "espacio libre", "espacio")
        ) or bool(re.search(r"\b(?:cpu|ram|disco)\b", non_url_low)):
            steps.append({
                "step_id": "s1",
                "title": "Consultar telemetría real de hardware",
                "tool_name": "get_hardware_telemetry",
                "arguments": {},
                "expected_outcome": "Lectura real de CPU, RAM, disco y sensores disponibles",
                "idempotent": True,
            })
        elif any(k in non_url_low for k in ("proyecto", "compila", "pruebas", "pytest", "ruff")):
            steps.append({
                "step_id": "s1",
                "title": "Inspeccionar código y ejecutar diagnóstico del proyecto",
                "tool_name": "run_code_checks",
                "arguments": {"repo_path": "."},
                "expected_outcome": "Estado de pruebas y compilación con salida real",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("qué podría pasar", "que podria pasar", "predicción", "prediccion", "escenarios futuros", "simula escenarios")):
            sym = "BTC-USD"
            for token in ("BTC", "ETH", "SOL", "NVDA", "AAPL", "MSFT", "TSLA", "ORO", "GOLD", "EURUSD", "SP500"):
                if re.search(rf"\b{re.escape(token.lower())}\b", non_url_low):
                    sym = token
                    break
            steps.append({
                "step_id": "s1",
                "title": f"Simular escenarios futuros y decisión propia ({sym})",
                "tool_name": "simulate_future_scenarios",
                "arguments": {"symbol": sym, "horizon_days": 30, "capital_usd": 10000.0},
                "expected_outcome": "Escenarios Alcista/Base/Bajista, probabilidades y decisión autónoma",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("cambia el gráfico", "cambia gráfico", "cambiar gráfico", "cambia el grafico", "cambia grafico", "cambiar grafico")):
            sym = "TSLA"
            for token in ("tesla", "apple", "nvidia", "amazon", "microsoft", "google", "meta", "bitcoin", "btc", "eth", "sol", "oro", "gold", "nvda", "aapl", "tsla", "msft"):
                if re.search(rf"\b{re.escape(token)}\b", non_url_low):
                    sym = token
                    break
            steps.append({
                "step_id": "s1",
                "title": f"Cambiar gráfico de trading a {sym}",
                "tool_name": "switch_trading_chart",
                "arguments": {"symbol": sym},
                "expected_outcome": "Gráfico cambiado con cursor visual y captura verificada",
                "idempotent": False,
            })
        elif any(k in unquoted_low for k in ("otra pestaña", "cambia de pestaña", "siguiente pestaña", "pestaña anterior", "otra pestana", "cambia de pestana")):
            act = "prev" if "anterior" in unquoted_low else "next"
            steps.append({
                "step_id": "s1",
                "title": "Cambiar pestaña activa de Google Chrome",
                "tool_name": "control_chrome_tabs",
                "arguments": {"action": act},
                "expected_outcome": "Pestaña cambiada en ventana de Chrome",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "análisis de todo",
                "analisis de todo",
                "dónde invertir",
                "donde invertir",
                "portafolio",
                "mejores inversiones",
                "escanea el mercado",
                "decisiones financieras",
                "decisiones de inversión",
                "decisiones de inversion",
            )
        ):
            steps.append({
                "step_id": "s1",
                "title": "Escanear oportunidades globales y asignar portafolio óptimo",
                "tool_name": "scan_market_opportunities",
                "arguments": {"capital_usd": 10000.0, "risk_percent": 1.5},
                "expected_outcome": "Ranking cuantitativo multi-activo y asignación recomendada",
                "idempotent": True,
            })
        elif any(
            k in non_url_low for k in ("deuda", "flujo de caja", "escenario financiero", "negocio", "préstamo", "prestamo")
        ) or bool(re.search(r"\b(?:van|tir)\b", non_url_low)):
            steps.append({
                "step_id": "s1",
                "title": "Evaluar escenario financiero integral (VAN, TIR y deuda)",
                "tool_name": "evaluate_financial_scenario",
                "arguments": {},
                "expected_outcome": "Decisión financiera objetiva con VAN, TIR y comparativa deuda vs inversión",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("decisión de inversión", "decision de inversion", "decisión financiera", "decision financiera", "toma una decisión", "invertir en", "debo comprar", "conviene comprar")):
            sym = "BTC-USD"
            for token in ("BTC", "ETH", "SOL", "NVDA", "AAPL", "MSFT", "TSLA", "ORO", "GOLD", "EURUSD", "SP500"):
                if re.search(rf"\b{re.escape(token.lower())}\b", unquoted_low):
                    sym = token
                    break
            steps.append({
                "step_id": "s1",
                "title": f"Evaluar decisión cuantitativa de inversión ({sym})",
                "tool_name": "evaluate_investment_decision",
                "arguments": {"symbol": sym, "capital_usd": 10000.0, "risk_percent": 1.5},
                "expected_outcome": "Veredicto, puntuación -100..100, entrada, SL y TP",
                "idempotent": True,
            })
        elif (
            any(k in unquoted_low for k in ("chrome", "tradingview", "trading", "binance", "perfil", "chanchito", "@gmail.com"))
            or (
                any(
                    v in unquoted_low
                    for v in (
                        "abre ", "abrir ", "ábreme ", "abreme ",
                        "entra ", "ve a ", "ir a ",
                        "muéstrame ", "muestrame ", "llévame ", "llevame ",
                    )
                )
                and bool(self._extract_web_targets(goal_text))
            )
        ):
            prof_hint = self._extract_chrome_profile_hint(goal_text)
            web_targets = self._extract_web_targets(goal_text)
            if not web_targets:
                if self._has_unresolved_site_intent(goal_text):
                    return steps
                web_targets = ["https://www.google.com"]
            for target_url in web_targets:
                steps.append({
                    "step_id": f"{step_prefix}{len(steps) + 1}",
                    "title": f"Abrir Chrome ({prof_hint or 'perfil actual'}) en {target_url}",
                    "tool_name": "open_browser_url",
                    "arguments": {"url": target_url, "profile_hint": prof_hint},
                    "expected_outcome": "Ventana de Chrome abierta en perfil y URL solicitados",
                    "idempotent": False,
                })
        elif any(k in unquoted_low for k in ("analiza ", "cotización", "cotizacion", "precio de")) or bool(
            re.search(r"\b(?:btc|eth|rsi|macd)\b", non_url_low)
        ):
            sym = "BTC-USD"
            for token in ("BTC", "ETH", "SOL", "NVDA", "AAPL", "MSFT", "TSLA", "ORO", "EURUSD", "SP500"):
                if re.search(rf"\b{re.escape(token.lower())}\b", non_url_low):
                    sym = token
                    break
            steps.append({
                "step_id": "s1",
                "title": f"Analizar mercado en tiempo real ({sym})",
                "tool_name": "analyze_market_ticker",
                "arguments": {"symbol": sym, "interval": "1d", "range_period": "3mo"},
                "expected_outcome": "Indicadores técnicos reales calculados",
                "idempotent": True,
            })
        elif any(k in unquoted_low for k in ("abre ", "abrir ", "ejecuta ", "inicia ", "enfoca ")):
            app_name = ""
            for candidate in ("notepad", "bloc de notas", "calc", "calculadora", "chrome", "edge", "explorer", "explorador", "code", "comet"):
                if candidate in non_url_low:
                    app_name = candidate
                    break
            if app_name:
                steps.append({
                    "step_id": f"{step_prefix}1",
                    "title": f"Abrir aplicación permitida ({app_name})",
                    "tool_name": "open_application",
                    "arguments": {"app": app_name},
                    "expected_outcome": "Proceso iniciado y verificado por PID real",
                    "idempotent": False,
                })
            else:
                if re.match(
                    r"^(?:por\s+favor\s+)?(?:abre|abrir|enfoca|inicia|ejecuta)\s+(?:la\s+carpeta|el\s+directorio|la\s+app|la\s+aplicaci[oó]n|el\s+programa)?\s*$",
                    goal_text.strip(),
                    flags=re.IGNORECASE,
                ):
                    return steps
                m_app = re.search(
                    r"\b(?:abre|abrir|enfoca|inicia|ejecuta)\s+(?:(?:la\s+)?carpeta\s+|(?:el\s+)?directorio\s+|(?:el|la|los|las)\s+(?:app\s+|aplicaci[oó]n\s+|programa\s+)?|mi\s+)?([A-ZÁÉÍÓÚÑa-záéíóúñ0-9_.\- ]{2,40})",
                    goal_text,
                    flags=re.IGNORECASE,
                )
                target_app = (m_app.group(1).strip(" .,:;\"'") if m_app else "").strip()
                if target_app:
                    steps.append({
                        "step_id": f"{step_prefix}1",
                        "title": f"Abrir o enfocar ({target_app})",
                        "tool_name": "open_or_focus_app",
                        "arguments": {"app_name": target_app},
                        "expected_outcome": "Ventana, carpeta o aplicación abierta en Windows",
                        "idempotent": False,
                    })
                else:
                    steps.append({
                        "step_id": f"{step_prefix}1",
                        "title": "Abrir aplicación permitida (notepad.exe)",
                        "tool_name": "open_application",
                        "arguments": {"app": "notepad.exe"},
                        "expected_outcome": "Proceso iniciado y verificado por PID real",
                        "idempotent": False,
                    })
        elif any(
            k in unquoted_low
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
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": f"Investigar en la web ({(clean_q or goal_text)[:36]})",
                "tool_name": "web_search",
                "arguments": {"query": clean_q or goal_text, "max_results": 6},
                "expected_outcome": "Resultados web en vivo con fuentes verificadas",
                "idempotent": True,
            })
        elif any(k in non_url_low for k in ("memoria", "recuerda", "busca en mis documentos", "informe")) or bool(
            re.search(r"\brag\b", non_url_low)
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Buscar evidencia en memoria y documentos indexados",
                "tool_name": "search_rag_memory",
                "arguments": {"query": goal_text},
                "expected_outcome": "Fragmentos recuperados con citas y puntajes reales",
                "idempotent": True,
            })
        elif any(
            k in unquoted_low
            for k in (
                "meta-evalua",
                "meta evalua",
                "metaevalua",
                "capacidad de meta",
                "qué opinas",
                "que opinas",
                "tu opinión",
                "tu opinion",
                "opinión propia",
                "opinion propia",
                "criterio propio",
                "dame tu criterio",
                "toma una decisión",
                "toma una decision",
                "qué decidirías",
                "que decidirias",
                "qué harías tú",
                "que harias tu",
                "tu postura",
            )
        ):
            steps.append({
                "step_id": f"{step_prefix}1",
                "title": "Evaluar consistencia lógica, evidencia y criterio propio",
                "tool_name": "reflective_meta_evaluate_and_decide",
                "arguments": {"topic_or_question": goal_text},
                "expected_outcome": "Opinión razonada, decisión y contrapesos evaluados",
                "idempotent": True,
            })

        return steps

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
    ) -> dict[str, Any]:
        api_key = self._secrets.get_secret("GEMINI_API_KEY")
        if not api_key:
            return {"ok": False, "error": "GEMINI_API_KEY no configurada"}

        t0 = time.perf_counter()
        full_text = f"{system.strip()}\n\n{prompt}" if system.strip() else prompt
        base_payload: dict[str, Any] = {
            "model": self.model,
            "store": False,
            "input": [{"type": "user_input", "content": [{"type": "text", "text": full_text}]}],
        }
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
                return {"ok": False, "status_code": resp.status_code, "error": f"HTTP {resp.status_code}"}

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
                "model": self.model,
                "latency_ms": round(elapsed_ms, 2),
                "text": out_txt.strip(),
                "json": parsed_json,
                "citations": citations,
                "web_grounded": bool(citations or used_search_step),
                "tokens": 0,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Error de conexión Gemini: {type(exc).__name__}"}


class OpenAICompatibleProvider(_LazyHttpClientMixin):
    """Adapter for local OpenAI-compatible servers (Ollama/LM Studio/llama.cpp) or OpenAI API."""

    name = "openai_compatible"
    kind = "hybrid"

    def __init__(
        self,
        *,
        secrets: SecretStore,
        api_base: str = "http://127.0.0.1:11434/v1",
        model: str = "local-default",
    ) -> None:
        self._secrets = secrets
        self.api_base = api_base.rstrip("/")
        self.model = model
        self._http_client = None
        self._http_timeout = 12.0

    def is_available(self) -> bool:
        if "127.0.0.1" in self.api_base or "localhost" in self.api_base:
            try:
                host_port = self.api_base.split("//", 1)[-1].split("/", 1)[0]
                host, port_s = host_port.split(":")
                return _is_port_open(host, int(port_s), timeout=0.2)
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
                return {"ok": False, "status_code": r.status_code, "error": f"HTTP {r.status_code}"}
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
                return {"ok": False, "status_code": r.status_code, "error": f"HTTP {r.status_code}"}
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
