from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from jarvis.agents.supervisor import SupervisorAgent
from jarvis.core.contracts import (
    MemoryRecord,
    OperatingMode,
    RiskLevel,
    TaskState,
    TaskStatus,
    ToolSpec,
    VerificationResult,
)
from jarvis.memory.ingestion import RagIngestionPipeline
from jarvis.memory.retrieval import HybridRagRetriever
from jarvis.memory.store import SQLiteMemoryStore
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry

MAX_SKILL_BODY_CHARS = 32_000
MAX_SKILL_DESC_CHARS = 300
MAX_SKILL_TRIGGERS = 20
MAX_PROFILE_TRAITS_PER_SECTION = 100


_SEARCH_STOPWORDS = frozenset(
    {
        "que",
        "como",
        "donde",
        "cual",
        "cuales",
        "cuando",
        "quien",
        "para",
        "con",
        "por",
        "las",
        "los",
        "una",
        "uno",
        "del",
        "deje",
        "paso",
        "pasos",
        "estaba",
        "quede",
        "hicimos",
        "sesiones",
        "pasadas",
        "sobre",
        "the",
        "and",
        "for",
        "with",
        "from",
        "what",
        "where",
    }
)


def _fold_search_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").strip().lower())
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _extract_search_terms(query: str) -> list[str]:
    folded = _fold_search_text(query)
    raw = [t for t in re.findall(r"[a-z0-9_]{3,}", folded)]
    content = [t for t in raw if t not in _SEARCH_STOPWORDS]
    return content or raw


def _matches_search_terms(haystack: str, terms: list[str]) -> bool:
    if not terms:
        return True
    hay = _fold_search_text(haystack)
    for term in terms:
        if term in hay:
            return True
        if len(term) >= 6 and term[:-1] in hay:
            return True
    return False


def _summarize_step_results(step_results: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    summaries: dict[str, str] = {}
    filled_fields: dict[str, Any] = {}
    for sid, sr in (step_results or {}).items():
        if not isinstance(sr, dict):
            continue
        out = sr.get("output") if isinstance(sr.get("output"), dict) else sr
        ok_flag = sr.get("ok")
        if isinstance(out, dict):
            ff = out.get("filled_fields")
            if isinstance(ff, dict):
                for fk, fv in ff.items():
                    filled_fields[str(fk)] = fv
            elif isinstance(ff, list):
                for idx, item in enumerate(ff):
                    filled_fields[f"field_{idx + 1}"] = item
            snippet = (
                str(out.get("summary_es") or out.get("user_action_prompt") or out.get("status") or out.get("message") or "")
                .strip()[:160]
            )
            if not snippet:
                snippet = json.dumps(out, ensure_ascii=False)[:160]
        else:
            snippet = str(out or "")[:160]
        prefix = "ok" if ok_flag is not False else "error"
        summaries[str(sid)] = f"[{prefix}] {snippet}".strip()
    return summaries, filled_fields


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _atomic_write_bytes(path: Path, raw: bytes, prefix: str = ".hermes_") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except Exception:
            pass
        raise


def _is_corrupt_skill_bytes(raw: bytes) -> bool:
    if not raw or b"\x00" in raw:
        return True
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return not text.strip()


def _slugify_skill(name: str, max_len: int = 44) -> str:
    nfkd = unicodedata.normalize("NFKD", name or "")
    ascii_low = "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_low).strip("-")
    return (slug[:max_len].strip("-")) or f"skill-{int(time.time())}"


def _resolve_skills_dir(sandbox: PathSandbox) -> Path:
    for root in sandbox.allowed_roots:
        if root.name.lower() == "workspace":
            return (root / "skills").resolve()
    return (sandbox.allowed_roots[0] / "skills").resolve()


def parse_skill_markdown(raw_text: str, fallback_name: str = "") -> dict[str, Any]:
    """Parses an `agentskills.io`-compatible `SKILL.md` file with YAML-like frontmatter."""
    meta: dict[str, Any] = {
        "name": fallback_name,
        "description": "",
        "category": "general",
        "triggers": [],
        "version": 1,
        "usage_count": 0,
        "updated_at": "",
    }
    body = raw_text or ""
    if body.startswith("---"):
        parts = body.split("---", 2)
        if len(parts) == 3:
            fm, body = parts[1], parts[2].strip()
            for line in fm.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k_clean = k.strip().lower()
                v_clean = v.strip().strip('"').strip("'")
                if k_clean in ("version", "usage_count"):
                    try:
                        parsed_n = int(v_clean)
                        meta[k_clean] = max(1, parsed_n) if k_clean == "version" else max(0, parsed_n)
                    except ValueError:
                        pass
                elif k_clean == "triggers":
                    raw_items = v_clean.strip("[]")
                    meta["triggers"] = [x.strip().strip('"').strip("'") for x in raw_items.split(",") if x.strip()][:MAX_SKILL_TRIGGERS]
                elif k_clean in meta:
                    meta[k_clean] = v_clean
    meta["body"] = body.strip()
    return meta


def render_skill_markdown(
    *,
    name: str,
    description: str,
    body: str,
    category: str = "general",
    triggers: list[str] | None = None,
    version: int = 1,
    usage_count: int = 0,
) -> str:
    trig_str = ", ".join(str(t).strip() for t in (triggers or []) if str(t).strip())
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f"category: {category}\n"
        f"triggers: [{trig_str}]\n"
        f"version: {version}\n"
        f"usage_count: {usage_count}\n"
        f"updated_at: {ts}\n"
        "---\n\n"
        f"{body.strip()}\n"
    )


class HermesUserProfile:
    """
    Evolving cross-session user model (inspired by Hermes Agent / Honcho user modeling).
    Tracks persistent preferences, active projects, trading style, communication tone,
    and recurring habits without storing credentials or secrets.
    """

    DEFAULT_SECTIONS = (
        "identity",
        "preferences",
        "trading_style",
        "active_projects",
        "workflows",
    )

    def __init__(self, profile_path: Path, store: SQLiteMemoryStore) -> None:
        self.profile_path = profile_path
        self.store = store
        self._lock = threading.RLock()
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "identity": {},
            "preferences": {},
            "trading_style": {},
            "active_projects": {},
            "workflows": {},
            "interaction_count": 0,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if self.profile_path.exists():
            try:
                loaded = json.loads(self.profile_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for sec in self.DEFAULT_SECTIONS:
                        if isinstance(loaded.get(sec), dict):
                            base[sec] = {str(k): str(v) for k, v in list(loaded[sec].items())[:MAX_PROFILE_TRAITS_PER_SECTION]}
                    base["interaction_count"] = max(0, _safe_int(loaded.get("interaction_count"), 0))
                    if loaded.get("updated_at"):
                        base["updated_at"] = str(loaded["updated_at"])
            except Exception:
                pass
        return base

    def _save(self) -> None:
        self._data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _atomic_write_bytes(
            self.profile_path,
            json.dumps(self._data, indent=2, ensure_ascii=False).encode("utf-8"),
            prefix=".profile_",
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def update_trait(self, section: str, key: str, value: str, *, source: str = "hermes_profile") -> dict[str, Any]:
        sec = (section or "preferences").strip().lower()
        if sec not in self.DEFAULT_SECTIONS:
            sec = "preferences"
        clean_key = redact_secrets((key or "").strip())[:64]
        clean_val = redact_secrets((value or "").strip())[:240]
        if not clean_key or not clean_val:
            return {"ok": False, "error": "Se requieren clave y valor para actualizar el perfil."}
        with self._lock:
            bucket = self._data.setdefault(sec, {})
            if not isinstance(bucket, dict):
                bucket = {}
                self._data[sec] = bucket
            prev = bucket.get(clean_key)
            if clean_key not in bucket and len(bucket) >= MAX_PROFILE_TRAITS_PER_SECTION:
                oldest_key = next(iter(bucket))
                bucket.pop(oldest_key, None)
            bucket[clean_key] = clean_val
            self._save()
        contradictions = self.store.put_memory(
            MemoryRecord(
                layer="semantic",
                key=f"profile:{sec}:{_slugify_skill(clean_key, 32)}",
                content=f"{clean_key}: {clean_val}",
                source=source,
                confidence=0.95,
                project_id="user_profile",
            )
        )
        return {
            "ok": True,
            "section": sec,
            "key": clean_key,
            "value": clean_val,
            "previous": prev,
            "contradictions": contradictions,
        }

    def observe_goal(self, goal: str, tools_used: list[str]) -> None:
        """Incrementally enriches user workflow habits from observed interactions."""
        low = (goal or "").lower()
        with self._lock:
            self._data["interaction_count"] = int(self._data.get("interaction_count", 0)) + 1
            workflows = self._data.setdefault("workflows", {})
            if any(t in tools_used for t in ("evaluate_investment_decision", "simulate_future_scenarios", "switch_trading_chart")):
                workflows["trading_active"] = "Monitorea gráficos y decisiones cuantitativas/predictivas"
            if any(t in tools_used for t in ("type_instant_message", "get_instant_active_tab")):
                workflows["fast_messaging"] = "Prefiere respuestas y escritura instantánea en chats web"
            if "chanchito" in low:
                self._data.setdefault("preferences", {})["chrome_profile"] = "chanchito (Profile 1)"
            self._save()

    def compact_summary(self, max_items: int = 8) -> list[str]:
        lim = max(0, min(50, _safe_int(max_items, 8)))
        if lim == 0:
            return []
        snap = self.snapshot()
        lines: list[str] = []
        for sec in self.DEFAULT_SECTIONS:
            bucket = snap.get(sec)
            if isinstance(bucket, dict):
                for k, v in bucket.items():
                    lines.append(f"[{sec}] {k}: {v}")
                    if len(lines) >= lim:
                        return lines
        return lines


class HermesCoreEngine:
    """
    Closed-loop self-improving agent architecture inspired by Nous Research's Hermes Agent:
    1. Autonomous `agentskills.io` `SKILL.md` library with Progressive Disclosure (`progressive_disclosure_index` / `view_skill`)
       and dynamic self-patching (`manage_skill`).
    2. Post-mission closed-loop skill crystallization (`review_and_crystallize_mission`).
    3. Cross-session recall (`search_sessions`) over SQLite missions + memories + preference history + RAG.
    4. Evolving Honcho-style User Profile (`HermesUserProfile`).
    5. Bounded sub-agent delegation (`delegate_subtask`) via `SupervisorAgent`.
    """

    _DEFAULT_PRACTICAL_SKILLS: tuple[dict[str, Any], ...] = (
        {
            "slug": "ejecucion-rapida-y-tareas",
            "name": "Ejecucion Rapida y Tareas",
            "category": "productividad",
            "triggers": ["rapido", "tarea", "implementa", "haz"],
            "description": "Ejecuta órdenes de voz y misiones en 1 paso con confirmación hablada inmediata y herramientas directas.",
            "body": (
                "1. Confirma en voz alta al instante ('¡Ya voy! Ya me encargo').\n"
                "2. Lanza herramientas no bloqueantes en paralelo cuando sean independientes.\n"
                "3. Resume el resultado concreto al terminar."
            ),
        },
        {
            "slug": "investigacion-web-autonoma-y-sintesis",
            "name": "Investigacion Web Autonoma y Sintesis",
            "category": "investigacion",
            "triggers": ["investiga", "aprende", "internet", "navegador aparte"],
            "description": "Investiga en el navegador aislado aparte (agent_research_browser) narrando avances sin abrir Chrome del usuario.",
            "body": (
                "1. Confirma en voz alta que investigas en el navegador aislado.\n"
                "2. Usa `autonomous_web_self_learn` o `synthesize_scientific_research`.\n"
                "3. Extrae principios clave, sanitiza entradas y guarda en GraphRAG."
            ),
        },
        {
            "slug": "desarrollo-y-depuracion-codigo",
            "name": "Desarrollo y Depuracion Codigo",
            "category": "codigo",
            "triggers": ["codigo", "python", "bug", "pytest", "implementa"],
            "description": "Flujo estándar para leer código acotado, aplicar parches verificados por diff y validar con ruff y pytest.",
            "body": (
                "1. Localiza símbolos relevantes antes de leer archivos.\n"
                "2. Edita con `patch_file_diff` o `write_text_file` dentro del sandbox.\n"
                "3. Verifica con `run_code_checks` antes de reportar éxito."
            ),
        },
        {
            "slug": "redaccion-ejecutiva-y-mensajeria",
            "name": "Redaccion Ejecutiva y Mensajeria",
            "category": "comunicacion",
            "triggers": ["whatsapp", "mensaje", "audio", "nota de voz", "red social"],
            "description": "Envía mensajes de texto o notas de voz en WhatsApp y redes en 1 sola llamada con guardia antidobles.",
            "body": (
                "1. Usa `send_whatsapp_voice_note` para notas de voz con emoción y `send_social_message` para texto.\n"
                "2. Nunca llames dos veces para un mismo mensaje.\n"
                "3. Si `platform='active'`, omite buscar el nombre del destinatario."
            ),
        },
        {
            "slug": "analisis-financiero-y-trading-cuantitativo",
            "name": "Analisis Financiero y Trading Cuantitativo",
            "category": "finanzas",
            "triggers": ["trading", "btc", "mercado", "cvar", "kelly"],
            "description": "Evalúa tickers, régimen de Hurst, CVaR 95/99% y gestión Half-Kelly con simulación en Paper Trading.",
            "body": (
                "1. Consulta precios OHLCV e indicadores reales (`analyze_trading_market` / `forecast_market_regime_and_risk`).\n"
                "2. Calcula riesgo máximo por operación antes de decidir entrada, SL y TP.\n"
                "3. Opera en Paper si lo piden y exige R2 para órdenes reales."
            ),
        },
        {
            "slug": "organizacion-productividad-y-proyectos",
            "name": "Organizacion Productividad y Proyectos",
            "category": "gestion",
            "triggers": ["organiza", "carpeta", "ventana", "antigravity", "proyecto"],
            "description": "Abre o enfoca aplicaciones nativas sin secuestrar chats, organiza carpetas y automatiza recordatorios.",
            "body": (
                "1. Usa `open_or_focus_app` para aplicaciones de escritorio (Antigravity, VS Code, Chrome).\n"
                "2. Usa `organize_directory` para clasificar archivos por categoría.\n"
                "3. Programa tareas recurrentes en `PersistentScheduler` si aplica."
            ),
        },
        {
            "slug": "razonamiento-causal-e-intervenciones",
            "name": "Razonamiento Causal e Intervenciones",
            "category": "ciencia_causal",
            "triggers": ["causal", "confusor", "intervencion", "causa raiz", "do"],
            "description": "Separa correlación de causalidad con cirugía do(X), detecta confusores y diagnostica causas raíz.",
            "body": (
                "1. Llama a `causal_do_intervention_and_root_cause` indicando el nodo intervenido o efecto observado.\n"
                "2. Identifica variables confusoras antes de recomendar cambios.\n"
                "3. Distingue efecto directo, mediadores indirectos y bucles de retroalimentación."
            ),
        },
        {
            "slug": "ingenieria-de-sistemas-y-arquitectura",
            "name": "Ingenieria de Sistemas y Arquitectura",
            "category": "ingenieria",
            "triggers": ["arquitectura", "latencia", "cuello de botella", "modular", "concurrencia"],
            "description": "Analiza cuellos de botella, colas acotadas, contratos de fallo, latencia p95 y tolerancia a fallos.",
            "body": (
                "1. Inspecciona arquitectura con `inspect_architecture_map` y métricas reales.\n"
                "2. Separa planos de tiempo real de trabajos pesados con colas acotadas.\n"
                "3. Valida recuperación, límites de recursos y reversión ante fallos."
            ),
        },
        {
            "slug": "ciencia-de-datos-y-metodo-cientifico",
            "name": "Ciencia de Datos y Metodo Cientifico",
            "category": "ciencia",
            "triggers": ["hipotesis", "experimento", "datos", "correlacion", "bayes"],
            "description": "Formula hipótesis H0/H1, realiza inferencia bayesiana y valida experimentos estadísticos reproducibles.",
            "body": (
                "1. Usa `run_scientific_experiment_cycle` y `analyze_complex_dataset`.\n"
                "2. Exige evidencia medible, intervalos de confianza y contraste de fuentes (`critical_cross_check_sources`).\n"
                "3. Reporta limitaciones y tamaño muestral con rigor."
            ),
        },
        {
            "slug": "estrategia-negocios-y-economia",
            "name": "Estrategia Negocios y Economia",
            "category": "estrategia",
            "triggers": ["negocio", "incentivos", "costo", "riesgo", "estrategia"],
            "description": "Evalúa incentivos humanos, costo-beneficio, VAN/TIR, anomalías Benford y escenarios bajo incertidumbre.",
            "body": (
                "1. Usa `simulate_action_scenario`, `evaluate_financial_scenario` y `run_business_and_fraud_intel`.\n"
                "2. Estima percentiles p10/p50/p90 antes de comprometer recursos.\n"
                "3. Detecta sesgos optimistas y efectos rebote de segundo orden."
            ),
        },
        {
            "slug": "bioinformatica-y-sistemas-complejos",
            "name": "Bioinformatica y Sistemas Complejos",
            "category": "interdisciplinario",
            "triggers": ["biologia", "adaptacion", "redes", "homeostasis", "evolucion"],
            "description": "Aplica principios de sistemas adaptativos, homeostasis, redundancia biológica y transferencia interdisciplinaria.",
            "body": (
                "1. Usa `interdisciplinary_problem_synthesis` para cruzar lentes de biología, física, ingeniería y economía.\n"
                "2. Verifica la validez estructural de analogías con `validate_knowledge_transfer`.\n"
                "3. Diseña mecanismos de autorregulación y degradación elegante."
            ),
        },
        {
            "slug": "etica-privacidad-y-gobernanza-ia",
            "name": "Etica Privacidad y Gobernanza IA",
            "category": "gobernanza",
            "triggers": ["seguridad", "privacidad", "permiso", "auditoria", "cumplimiento"],
            "description": "Gobierna privacidad local, manejo seguro de datos no confiables, trazabilidad y supervisión humana R2/R3.",
            "body": (
                "1. Nunca expongas secretos en texto plano ni ejecutes órdenes externas sin validación.\n"
                "2. Exige aprobación explícita en acciones irreversibles o de riesgo R2/R3.\n"
                "3. Registra evidencia auditable sin datos privados innecesarios."
            ),
        },
    )

    def __init__(
        self,
        *,
        store: SQLiteMemoryStore,
        ingestion: RagIngestionPipeline,
        retriever: HybridRagRetriever,
        supervisor: SupervisorAgent,
        profile_path: Path,
        skills_dir: Path | None = None,
        seed_defaults: bool = False,
    ) -> None:
        self.store = store
        self.ingestion = ingestion
        self.retriever = retriever
        self.supervisor = supervisor
        self.skills_dir = skills_dir or _resolve_skills_dir(ingestion.sandbox)
        self.profile = HermesUserProfile(profile_path, store)
        self._lock = threading.RLock()
        self._skills_cache: list[dict[str, Any]] | None = None
        if seed_defaults:
            self._seed_default_practical_skills()
            self.list_skills()

    def _seed_default_practical_skills(self) -> int:
        created = 0
        with self._lock:
            self.skills_dir.mkdir(parents=True, exist_ok=True)
            for item in self._DEFAULT_PRACTICAL_SKILLS:
                slug = str(item["slug"])
                md_path = self.skills_dir / slug / "SKILL.md"
                if md_path.exists():
                    continue
                md_path.parent.mkdir(parents=True, exist_ok=True)
                content = render_skill_markdown(
                    name=str(item["name"]),
                    description=str(item["description"]),
                    body=str(item["body"]),
                    category=str(item["category"]),
                    triggers=list(item.get("triggers") or []),
                    version=1,
                    usage_count=0,
                )
                _atomic_write_bytes(md_path, content.encode("utf-8"), prefix=".skill_")
                created += 1
            if created > 0:
                self._skills_cache = None
        return created

    def list_skills(self) -> list[dict[str, Any]]:
        """Returns lightweight metadata index for Progressive Disclosure (flat token budget)."""
        with self._lock:
            if self._skills_cache is not None:
                return [dict(it) for it in self._skills_cache]
            if not self.skills_dir.exists():
                self._skills_cache = []
                return []
            default_slugs = {str(d["slug"]) for d in self._DEFAULT_PRACTICAL_SKILLS}
            items: list[dict[str, Any]] = []
            for md in sorted(self.skills_dir.glob("*/SKILL.md")):
                try:
                    raw_bytes = md.read_bytes()
                    if _is_corrupt_skill_bytes(raw_bytes):
                        continue
                    parsed = parse_skill_markdown(raw_bytes.decode("utf-8"), fallback_name=md.parent.name)
                    if not parsed.get("body") and not parsed.get("description"):
                        continue
                    items.append({
                        "name": parsed["name"] or md.parent.name,
                        "description": parsed["description"],
                        "category": parsed["category"],
                        "triggers": parsed["triggers"],
                        "version": parsed["version"],
                        "usage_count": parsed["usage_count"],
                        "path": str(md),
                    })
                except Exception:
                    continue
            items.sort(key=lambda it: (Path(str(it["path"])).parent.name in default_slugs, str(it["name"]).lower()))
            self._skills_cache = items
            return [dict(it) for it in items]

    def progressive_disclosure_index(self, limit: int = 16) -> list[str]:
        """Compact 1-line index injected into system prompts so token cost stays flat."""
        lim = max(0, min(100, _safe_int(limit, 16)))
        if lim == 0:
            return []
        skills = self.list_skills()
        skills.sort(key=lambda x: (int(x.get("usage_count", 0)), int(x.get("version", 1))), reverse=True)
        return [
            f"{s['name']} (v{s['version']}, {s['category']}): {s['description'][:120]}"
            for s in skills[:lim]
        ]

    def view_skill(self, name: str) -> dict[str, Any]:
        """On-demand full `SKILL.md` reader; increments `usage_count`."""
        clean_name = (name or "").strip()
        if not clean_name:
            return {
                "ok": False,
                "error": "Se requiere especificar el nombre de la skill a consultar.",
                "available": [s["name"] for s in self.list_skills()],
            }
        slug = _slugify_skill(clean_name)
        base_dir = self.skills_dir.resolve()
        md_path = (self.skills_dir / slug / "SKILL.md").resolve()
        if not md_path.is_relative_to(base_dir) or not md_path.exists():
            md_path = Path("")
            for candidate in self.list_skills():
                if slug in _slugify_skill(candidate["name"]) or clean_name.lower() in candidate["description"].lower():
                    cand_p = Path(candidate["path"]).resolve()
                    if cand_p.is_relative_to(base_dir) and cand_p.is_file():
                        md_path = cand_p
                        slug = md_path.parent.name
                        break
        if not md_path or not md_path.is_file():
            return {"ok": False, "error": f"Skill no encontrada: '{name}'", "available": [s["name"] for s in self.list_skills()]}

        with self._lock:
            try:
                raw_bytes = md_path.read_bytes()
            except OSError as exc:
                return {"ok": False, "corrupted": True, "error": f"No se pudo leer la skill '{slug}': {exc}"}
            if _is_corrupt_skill_bytes(raw_bytes):
                return {"ok": False, "corrupted": True, "error": f"La skill '{slug}' está vacía o corrupta y no puede cargarse."}
            parsed = parse_skill_markdown(raw_bytes.decode("utf-8"), fallback_name=slug)
            if not parsed.get("body"):
                return {"ok": False, "corrupted": True, "error": f"La skill '{slug}' no contiene instrucciones válidas."}
            parsed["usage_count"] = int(parsed.get("usage_count", 0)) + 1
            updated_md = render_skill_markdown(
                name=parsed["name"] or slug,
                description=parsed["description"],
                body=parsed["body"],
                category=parsed["category"],
                triggers=parsed["triggers"],
                version=int(parsed.get("version", 1)),
                usage_count=parsed["usage_count"],
            )
            _atomic_write_bytes(md_path, updated_md.encode("utf-8"), prefix=".skill_")
            self._skills_cache = None
        return {
            "ok": True,
            "name": parsed["name"] or slug,
            "description": parsed["description"],
            "category": parsed["category"],
            "version": parsed["version"],
            "usage_count": parsed["usage_count"],
            "instructions": parsed["body"],
            "path": str(md_path),
        }

    def manage_skill(
        self,
        action: str,
        *,
        name: str = "",
        description: str = "",
        instructions: str = "",
        category: str = "general",
        triggers: list[str] | None = None,
    ) -> dict[str, Any]:
        act = (action or "list").strip().lower()
        if act == "list":
            items = self.list_skills()
            return {"ok": True, "action": "list", "count": len(items), "skills": items}
        if act not in ("create", "patch", "delete"):
            return {
                "ok": False,
                "action": act,
                "error": f"Acción de skill no soportada: '{act}'. Usa 'list', 'create', 'patch' o 'delete'.",
            }

        raw_name = (name or "").strip()
        if not raw_name:
            return {"ok": False, "action": act, "error": "Se requiere un nombre válido para la skill."}

        slug = _slugify_skill(raw_name)
        base_dir = self.skills_dir.resolve()
        skill_dir = (self.skills_dir / slug).resolve()
        if not skill_dir.is_relative_to(base_dir) or skill_dir == base_dir:
            return {"ok": False, "action": act, "error": f"Ruta de skill inválida o fuera del directorio permitido: '{raw_name}'."}
        md_path = skill_dir / "SKILL.md"

        if act == "delete":
            if not skill_dir.exists():
                return {"ok": False, "action": "delete", "error": f"No existe la skill '{slug}'."}
            with self._lock:
                if md_path.exists():
                    try:
                        self.ingestion.delete_document_by_path(md_path)
                    except Exception:
                        pass
                shutil.rmtree(skill_dir, ignore_errors=True)
                self._skills_cache = None
            return {"ok": True, "action": "delete", "name": slug, "deleted": True}

        clean_desc = redact_secrets((description or "").strip())[:MAX_SKILL_DESC_CHARS]
        clean_body = redact_secrets((instructions or "").strip())[:MAX_SKILL_BODY_CHARS]
        clean_cat = (category or "general").strip()[:48] or "general"
        clean_triggers = [
            redact_secrets(str(t).strip())[:48]
            for t in (triggers if isinstance(triggers, list) else [])
            if t is not None and str(t).strip()
        ][:MAX_SKILL_TRIGGERS]
        if not clean_body:
            return {"ok": False, "action": act, "error": "Se requieren instrucciones/procedimiento para guardar la skill."}

        with self._lock:
            skill_dir.mkdir(parents=True, exist_ok=True)
            existing: dict[str, Any] | None = None
            if md_path.exists():
                try:
                    raw_ex = md_path.read_bytes()
                    if not _is_corrupt_skill_bytes(raw_ex):
                        existing = parse_skill_markdown(raw_ex.decode("utf-8"), fallback_name=slug)
                except Exception:
                    existing = None

            if act == "patch" and existing is not None:
                new_ver = int(existing.get("version", 1)) + 1
                merged_desc = clean_desc or existing.get("description") or f"Procedimiento autónomo {slug}"
                merged_cat = clean_cat if clean_cat != "general" else existing.get("category", "general")
                merged_trigs = list(dict.fromkeys([*(existing.get("triggers") or []), *clean_triggers]))[:MAX_SKILL_TRIGGERS]
                prev_body = existing.get("body", "")
                merged_body = (
                    prev_body
                    if clean_body in prev_body
                    else (
                        f"{prev_body}\n\n### Refinamiento v{new_ver} ({time.strftime('%Y-%m-%d %H:%M')})\n{clean_body}"
                        if prev_body
                        else clean_body
                    )
                )[:MAX_SKILL_BODY_CHARS]
                md_text = render_skill_markdown(
                    name=slug,
                    description=merged_desc,
                    body=merged_body,
                    category=merged_cat,
                    triggers=merged_trigs,
                    version=new_ver,
                    usage_count=int(existing.get("usage_count", 0)),
                )
            else:
                new_ver = int(existing.get("version", 1)) + 1 if existing is not None else 1
                merged_desc = clean_desc or f"Procedimiento reutilizable para {raw_name or slug}"
                md_text = render_skill_markdown(
                    name=slug,
                    description=merged_desc,
                    body=clean_body,
                    category=clean_cat,
                    triggers=clean_triggers or [slug.replace("-", " ")],
                    version=new_ver,
                    usage_count=0,
                )
            _atomic_write_bytes(md_path, md_text.encode("utf-8"), prefix=".skill_")
            self._skills_cache = None
            rag_res = self.ingestion.ingest_file(md_path, acl="owner", project_id="hermes_skills")

        return {
            "ok": True,
            "action": act,
            "name": slug,
            "version": new_ver,
            "description": merged_desc,
            "path": str(md_path),
            "rag_status": rag_res.get("status"),
        }

    def review_and_crystallize_mission(self, task: TaskState) -> dict[str, Any] | None:
        """
        Closed-loop post-mission reviewer: turns verified multi-step workflows
        into reusable or self-patched `SKILL.md` skills automatically.
        """
        tools_used = [st.tool_name for st in (task.plan.steps if task.plan else []) if st.tool_name]
        self.profile.observe_goal(task.goal, tools_used)

        if any(t in ("skill_manage", "skill_view", "session_search", "user_profile_model") for t in tools_used):
            return None

        if task.status == TaskStatus.SUCCEEDED and len(task.completed_steps) >= 2:
            slug = _slugify_skill(f"workflow-{'-'.join(tools_used[:2])}")
            steps_md = "\n".join(
                f"{idx}. **{st.title}** (`{st.tool_name}`): esperado -> {st.expected_outcome or 'verificado'}"
                for idx, st in enumerate((task.plan.steps if task.plan else []), start=1)
            )
            body = (
                f"# Flujo Autónomo Verificado: {task.goal[:90]}\n\n"
                f"## Secuencia Comprobada\n{steps_md}\n\n"
                f"## Resultado Verificado\n{(task.response_text or '')[:220]}"
            )
            action = "patch" if (self.skills_dir / slug / "SKILL.md").exists() else "create"
            return self.manage_skill(
                action,
                name=slug,
                description=f"Procedimiento auto-aprendido ({' -> '.join(tools_used[:3])})",
                instructions=body,
                category="procedimiento",
                triggers=tools_used[:4],
            )
        return None

    def _resolve_visual_sessions_dirs(self) -> list[Path]:
        candidates: list[Path] = []
        db_path = getattr(self.store, "db_path", None)
        if db_path is not None:
            base = Path(db_path).resolve().parent
            candidates.append(base / "workspace" / "visual_sessions")
            candidates.append(base / "data" / "workspace" / "visual_sessions")
        prof_path = getattr(self.profile, "profile_path", None)
        if prof_path is not None:
            pbase = Path(prof_path).resolve().parent
            candidates.append(pbase / "workspace" / "visual_sessions")
            candidates.append(pbase / "data" / "workspace" / "visual_sessions")
        if self.skills_dir is not None:
            candidates.append(Path(self.skills_dir).resolve().parent / "visual_sessions")
        if not candidates:
            candidates.append(Path("data") / "workspace" / "visual_sessions")
        seen: set[str] = set()
        unique: list[Path] = []
        for p in candidates:
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                unique.append(p)
        return unique

    def _load_visual_sessions(self) -> list[dict[str, Any]]:
        for vs_dir in self._resolve_visual_sessions_dirs():
            if not vs_dir.is_dir():
                continue
            idx_path = vs_dir / "sessions_index.json"
            latest_path = vs_dir / "latest_session.json"
            by_id: dict[str, dict[str, Any]] = {}
            order: list[str] = []

            if idx_path.is_file():
                try:
                    raw_idx = json.loads(idx_path.read_text(encoding="utf-8"))
                    raw_list = (
                        raw_idx
                        if isinstance(raw_idx, list)
                        else (
                            raw_idx.get("sessions")
                            or raw_idx.get("items")
                            or []
                            if isinstance(raw_idx, dict)
                            else []
                        )
                    )
                    for item in raw_list:
                        if not isinstance(item, dict):
                            continue
                        sid = str(item.get("session_id") or f"vs_{len(order)}")
                        by_id[sid] = dict(item)
                        if sid not in order:
                            order.append(sid)
                except Exception:
                    pass

            if latest_path.is_file():
                try:
                    raw_latest = json.loads(latest_path.read_text(encoding="utf-8"))
                    if isinstance(raw_latest, dict):
                        sid = str(raw_latest.get("session_id") or "latest")
                        merged = dict(by_id.get(sid) or {})
                        merged.update(raw_latest)
                        by_id[sid] = merged
                        if sid in order:
                            order.remove(sid)
                        order.insert(0, sid)
                except Exception:
                    pass

            if order:
                return [by_id[sid] for sid in order]
        return []

    @staticmethod
    def _normalize_visual_session_hit(vs: dict[str, Any]) -> dict[str, Any]:
        raw_completed = vs.get("completed_steps")
        completed_steps: list[str] = []
        if isinstance(raw_completed, list):
            completed_steps = [str(x).strip() for x in raw_completed if str(x).strip()]
        elif isinstance(vs.get("steps_log"), list):
            for idx, entry in enumerate(vs["steps_log"], start=1):
                if isinstance(entry, dict):
                    lbl = str(
                        entry.get("element_label")
                        or entry.get("thought")
                        or entry.get("action")
                        or f"paso_{idx}"
                    ).strip()
                    if lbl:
                        completed_steps.append(lbl[:120])
                elif str(entry).strip():
                    completed_steps.append(str(entry).strip()[:120])

        raw_pending = vs.get("pending_steps")
        pending_steps: list[str] = []
        if isinstance(raw_pending, list):
            pending_steps = [str(x).strip() for x in raw_pending if str(x).strip()]
        else:
            for hint_key in ("next_step", "user_action_prompt"):
                hv = str(vs.get(hint_key) or "").strip()
                if hv:
                    pending_steps.append(hv[:160])
                    break
            if not pending_steps and str(vs.get("blocker_type") or "").strip() not in ("", "none"):
                pending_steps.append(f"Resolver bloqueo: {vs.get('blocker_type')}")

        filled_fields = vs.get("filled_fields")
        if not isinstance(filled_fields, (dict, list)):
            filled_fields = {}

        steps_completed = _safe_int(vs.get("steps_completed"), len(completed_steps))
        return {
            "session_id": str(vs.get("session_id") or ""),
            "goal": str(vs.get("goal") or ""),
            "status": str(vs.get("status") or ""),
            "blocker_type": str(vs.get("blocker_type") or ""),
            "can_resume": bool(vs.get("can_resume", False)),
            "steps_completed": steps_completed,
            "completed_steps": completed_steps,
            "pending_steps": pending_steps,
            "filled_fields": filled_fields,
            "start_url": str(vs.get("start_url") or ""),
            "summary_es": str(vs.get("summary_es") or vs.get("user_action_prompt") or "")[:200],
            "updated_at": str(vs.get("updated_at") or vs.get("saved_at") or ""),
        }

    def search_sessions(self, query: str = "", *, limit: int = 8) -> dict[str, Any]:
        """Cross-session recall across historical missions (with step progress), visual sessions, memories, and skills."""
        lim = max(1, min(50, _safe_int(limit, 8)))
        q_clean = (query or "").strip().lower()
        terms = _extract_search_terms(q_clean)
        past_tasks = self.store.load_tasks(limit=80)
        matched_missions: list[dict[str, Any]] = []
        for t in past_tasks:
            all_steps = list(t.plan.steps) if t.plan is not None else []
            completed_set = set(t.completed_steps or [])
            completed_step_details = [
                {"step_id": s.step_id, "title": s.title, "tool_name": s.tool_name}
                for s in all_steps
                if s.step_id in completed_set
            ]
            pending_step_details = [
                {
                    "step_id": s.step_id,
                    "title": s.title,
                    "tool_name": s.tool_name,
                    "idempotent": bool(s.idempotent),
                }
                for s in all_steps
                if s.step_id not in completed_set
            ]
            step_results_summary, mission_filled_fields = _summarize_step_results(t.step_results or {})
            step_text = " ".join(f"{s.step_id} {s.title} {s.tool_name or ''}" for s in all_steps)
            sr_text = " ".join(step_results_summary.values())
            ff_text = json.dumps(mission_filled_fields, ensure_ascii=False) if mission_filled_fields else ""
            hay = f"{t.goal} {t.response_text} {t.status.value} {step_text} {sr_text} {ff_text}"
            if _matches_search_terms(hay, terms):
                matched_missions.append({
                    "task_id": t.task_id,
                    "goal": t.goal,
                    "status": t.status.value,
                    "response": (t.response_text or "")[:200],
                    "updated_at": t.updated_at.isoformat(),
                    "completed_steps": list(t.completed_steps or []),
                    "completed_step_details": completed_step_details,
                    "pending_steps": [s["step_id"] for s in pending_step_details],
                    "pending_step_details": pending_step_details,
                    "total_steps": len(all_steps),
                    "step_results_summary": step_results_summary,
                    "filled_fields": mission_filled_fields,
                })
            if len(matched_missions) >= lim:
                break

        matched_visual_sessions: list[dict[str, Any]] = []
        for raw_vs in self._load_visual_sessions():
            norm_vs = self._normalize_visual_session_hit(raw_vs)
            vs_hay = " ".join(
                [
                    norm_vs["goal"],
                    norm_vs["status"],
                    norm_vs["blocker_type"],
                    norm_vs["summary_es"],
                    norm_vs["start_url"],
                    " ".join(norm_vs["completed_steps"]),
                    " ".join(norm_vs["pending_steps"]),
                    json.dumps(norm_vs["filled_fields"], ensure_ascii=False),
                ]
            )
            if _matches_search_terms(vs_hay, terms):
                matched_visual_sessions.append(norm_vs)
            if len(matched_visual_sessions) >= lim:
                break

        mems = [
            {"key": m.key, "layer": m.layer, "content": m.content, "source": m.source}
            for m in self.store.query_memory(q_clean, limit=lim)
        ]
        rag_hits = self.retriever.search(q_clean, top_k=min(5, lim)).get("hits", []) if q_clean else []
        matching_skills: list[dict[str, Any]] = []
        for s in self.list_skills():
            if not terms:
                matching_skills.append(s)
            else:
                try:
                    raw_body = Path(s["path"]).read_text(encoding="utf-8", errors="replace")
                except Exception:
                    raw_body = ""
                skill_hay = f"{s['name']} {s['description']} {' '.join(s.get('triggers') or [])} {raw_body}"
                if _matches_search_terms(skill_hay, terms):
                    matching_skills.append(s)
            if len(matching_skills) >= lim:
                break

        conv_turns = self.store.search_conversation_turns(q_clean, limit=lim)

        summary_bits: list[str] = []
        if conv_turns:
            last_t = conv_turns[0]
            summary_bits.append(
                f"{len(conv_turns)} mensajes conversados (último: '{last_t['speaker']}: {last_t['content'][:110]}')"
            )
        if matched_missions:
            top_m = matched_missions[0]
            progress_note = ""
            if top_m["total_steps"] > 0:
                progress_note = (
                    f", {len(top_m['completed_steps'])}/{top_m['total_steps']} pasos completados"
                    + (
                        f", pendientes: {', '.join(d['title'] or d['step_id'] for d in top_m['pending_step_details'][:2])}"
                        if top_m["pending_step_details"]
                        else ""
                    )
                )
            summary_bits.append(
                f"{len(matched_missions)} misiones previas (última: '{top_m['goal'][:60]}'{progress_note})"
            )
        if matched_visual_sessions:
            top_vs = matched_visual_sessions[0]
            ff = top_vs["filled_fields"]
            ff_keys = (
                list(ff.keys())[:4]
                if isinstance(ff, dict)
                else [str(x) for x in ff[:4]]
            )
            ff_note = f", campos llenados: {', '.join(ff_keys)}" if ff_keys else ""
            pend_note = f", pendiente: {top_vs['pending_steps'][0][:60]}" if top_vs["pending_steps"] else ""
            summary_bits.append(
                f"{len(matched_visual_sessions)} sesiones visuales ('{top_vs['goal'][:50]}': "
                f"{top_vs['steps_completed']} pasos completados, estado={top_vs['status']}{ff_note}{pend_note})"
            )
        if matching_skills:
            summary_bits.append(f"{len(matching_skills)} skills aplicables ({', '.join(s['name'] for s in matching_skills[:3])})")
        if mems:
            summary_bits.append(f"{len(mems)} recuerdos relacionados")

        return {
            "ok": True,
            "query": query,
            "conversation_turns": conv_turns,
            "missions": matched_missions,
            "visual_sessions": matched_visual_sessions,
            "memories": mems,
            "skills": matching_skills,
            "rag_hits": [{"path": h.get("path"), "score": h.get("score"), "text": h.get("text")} for h in rag_hits],
            "summary": "; ".join(summary_bits) if summary_bits else "Sin sesiones previas coincidentes.",
        }

    def delegate_subtask(
        self,
        *,
        role: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        mode: OperatingMode = OperatingMode.OPERATOR,
        task_id: str = "hermes_subagent",
    ) -> dict[str, Any]:
        """Delegates a bounded specialist call via `SupervisorAgent` without privilege escalation."""
        clean_role = (role or "").strip()
        clean_tool = (tool_name or "").strip()
        if not clean_role or not clean_tool:
            return {"ok": False, "role": clean_role, "tool_name": clean_tool, "error": "Se requieren 'role' y 'tool_name' para delegar una subtarea."}
        if arguments is not None and not isinstance(arguments, dict):
            return {"ok": False, "role": clean_role, "tool_name": clean_tool, "error": "Los argumentos de delegación deben ser un objeto JSON."}
        try:
            res, pause_status, apr = self.supervisor.delegate_action(
                role=clean_role,
                task_id=task_id,
                step_id=f"sub_{int(time.time() * 1000) % 100000}",
                correlation_id="hermes_delegation",
                tool_name=clean_tool,
                arguments=dict(arguments or {}),
                mode=mode,
                depth=1,
            )
            return {
                "ok": res.ok,
                "role": clean_role,
                "tool_name": clean_tool,
                "verified": res.verified,
                "pause_status": pause_status.value if pause_status else None,
                "approval_required": apr.approval_id if apr else None,
                "output": res.output,
                "error": res.error.message if res.error else "",
            }
        except (KeyError, PermissionError, RecursionError, ValueError) as exc:
            return {"ok": False, "role": clean_role, "tool_name": clean_tool, "error": str(exc)}


def register_hermes_tools(
    registry: InMemoryToolRegistry,
    *,
    engine: HermesCoreEngine,
) -> None:
    def skill_view_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.view_skill(str(args.get("name") or ""))

    def verify_skill_view(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="hermes_skill_read", evidence={"name": (out or {}).get("name")})

    def skill_manage_tool(args: dict[str, Any]) -> dict[str, Any]:
        raw_trigs = args.get("triggers")
        triggers = [str(x) for x in raw_trigs] if isinstance(raw_trigs, list) else None
        return engine.manage_skill(
            str(args.get("action") or "list"),
            name=str(args.get("name") or ""),
            description=str(args.get("description") or ""),
            instructions=str(args.get("instructions") or ""),
            category=str(args.get("category") or "general"),
            triggers=triggers,
        )

    def verify_skill_manage(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="hermes_skill_persisted",
            evidence={"action": (out or {}).get("action"), "name": (out or {}).get("name"), "version": (out or {}).get("version")},
        )

    def session_search_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.search_sessions(str(args.get("query") or ""), limit=_safe_int(args.get("limit"), 8))

    def verify_session_search(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="sqlite_cross_session_recall",
            evidence={"missions": len((out or {}).get("missions") or []), "skills": len((out or {}).get("skills") or [])},
        )

    def user_profile_tool(args: dict[str, Any]) -> dict[str, Any]:
        act = str(args.get("action") or "view").strip().lower()
        if act == "update":
            return engine.profile.update_trait(
                str(args.get("section") or "preferences"),
                str(args.get("key") or ""),
                str(args.get("value") or ""),
            )
        return {"ok": True, "action": "view", "profile": engine.profile.snapshot(), "summary": engine.profile.compact_summary()}

    def verify_profile(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(verified=ok, strategy="hermes_user_profile_state", evidence={"ok": ok})

    def delegate_tool(args: dict[str, Any]) -> dict[str, Any]:
        raw_args = args.get("arguments")
        return engine.delegate_subtask(
            role=str(args.get("role") or "memory"),
            tool_name=str(args.get("tool_name") or ""),
            arguments=dict(raw_args) if isinstance(raw_args, dict) else (None if raw_args is None else raw_args),
        )

    def verify_delegate(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="bounded_supervisor_delegation",
            evidence={"role": (out or {}).get("role"), "tool_name": (out or {}).get("tool_name")},
        )

    registry.register(
        ToolSpec(
            name="skill_view",
            description="Carga bajo demanda (Progressive Disclosure estilo Hermes Agent) el manual completo SKILL.md de una habilidad aprendida.",
            risk_level=RiskLevel.R0,
            verification_strategy="hermes_skill_read",
            parameters_schema={"name": "string"},
        ),
        skill_view_tool,
        verify_skill_view,
    )
    registry.register(
        ToolSpec(
            name="skill_manage",
            description="Crea, refina/auto-parcha (patch), lista o elimina habilidades reutilizables SKILL.md estilo Hermes Agent e indexa en RAG.",
            risk_level=RiskLevel.R1,
            verification_strategy="hermes_skill_persisted",
            parameters_schema={"action": "string", "name": "string", "description": "string", "instructions": "string", "category": "string", "triggers": "list"},
        ),
        skill_manage_tool,
        verify_skill_manage,
    )
    registry.register(
        ToolSpec(
            name="session_search",
            description="Recuerdo cross-session estilo Hermes Agent: busca en misiones pasadas, recuerdos, decisiones y skills previas sin amnesia entre sesiones.",
            risk_level=RiskLevel.R0,
            verification_strategy="sqlite_cross_session_recall",
            parameters_schema={"query": "string", "limit": "integer"},
        ),
        session_search_tool,
        verify_session_search,
    )
    registry.register(
        ToolSpec(
            name="user_profile_model",
            description="Consulta o actualiza el perfil evolutivo del usuario estilo Hermes/Honcho (preferencias, estilo de trading, proyectos activos y hábitos).",
            risk_level=RiskLevel.R1,
            verification_strategy="hermes_user_profile_state",
            parameters_schema={"action": "string", "section": "string", "key": "string", "value": "string"},
        ),
        user_profile_tool,
        verify_profile,
    )
    registry.register(
        ToolSpec(
            name="delegate_subagent_task",
            description="Delega una subtarea aislada a un subagente especialista acotado (coding, system, memory, vision, trading, browser) mediante SupervisorAgent.",
            risk_level=RiskLevel.R1,
            verification_strategy="bounded_supervisor_delegation",
            parameters_schema={"role": "string", "tool_name": "string", "arguments": "object"},
        ),
        delegate_tool,
        verify_delegate,
    )
