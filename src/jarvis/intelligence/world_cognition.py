from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from jarvis.core.contracts import DataSensitivity, RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.tools.registry import InMemoryToolRegistry

_MAX_CAUSAL_DFS_VISITS = 3000


def _safe_finite_float(val: Any, default: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        out = float(val)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".wm_", suffix=".tmp", dir=str(path.parent))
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


def _tokenize_terms(text: str) -> set[str]:
    stop = {
        "para", "como", "sobre", "entre", "desde", "hasta", "donde", "cuando", "porque",
        "cuales", "estos", "estas", "todo", "toda", "todos", "solo", "algo", "hacer",
        "puede", "tener", "tiene", "nivel", "forma", "general", "profundo", "mundo",
    }
    terms = set(re.findall(r"[a-záéíóúñ0-9_]{4,}", _strip_accents(text).lower()))
    return terms - stop


def _extract_causal_links(
    topic: str,
    text: str,
    *,
    domain: str = "general",
    explicit_relations: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    for rel in explicit_relations if isinstance(explicit_relations, list) else []:
        if not isinstance(rel, dict):
            continue
        cause = redact_secrets(str(rel.get("cause") or "").strip())
        effect = redact_secrets(str(rel.get("effect") or "").strip())
        mech = redact_secrets(str(rel.get("mechanism") or "relación causal directa").strip())
        pol = str(rel.get("polarity") or "positive").strip().lower()
        conf = max(0.2, min(0.99, _safe_finite_float(rel.get("confidence", 0.85), 0.85)))
        if cause and effect:
            links.append({
                "cause": cause[:120],
                "mechanism": mech[:140],
                "effect": effect[:120],
                "polarity": pol if pol in ("positive", "negative", "conditional") else "positive",
                "confidence": round(conf, 3),
                "domain": domain,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })

    patterns = (
        re.compile(r"(?:si|cuando)\s+([^,.;:]{4,90}?)\s*(?:entonces|,|->)\s*([^.;]{4,110})", re.IGNORECASE),
        re.compile(r"([^,.;:]{4,80}?)\s*(?:->|=>)\s*([^.;]{4,110})", re.IGNORECASE),
        re.compile(
            r"([^,.;]{4,80}?)\s+(?:provoca|causa|genera|produce|reduce|aumenta|impulsa)\s+([^.;]{4,110})",
            re.IGNORECASE,
        ),
    )
    for pat in patterns:
        for m in pat.finditer(text or ""):
            c_txt = m.group(1).strip(" -:;,.")
            e_txt = m.group(2).strip(" -:;,.")
            if c_txt and e_txt and c_txt.lower() != e_txt.lower():
                neg = any(w in m.group(0).lower() for w in ("reduce", "disminuye", "evita", "frena"))
                links.append({
                    "cause": redact_secrets(c_txt[:110]),
                    "mechanism": f"inferencia causal ({domain})",
                    "effect": redact_secrets(e_txt[:110]),
                    "polarity": "negative" if neg else "positive",
                    "confidence": 0.78,
                    "domain": domain,
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                })

    if not links and text.strip():
        clean_clause = re.split(r"[.!?\n]", text.strip())[0].strip()[:110]
        links.append({
            "cause": redact_secrets((topic or "Concepto observado")[:90]),
            "mechanism": f"principio operativo ({domain})",
            "effect": redact_secrets(clean_clause or "Mejora de decisión en contexto real"),
            "polarity": "positive",
            "confidence": 0.72,
            "domain": domain,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
    return links[:10]


def _derive_cross_domain_analogy(domain: str, topic: str) -> str:
    d = domain.lower()
    if any(k in d for k in ("finan", "trading", "econ", "mercad")):
        return (
            f"Análogo en ingeniería de control ({topic[:40]}): igual que la volatilidad extrema exige amortiguación "
            "para no saturar un circuito, los mercados requieren dimensionamiento fraccional (Half-Kelly) y control de cola (CVaR)."
        )
    if any(k in d for k in ("cienc", "academ", "investig", "fisic", "bio")):
        return (
            f"Análogo sistémico ({topic[:40]}): hipótesis -> evidencia empírica -> revisión bayesiana de creencias "
            "equivalente al ciclo hipótesis-prueba en diagnóstico técnico y toma de decisiones."
        )
    return (
        f"Transferencia multidominio ({topic[:40]}): el mismo bucle causa -> retroalimentación -> efecto aplica "
        "en sistemas técnicos, incentivos humanos y dinámica de riesgos."
    )


_DISCIPLINARY_LENSES: dict[str, dict[str, Any]] = {
    "ingenieria_sistemas": {
        "title": "Ingeniería de Sistemas y Fiabilidad",
        "keywords": ("latencia", "sistema", "arquitectura", "codigo", "código", "api", "hilo", "cola", "red", "error"),
        "model": "Colas acotadas, desacoplamiento plano de control vs ejecución, circuit breakers y backpressure.",
        "question": "¿Dónde se acopla un recurso lento con el camino crítico o falta aislamiento ante fallos?",
        "metric": "p95_latency_ms y tasa de errores recuperables",
    },
    "ciencia_causal": {
        "title": "Ciencia Causal (Do-Calculus y Contrafactuales)",
        "keywords": ("causa", "efecto", "correlacion", "correlación", "confusor", "intervencion", "intervención", "por que", "por qué"),
        "model": "Grafos acíclicos dirigidos (DAG), cirugía do(X), control de confusores y separación directa/mediada.",
        "question": "¿El patrón observado responde a una intervención real sobre X o a un confusor oculto Z?",
        "metric": "efecto causal promedio neto tras bloquear backdoor paths",
    },
    "economia_incentivos": {
        "title": "Economía e Incentivos",
        "keywords": ("costo", "precio", "mercado", "incentivo", "inversion", "inversión", "trading", "riesgo", "roi"),
        "model": "Costo de oportunidad, utilidad marginal decreciente, asimetría de información e incentivos dinámicos.",
        "question": "¿Qué comportamiento indeseado inducen los incentivos o qué costo oculto aparece al escalar?",
        "metric": "costo esperado por unidad de valor y drawdown bajo estrés",
    },
    "psicologia_cognitiva": {
        "title": "Psicología Cognitiva e Interacción Humana",
        "keywords": ("usuario", "voz", "conversacion", "conversación", "atencion", "atención", "sesgo", "habla", "confianza"),
        "model": "Carga cognitiva, sesgo de confirmación, calibración de confianza y turnos conversacionales fluidos.",
        "question": "¿Qué ambigüedad, fricción atencional o sesgo humano puede distorsionar la interpretación?",
        "metric": "claridad percibida, tasa de correcciones e interrupciones limpias",
    },
    "biologia_sistemas": {
        "title": "Biología de Sistemas y Adaptación",
        "keywords": ("adapt", "evoluc", "bio", "homeostasis", "bucle", "retroaliment", "resiliencia", "salud"),
        "model": "Homeostasis por retroalimentación negativa, redundancia funcional y selección adaptativa sin pérdida de estabilidad.",
        "question": "¿Cómo se autorregula el sistema frente a perturbaciones sin entrar en oscilaciones?",
        "metric": "tiempo de recuperación a equilibrio y margen de homeostasis",
    },
    "ciencia_datos": {
        "title": "Ciencia de Datos e Inferencia Estadística",
        "keywords": ("dato", "datos", "modelo", "bayes", "muestra", "estadistic", "experimento", "metrica", "métrica"),
        "model": "Inferencia bayesiana, separación señal/ruido, validación fuera de muestra y tamaño del efecto.",
        "question": "¿Cuánta evidencia independiente respalda la hipótesis frente al azar o sobreajuste?",
        "metric": "intervalo de confianza 95% y poder estadístico",
    },
    "estrategia_negocios": {
        "title": "Estrategia Operativa y Gestión",
        "keywords": ("proyecto", "producto", "equipo", "estrategia", "prioridad", "plan", "competencia"),
        "model": "Teoría de restricciones (cuello de botella único), opcionalidad reversible y secuenciación de hitos.",
        "question": "¿Cuál es la única restricción crítica cuya mejora desbloquea al resto del flujo?",
        "metric": "throughput del cuello de botella y reversibilidad de decisiones",
    },
    "etica_gobernanza": {
        "title": "Ética, Privacidad y Gobernanza",
        "keywords": ("seguridad", "permiso", "privacidad", "secreto", "etico", "ético", "auditoria", "auditoría"),
        "model": "Mínimo privilegio configurable, trazabilidad sin exposición de secretos y consentimiento explícito en riesgos altos.",
        "question": "¿Qué impacto irreversible o fuga de datos ocurriría si falla el caso límite?",
        "metric": "trazabilidad auditable y cumplimiento R0–R3",
    },
}


class DeepWorldModelEngine:
    """
    JARVIS v3.0 Cognitive Core:
    - General first-principles reasoning & dialectical synthesis
    - Continuous learning + Deep causal self-learning graph (`world_model_graph.json`)
    - Human-like contextual, social, and physical common-sense world comprehension
    """

    def __init__(
        self,
        *,
        data_dir: Path,
        learning: Any = None,
        retriever: Any = None,
        hermes: Any = None,
        router: Any = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.graph_path = self.data_dir / "world_model_graph.json"
        self.learning = learning
        self.retriever = retriever
        self.hermes = hermes
        self.router = router
        self._lock = threading.Lock()
        self._graph: dict[str, Any] | None = None

    def _ensure_graph(self) -> dict[str, Any]:
        if self._graph is not None:
            return self._graph
        if self.graph_path.exists():
            try:
                loaded = json.loads(self.graph_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    loaded["nodes"] = dict(loaded["nodes"]) if isinstance(loaded.get("nodes"), dict) else {}
                    loaded["causal_edges"] = (
                        [e for e in loaded["causal_edges"] if isinstance(e, dict)]
                        if isinstance(loaded.get("causal_edges"), list)
                        else []
                    )
                    loaded["mental_models"] = (
                        [m for m in loaded["mental_models"] if isinstance(m, dict)]
                        if isinstance(loaded.get("mental_models"), list)
                        else []
                    )
                    cal = loaded.get("epistemic_calibration")
                    loaded["epistemic_calibration"] = (
                        dict(cal) if isinstance(cal, dict) else {"total_lessons": 0, "total_reflections": 0}
                    )
                    self._graph = loaded
                    return self._graph
            except Exception:
                pass
        self._graph = {
            "nodes": {},
            "causal_edges": [],
            "mental_models": [],
            "epistemic_calibration": {"total_lessons": 0, "total_reflections": 0},
        }
        return self._graph

    def _merge_edges(self, edges: list[dict[str, Any]]) -> tuple[int, int]:
        with self._lock:
            g = self._ensure_graph()
            existing = g["causal_edges"]
            idx_map = {
                (
                    _strip_accents(str(e.get("cause") or "")).lower(),
                    _strip_accents(str(e.get("effect") or "")).lower(),
                    str(e.get("domain") or "general").lower(),
                ): i
                for i, e in enumerate(existing)
            }
            added = 0
            for edge in edges:
                c_name = str(edge["cause"]).strip()
                e_name = str(edge["effect"]).strip()
                dom = str(edge.get("domain") or "general").lower()
                g["nodes"][c_name] = {"domain": dom, "last_seen": edge["updated_at"]}
                g["nodes"][e_name] = {"domain": dom, "last_seen": edge["updated_at"]}
                key = (_strip_accents(c_name).lower(), _strip_accents(e_name).lower(), dom)
                if key in idx_map:
                    old = existing[idx_map[key]]
                    old["confidence"] = round(min(0.99, float(old.get("confidence", 0.7)) + 0.05), 3)
                    old["updated_at"] = edge["updated_at"]
                else:
                    idx_map[key] = len(existing)
                    existing.append(edge)
                    added += 1
            if len(existing) > 800:
                g["causal_edges"] = existing[-800:]
            g["epistemic_calibration"]["total_lessons"] = int(
                g["epistemic_calibration"].get("total_lessons", 0)
            ) + max(1, added)
            _atomic_write_json(self.graph_path, g)
            return added, len(g["causal_edges"])

    def compact_prompt_summary(self, limit: int = 5) -> list[str]:
        if not self.graph_path.exists() and self._graph is None:
            return []
        with self._lock:
            g = self._ensure_graph()
            edges = list(g.get("causal_edges") or [])
        ranked = sorted(edges, key=lambda x: float(x.get("confidence", 0.5)), reverse=True)[:limit]
        return [
            f"[{e.get('domain', 'general')}] {e.get('cause')} -> {e.get('effect')} (conf={e.get('confidence')})"
            for e in ranked
        ]

    def deep_self_learn(
        self,
        *,
        topic: str,
        experience_or_text: str,
        domain: str = "general",
        causal_relations: list[dict[str, Any]] | None = None,
        create_skill: bool = False,
    ) -> dict[str, Any]:
        """Performs deep causal self-learning: abstracts principles, updates world model graph, RAG, and skills."""
        clean_text = redact_secrets((experience_or_text or "").strip())
        if not clean_text:
            return {"ok": False, "error": "Se requiere texto o experiencia para ejecutar autoaprendizaje profundo."}
        clean_topic = redact_secrets((topic or "").strip()) or "Modelo Causal Aprendido"
        dom = (domain or "general").strip().lower()

        links = _extract_causal_links(clean_topic, clean_text, domain=dom, explicit_relations=causal_relations)
        added_count, total_edges = self._merge_edges(links)

        sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean_text) if s.strip()]
        core_principle = sentences[0][:240] if sentences else clean_text[:240]
        first_link = links[0]
        counterfactual = (
            f"Contrafactual: si '{first_link['cause']}' no ocurre o se invierte, "
            f"'{first_link['effect']}' pierde fuerza o cambia de signo según el contexto ({dom})."
        )
        self_critique = (
            "Límite epistémico: verificar antes si el mecanismo depende de estabilidad de régimen "
            "o de incentivos específicos de los actores involucrados."
        )
        analogy = _derive_cross_domain_analogy(dom, clean_topic)

        with self._lock:
            g = self._ensure_graph()
            g["mental_models"].append({
                "topic": clean_topic,
                "domain": dom,
                "core_principle": core_principle,
                "counterfactual": counterfactual,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            g["mental_models"] = g["mental_models"][-250:]
            _atomic_write_json(self.graph_path, g)
            total_nodes = len(g["nodes"])

        rag_persisted = False
        if self.learning is not None:
            formatted = (
                f"Principio: {core_principle} | Cadenas causales: "
                + "; ".join(f"{lk['cause']} -> {lk['effect']}" for lk in links[:4])
                + f" | {counterfactual}"
            )
            l_res = self.learning.learn(
                clean_topic,
                formatted,
                category="concepto" if dom == "general" else dom,
                source="deep_self_learn",
                confidence=0.93,
                tags=[dom, "autoaprendizaje_profundo", "modelo_causal"],
            )
            rag_persisted = bool(l_res.get("ok"))

        skill_created = False
        is_proc = create_skill or any(
            tok in clean_text.lower() for tok in ("paso ", "luego ", "después ", "despues ", "flujo ", "automatiza")
        )
        if is_proc and self.hermes is not None:
            try:
                sk = self.hermes.manage_skill(
                    action="create",
                    name=clean_topic[:48],
                    description=f"Procedimiento auto-aprendido en dominio {dom}",
                    instructions=f"1. Objetivo: {core_principle}\n2. Reglas causales: {clean_text[:500]}\n3. Verificación: {counterfactual}",
                    category=dom,
                    triggers=[clean_topic.lower(), dom],
                )
                skill_created = bool(sk.get("ok"))
            except Exception:
                skill_created = False

        return {
            "ok": True,
            "topic": clean_topic,
            "domain": dom,
            "core_principle": core_principle,
            "causal_links_added": links,
            "new_edges_count": added_count,
            "total_graph_nodes": total_nodes,
            "total_graph_edges": total_edges,
            "counterfactual_check": counterfactual,
            "self_critique_rule": self_critique,
            "cross_domain_analogy": analogy,
            "rag_persisted": rag_persisted,
            "skill_created": skill_created,
        }

    def _traverse_causal_graph(self, query: str, domain: str) -> dict[str, Any]:
        with self._lock:
            g = self._ensure_graph()
            edges = list(g.get("causal_edges") or [])
        q_terms = _tokenize_terms(f"{query} {domain}")

        first_order: list[dict[str, Any]] = []
        for e in edges:
            blob_terms = _tokenize_terms(f"{e.get('cause', '')} {e.get('effect', '')} {e.get('domain', '')}")
            score = len(q_terms & blob_terms) + (1.5 if domain.lower() == str(e.get("domain", "")).lower() else 0.0)
            if score > 0:
                first_order.append((score, e))
        first_order.sort(key=lambda item: item[0], reverse=True)
        selected_1st = [item[1] for item in first_order[:5]]

        # 2nd-order chaining: edges whose cause overlaps 1st-order effects
        second_order: list[str] = []
        third_order: list[str] = []
        eff_terms = set()
        for e1 in selected_1st:
            eff_terms |= _tokenize_terms(str(e1.get("effect") or ""))
        second_edges: list[dict[str, Any]] = []
        for e in edges:
            if e in selected_1st:
                continue
            if eff_terms & _tokenize_terms(str(e.get("cause") or "")):
                second_edges.append(e)
                second_order.append(f"{e['cause']} -> {e['effect']} ({e.get('mechanism', 'cadena 2º orden')})")
        eff2_terms = set()
        for e2 in second_edges[:5]:
            eff2_terms |= _tokenize_terms(str(e2.get("effect") or ""))
        for e in edges:
            if e in selected_1st or e in second_edges:
                continue
            if eff2_terms & _tokenize_terms(str(e.get("cause") or "")):
                third_order.append(f"{e['cause']} -> {e['effect']}")

        return {
            "first_order": [f"{e['cause']} -> {e['effect']}" for e in selected_1st],
            "second_order": second_order[:5],
            "third_order": third_order[:4],
        }

    def reason(
        self,
        *,
        problem_or_question: str,
        domain: str = "general",
        constraints: list[str] | None = None,
        use_cloud_synthesis: bool = True,
    ) -> dict[str, Any]:
        """General reasoning with first-principles breakdown, multi-order causal graph, and human-like context."""
        q = redact_secrets((problem_or_question or "").strip())
        if not q:
            return {"ok": False, "error": "Debes indicar el problema o pregunta a razonar."}
        dom = (domain or "general").strip().lower()
        raw_cons = [constraints] if isinstance(constraints, str) else (constraints if isinstance(constraints, list) else [])
        cons = [redact_secrets(str(c).strip()) for c in raw_cons if str(c).strip()]

        chains = self._traverse_causal_graph(q, dom)
        recalled_lessons: list[str] = []
        if self.learning is not None:
            try:
                rec = self.learning.recall(q, top_k=4)
                recalled_lessons = [str(it.get("content") or "")[:180] for it in rec.get("lessons", [])]
            except Exception:
                pass

        rag_hits: list[str] = []
        if self.retriever is not None:
            try:
                hits = self.retriever.search(q, top_k=4)
                rag_hits = [f"[{h.source_path}] {h.snippet[:160]}" for h in hits]
            except Exception:
                pass

        human_context = {
            "pragmatic_intent": f"Resolver de fondo '{q[:120]}' con criterio práctico, verificable y centrado en impacto humano.",
            "actor_incentives": "Equilibrar velocidad de ejecución, costo real de error y claridad para quienes operan o deciden.",
            "common_sense_guards": cons or [
                "No optimizar métricas locales rompiendo la confiabilidad global.",
                "Separar hipótesis comprobables de suposiciones no verificadas.",
            ],
        }

        first_principles = {
            "objective": q,
            "domain": dom,
            "explicit_constraints": cons,
            "evidence_recalled": (recalled_lessons + rag_hits)[:5],
        }

        first_ord = chains["first_order"] or [f"Acción directa sobre '{q[:60]}' altera la variable principal de resultado."]
        second_ord = chains["second_order"] or ["Ajuste de incentivos, latencia o carga operativa aguas abajo tras el cambio inicial."]
        third_ord = chains["third_order"] or ["Consolidación de hábito/régimen sistémico si se mantiene consistente en el tiempo."]

        thesis = (
            f"Tesis principal ({dom}): Descomponer el problema en impulsores verificables, aplicar "
            + (first_ord[0] if first_ord else q[:90])
            + " y medir resultado real antes de escalar."
        )
        antithesis = [
            "Riesgo de efecto rebote de segundo orden si cambian las condiciones de entorno o liquidez.",
            "Sesgo de sobreajuste a un caso aislado sin validación contrafactual.",
        ]
        counterfactuals = [
            f"Si el supuesto base falla en '{dom}': activar plan alternativo modular y limitar pérdida máxima.",
            "Si el entorno acelera favorablemente: escalar por etapas con verificación intermedia.",
        ]
        decision = (
            f"Decisión recomendada ({dom}): Ejecutar en etapas verificables apoyándose en "
            f"{len(first_ord)} relaciones causales directas y {len(recalled_lessons) + len(rag_hits)} evidencias previas; "
            "monitorear efectos de 2º orden y retroalimentar el modelo tras observar el resultado real."
        )
        confidence_pct = min(92, 62 + len(chains["first_order"]) * 5 + min(3, len(recalled_lessons)) * 4)

        if use_cloud_synthesis and self.router is not None and not getattr(self.router, "offline_only", True):
            try:
                synth_prompt = (
                    f"Problema ({dom}): {q}\nRestricciones: {cons}\n"
                    f"Cadenas causales: {chains}\nEvidencia previa: {(recalled_lessons + rag_hits)[:3]}\n"
                    "Sintetiza en máximo 3 frases en español la mejor decisión práctica considerando efectos de 2º orden y contexto humano."
                )
                cloud = self.router.route_and_generate(
                    synth_prompt,
                    sensitivity=DataSensitivity.WORKSPACE,
                    task_tier="plan",
                    system="Eres el módulo de razonamiento causal profundo de JARVIS v3.0. Responde concreto, humano y accionable.",
                )
                txt = str(cloud.get("text") or "").strip()
                if txt and cloud.get("provider") != "local_offline":
                    decision = txt[:420]
            except Exception:
                pass

        return {
            "ok": True,
            "domain": dom,
            "first_principles": first_principles,
            "causal_chains": {
                "first_order_effects": first_ord,
                "second_order_effects": second_ord,
                "third_order_effects": third_ord,
            },
            "human_and_social_context": human_context,
            "dialectical_synthesis": {
                "thesis": thesis,
                "antithesis_risks": antithesis,
                "counterfactual_scenarios": counterfactuals,
            },
            "recommended_decision": decision,
            "confidence_pct": confidence_pct,
            "epistemic_uncertainties": [
                "Variables externas no observadas en tiempo real.",
                "Cambios bruscos de régimen o comportamiento humano fuera de muestra.",
            ],
        }

    def auto_reflect_mission(self, task: Any) -> dict[str, Any] | None:
        """Lightweight post-mission causal self-reflection hook run asynchronously."""
        try:
            goal = redact_secrets(str(getattr(task, "goal", "") or "").strip())
            status_val = getattr(getattr(task, "status", None), "value", str(getattr(task, "status", "")))
            steps = list(getattr(getattr(task, "plan", None), "steps", None) or [])
            if not goal or not steps:
                return None
            tools_used = [str(getattr(s, "tool_name", "") or "") for s in steps if getattr(s, "tool_name", None)]
            if not tools_used:
                return None
            edge = {
                "cause": f"Estrategia [{', '.join(tools_used[:3])}] ante '{goal[:65]}'",
                "mechanism": "experiencia operativa post-misión",
                "effect": f"Resultado={status_val}: {redact_secrets(str(getattr(task, 'response_text', '') or '')[:95])}",
                "polarity": "positive" if status_val == "succeeded" else "negative",
                "confidence": 0.8 if status_val == "succeeded" else 0.72,
                "domain": "operacion",
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            added, total = self._merge_edges([edge])
            with self._lock:
                g = self._ensure_graph()
                g["epistemic_calibration"]["total_reflections"] = int(
                    g["epistemic_calibration"].get("total_reflections", 0)
                ) + 1
                _atomic_write_json(self.graph_path, g)
            return {"reflected": True, "added": added, "total_edges": total}
        except Exception:
            return None

    @staticmethod
    def _build_directed_maps(edges: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        labels: dict[str, str] = {}
        outgoing: dict[str, list[dict[str, Any]]] = {}
        incoming: dict[str, list[dict[str, Any]]] = {}
        for raw in edges:
            if not isinstance(raw, dict):
                continue
            c_disp = str(raw.get("cause") or "").strip()
            e_disp = str(raw.get("effect") or "").strip()
            if not c_disp or not e_disp:
                continue
            ck = _strip_accents(c_disp).lower()
            ek = _strip_accents(e_disp).lower()
            labels.setdefault(ck, c_disp)
            labels.setdefault(ek, e_disp)
            pol = -1.0 if str(raw.get("polarity") or "positive").lower() == "negative" else 1.0
            conf = max(0.1, min(1.0, _safe_finite_float(raw.get("confidence", 0.78), 0.78)))
            strength = max(0.1, min(2.0, _safe_finite_float(raw.get("strength", 1.0), 1.0)))
            norm_edge = {
                "cause_key": ck,
                "effect_key": ek,
                "cause": c_disp,
                "effect": e_disp,
                "sign": pol,
                "confidence": conf,
                "strength": strength,
                "mechanism": str(raw.get("mechanism") or "relación causal"),
                "domain": str(raw.get("domain") or "general"),
            }
            outgoing.setdefault(ck, []).append(norm_edge)
            incoming.setdefault(ek, []).append(norm_edge)
        return labels, outgoing, incoming

    @staticmethod
    def _collect_ancestors(start_key: str, incoming: dict[str, list[dict[str, Any]]], max_depth: int = 6) -> set[str]:
        visited: set[str] = set()
        frontier: list[tuple[str, int]] = [(start_key, 0)]
        while frontier:
            node, d = frontier.pop(0)
            if d >= max_depth:
                continue
            for edge in incoming.get(node, []):
                par = str(edge["cause_key"])
                if par not in visited and par != start_key:
                    visited.add(par)
                    frontier.append((par, d + 1))
        return visited

    def simulate_causal_intervention(
        self,
        *,
        intervention_node: str,
        intervention_delta: float = 1.0,
        target_node: str = "",
        custom_edges: list[dict[str, Any]] | None = None,
        max_depth: int = 5,
    ) -> dict[str, Any]:
        """Pearl `do(X = delta)` graph surgery: strips backdoor parents of X, identifies confounders, and propagates direct + mediated effects."""
        x_disp = (intervention_node or "").strip()
        if not x_disp:
            return {"ok": False, "error": "Se requiere 'intervention_node'."}
        x_key = _strip_accents(x_disp).lower()
        t_disp = (target_node or "").strip()
        t_key = _strip_accents(t_disp).lower() if t_disp else ""
        if isinstance(intervention_delta, bool):
            return {"ok": False, "error": "El parámetro 'intervention_delta' debe ser numérico finito."}
        try:
            delta = float(intervention_delta)
        except (TypeError, ValueError):
            return {"ok": False, "error": "El parámetro 'intervention_delta' debe ser numérico finito."}
        if not math.isfinite(delta):
            return {"ok": False, "error": "El parámetro 'intervention_delta' debe ser un número finito."}
        depth_lim = max(1, min(8, _safe_int(max_depth, 5)))

        with self._lock:
            stored_edges = list(self._ensure_graph().get("causal_edges") or [])
        extra_edges = [e for e in custom_edges if isinstance(e, dict)] if isinstance(custom_edges, list) else []
        combined_edges = extra_edges + stored_edges
        labels, outgoing, incoming = self._build_directed_maps(combined_edges)
        labels.setdefault(x_key, x_disp)
        if t_key:
            labels.setdefault(t_key, t_disp)

        # 1. Backdoor confounder detection BEFORE `do(X)` cuts incoming edges into X
        anc_x = self._collect_ancestors(x_key, incoming, max_depth=depth_lim)
        confounders: list[dict[str, Any]] = []
        warnings: list[str] = []

        # 2. Graph surgery `do(X)`: propagate strictly forward along outgoing(X) ignoring incoming(X)
        agg_effects: dict[str, dict[str, Any]] = {}
        feedback_loops: list[dict[str, Any]] = []
        target_paths: list[dict[str, Any]] = []
        visits = 0

        def _dfs(cur: str, cur_weight: float, hop: int, path: list[str]) -> None:
            nonlocal visits
            if hop >= depth_lim or visits >= _MAX_CAUSAL_DFS_VISITS:
                return
            for edge in outgoing.get(cur, []):
                if visits >= _MAX_CAUSAL_DFS_VISITS:
                    return
                visits += 1
                nxt = str(edge["effect_key"])
                step_w = cur_weight * float(edge["sign"]) * float(edge["confidence"]) * float(edge["strength"]) * (0.85 ** hop)
                if nxt in path:
                    feedback_loops.append({
                        "cycle": [labels.get(k, k) for k in path] + [labels.get(nxt, nxt)],
                        "net_polarity": "reinforcing" if step_w > 0 else "balancing",
                    })
                    continue
                new_path = path + [nxt]
                bucket = agg_effects.setdefault(
                    nxt,
                    {
                        "node": labels.get(nxt, nxt),
                        "total_effect": 0.0,
                        "direct_effect": 0.0,
                        "indirect_effect": 0.0,
                        "path_count": 0,
                        "sample_paths": [],
                    },
                )
                bucket["total_effect"] += step_w
                if hop == 0:
                    bucket["direct_effect"] += step_w
                else:
                    bucket["indirect_effect"] += step_w
                bucket["path_count"] += 1
                if len(bucket["sample_paths"]) < 4:
                    bucket["sample_paths"].append([labels.get(k, k) for k in new_path])
                if t_key and nxt == t_key:
                    target_paths.append({
                        "path": [labels.get(k, k) for k in new_path],
                        "hops": hop + 1,
                        "effect": round(step_w, 4),
                    })
                _dfs(nxt, step_w, hop + 1, new_path)

        _dfs(x_key, delta, 0, [x_key])

        candidate_targets = [t_key] if t_key else list(agg_effects.keys())[:5]
        seen_conf: set[str] = set()
        for yk in candidate_targets:
            anc_y = self._collect_ancestors(yk, incoming, max_depth=depth_lim)
            shared = sorted(anc_x & anc_y)
            for zk in shared:
                if zk in seen_conf:
                    continue
                seen_conf.add(zk)
                z_lbl = labels.get(zk, zk)
                y_lbl = labels.get(yk, yk)
                confounders.append({"confounder": z_lbl, "affects_intervention": labels.get(x_key, x_disp), "affects_target": y_lbl})
                warnings.append(
                    f"Confusor detectado: '{z_lbl}' influye tanto en '{labels.get(x_key, x_disp)}' como en '{y_lbl}'. "
                    "Correlación observacional != efecto causal puro; bloqueado mediante cirugía do()."
                )

        downstream_sorted = sorted(
            (
                {
                    "node": v["node"],
                    "total_effect": round(v["total_effect"], 4),
                    "direct_effect": round(v["direct_effect"], 4),
                    "indirect_effect": round(v["indirect_effect"], 4),
                    "direction": "increase" if v["total_effect"] >= 0 else "decrease",
                    "path_count": v["path_count"],
                    "sample_paths": v["sample_paths"],
                }
                for v in agg_effects.values()
            ),
            key=lambda item: abs(float(item["total_effect"])),
            reverse=True,
        )

        target_analysis: dict[str, Any] | None = None
        if t_key:
            tb = agg_effects.get(t_key)
            tot = round(tb["total_effect"], 4) if tb else 0.0
            dir_eff = round(tb["direct_effect"], 4) if tb else 0.0
            ind_eff = round(tb["indirect_effect"], 4) if tb else 0.0
            dir_txt = "aumentaría" if tot > 0 else ("disminuiría" if tot < 0 else "no cambiaría directamente")
            target_analysis = {
                "target_node": labels.get(t_key, t_disp),
                "total_causal_effect": tot,
                "direct_effect": dir_eff,
                "indirect_mediated_effect": ind_eff,
                "paths": target_paths,
                "counterfactual_statement": (
                    f"Bajo intervención do({labels.get(x_key, x_disp)}={delta:+.2f}), "
                    f"'{labels.get(t_key, t_disp)}' {dir_txt} en magnitud estimada {tot:+.3f} "
                    f"(directo={dir_eff:+.3f}, mediado={ind_eff:+.3f})."
                ),
            }

        return {
            "ok": True,
            "mode": "do_intervention",
            "intervention": {"node": labels.get(x_key, x_disp), "delta": delta},
            "backdoor_parents_severed": [labels.get(str(e["cause_key"]), str(e["cause"])) for e in incoming.get(x_key, [])],
            "confounders": confounders,
            "correlation_vs_causation_warnings": warnings,
            "feedback_loops": feedback_loops[:8],
            "downstream_effects": downstream_sorted[:12],
            "target_analysis": target_analysis,
        }

    def diagnose_root_causes(
        self,
        *,
        observed_effect: str,
        custom_edges: list[dict[str, Any]] | None = None,
        max_depth: int = 4,
    ) -> dict[str, Any]:
        """Traverses directed causal ancestors backward to rank actionable upstream root causes."""
        y_disp = (observed_effect or "").strip()
        if not y_disp:
            return {"ok": False, "error": "Se requiere 'observed_effect'."}
        y_key = _strip_accents(y_disp).lower()
        depth_lim = max(1, min(8, _safe_int(max_depth, 4)))

        with self._lock:
            stored_edges = list(self._ensure_graph().get("causal_edges") or [])
        extra_edges = [e for e in custom_edges if isinstance(e, dict)] if isinstance(custom_edges, list) else []
        labels, _outgoing, incoming = self._build_directed_maps(extra_edges + stored_edges)
        labels.setdefault(y_key, y_disp)

        scores: dict[str, dict[str, Any]] = {}
        visits = 0

        def _back(cur: str, weight: float, hop: int, path: list[str]) -> None:
            nonlocal visits
            if hop >= depth_lim or visits >= _MAX_CAUSAL_DFS_VISITS:
                return
            for edge in incoming.get(cur, []):
                if visits >= _MAX_CAUSAL_DFS_VISITS:
                    return
                visits += 1
                par = str(edge["cause_key"])
                if par in path:
                    continue
                contrib = weight * float(edge["confidence"]) * float(edge["strength"]) * (0.85 ** hop)
                new_path = [par] + path
                b = scores.setdefault(
                    par,
                    {
                        "root_cause": labels.get(par, par),
                        "attribution_score": 0.0,
                        "min_hops": hop + 1,
                        "max_hops": hop + 1,
                        "is_primary_root": len(incoming.get(par, [])) == 0,
                        "sample_chain": [],
                    },
                )
                b["attribution_score"] += abs(contrib)
                b["min_hops"] = min(b["min_hops"], hop + 1)
                b["max_hops"] = max(b["max_hops"], hop + 1)
                if not b["sample_chain"]:
                    b["sample_chain"] = [labels.get(k, k) for k in new_path]
                _back(par, abs(contrib), hop + 1, new_path)

        _back(y_key, 1.0, 0, [y_key])
        ranked = sorted(
            (
                {**v, "attribution_score": round(float(v["attribution_score"]), 4)}
                for v in scores.values()
            ),
            key=lambda item: (float(item["attribution_score"]), bool(item["is_primary_root"])),
            reverse=True,
        )
        return {
            "ok": True,
            "mode": "root_cause",
            "observed_effect": labels.get(y_key, y_disp),
            "root_causes_count": len(ranked),
            "root_causes": ranked[:10],
        }

    def interdisciplinary_synthesis(
        self,
        *,
        problem: str,
        disciplines: list[str] | None = None,
    ) -> dict[str, Any]:
        """Analyzes a problem across multiple scientific, engineering, economic, biological, cognitive, and governance lenses."""
        prob = (problem or "").strip()
        if not prob:
            return {"ok": False, "error": "Se requiere describir 'problem'."}
        low = _strip_accents(prob).lower()

        selected_keys: list[str] = []
        disc_items = [disciplines] if isinstance(disciplines, str) else (disciplines if isinstance(disciplines, list) else [])
        if disc_items:
            for d in disc_items:
                dn = _strip_accents(str(d)).lower().replace(" ", "_")
                match = next((k for k in _DISCIPLINARY_LENSES if dn in k or k in dn), None)
                if match and match not in selected_keys:
                    selected_keys.append(match)
        if not selected_keys:
            scored: list[tuple[int, str]] = []
            for k, spec in _DISCIPLINARY_LENSES.items():
                hits = sum(1 for kw in spec["keywords"] if _strip_accents(kw) in low)
                scored.append((hits, k))
            scored.sort(key=lambda x: x[0], reverse=True)
            selected_keys = [k for _s, k in scored[:4]]
            for mandatory in ("ingenieria_sistemas", "ciencia_causal", "etica_gobernanza"):
                if mandatory not in selected_keys and len(selected_keys) < 5:
                    selected_keys.append(mandatory)

        perspectives: list[dict[str, str]] = []
        for k in selected_keys:
            spec = _DISCIPLINARY_LENSES[k]
            perspectives.append({
                "discipline_id": k,
                "discipline": spec["title"],
                "mental_model": spec["model"],
                "diagnostic_question": spec["question"],
                "target_metric": spec["metric"],
                "applied_insight": f"Desde {spec['title']} sobre '{prob[:75]}': aplicar {spec['model']}",
            })

        bridges: list[str] = []
        if "ingenieria_sistemas" in selected_keys and "biologia_sistemas" in selected_keys:
            bridges.append("Isomorfismo Ingeniería <-> Biología: backpressure + homeostasis evitan cascadas de saturación.")
        if "ciencia_causal" in selected_keys and "economia_incentivos" in selected_keys:
            bridges.append("Puente Causalidad <-> Economía: validar incentivos mediante intervención do(X) evita confundir correlación con retorno real.")
        if "psicologia_cognitiva" in selected_keys and "etica_gobernanza" in selected_keys:
            bridges.append("Puente Cognición <-> Gobernanza: calibrar confianza visible reduce sesgo de automatización en decisiones R2/R3.")
        if not bridges and len(perspectives) >= 2:
            bridges.append(f"Integración estructural entre {perspectives[0]['discipline']} y {perspectives[1]['discipline']}.")

        return {
            "ok": True,
            "problem": prob,
            "disciplines_applied_count": len(perspectives),
            "perspectives": perspectives,
            "cross_disciplinary_bridges": bridges,
            "integrated_tradeoffs": [
                "Mayor velocidad de ejecución vs. profundidad de verificación causal y márgenes de seguridad.",
                "Autonomía local continua vs. control explícito del propietario en mutaciones sensibles.",
            ],
            "integrated_action_plan": (
                f"Plan integrado en {len(perspectives)} disciplinas para '{prob[:80]}': "
                "1) Aislar causa raíz sin confusores, 2) Ejecutar piloto medible reversible, 3) Monitorear métricas multi-dominio y retroalimentar."
            ),
        }


def register_world_cognition_tools(registry: InMemoryToolRegistry, *, engine: DeepWorldModelEngine) -> None:
    def deep_self_learn_handler(args: dict[str, Any]) -> dict[str, Any]:
        return engine.deep_self_learn(
            topic=str(args.get("topic") or ""),
            experience_or_text=str(args.get("experience_or_text") or args.get("knowledge") or ""),
            domain=str(args.get("domain") or "general"),
            causal_relations=args.get("causal_relations"),
            create_skill=bool(args.get("create_skill", False)),
        )

    def verify_deep_learn(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and int(out.get("total_graph_edges", 0)) >= 1
        return VerificationResult(
            verified=ok,
            strategy="causal_world_model_persisted",
            evidence={
                "domain": (out or {}).get("domain"),
                "total_graph_edges": (out or {}).get("total_graph_edges", 0),
                "rag_persisted": (out or {}).get("rag_persisted", False),
            },
        )

    def deep_reason_handler(args: dict[str, Any]) -> dict[str, Any]:
        return engine.reason(
            problem_or_question=str(args.get("problem_or_question") or args.get("question") or ""),
            domain=str(args.get("domain") or "general"),
            constraints=args.get("constraints"),
            use_cloud_synthesis=bool(args.get("use_cloud_synthesis", True)),
        )

    def verify_deep_reason(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("recommended_decision"))
        return VerificationResult(
            verified=ok,
            strategy="multi_order_causal_reasoning",
            evidence={
                "domain": (out or {}).get("domain"),
                "confidence_pct": (out or {}).get("confidence_pct"),
            },
        )

    registry.register(
        ToolSpec(
            name="deep_self_learn",
            description=(
                "Autoaprendizaje profundo y continuo: extrae principios, relaciones causales de múltiples "
                "órdenes, contrafactuales y analogías hacia el grafo mundial causal, RAG híbrido y skills."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["memory_write", "world_model_update"],
            verification_strategy="causal_world_model_persisted",
            parameters_schema={
                "topic": "string",
                "experience_or_text": "string",
                "domain": "string",
                "causal_relations": "array",
                "create_skill": "boolean",
            },
        ),
        deep_self_learn_handler,
        verify_deep_learn,
    )
    def causal_do_handler(args: dict[str, Any]) -> dict[str, Any]:
        mode = str(args.get("mode") or "do_intervention").strip().lower()
        if mode == "root_cause":
            return engine.diagnose_root_causes(
                observed_effect=str(args.get("observed_effect") or args.get("target_node") or ""),
                custom_edges=args.get("custom_edges"),
                max_depth=_safe_int(args.get("max_depth"), 4),
            )
        raw_delta = args.get("intervention_delta")
        delta_val = 1.0 if raw_delta is None else _safe_finite_float(raw_delta, float("nan"))
        return engine.simulate_causal_intervention(
            intervention_node=str(args.get("intervention_node") or ""),
            intervention_delta=delta_val,
            target_node=str(args.get("target_node") or ""),
            custom_edges=args.get("custom_edges"),
            max_depth=_safe_int(args.get("max_depth"), 5),
        )

    def verify_causal_do(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="pearl_do_calculus_causal_inference",
            evidence={"mode": (out or {}).get("mode") if isinstance(out, dict) else ""},
        )

    def inter_handler(args: dict[str, Any]) -> dict[str, Any]:
        return engine.interdisciplinary_synthesis(
            problem=str(args.get("problem") or ""),
            disciplines=args.get("disciplines"),
        )

    def verify_inter(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and int(out.get("disciplines_applied_count", 0)) >= 1
        return VerificationResult(
            verified=ok,
            strategy="interdisciplinary_multi_lens_synthesis",
            evidence={"disciplines_applied_count": (out or {}).get("disciplines_applied_count", 0) if isinstance(out, dict) else 0},
        )

    registry.register(
        ToolSpec(
            name="deep_reason_world_model",
            description=(
                "Razonamiento general profundo desde primeros principios con cadenas causales (1º/2º/3º orden), "
                "comprensión práctica y humana del contexto, dialéctica tesis/antítesis y escenarios contrafactuales."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="multi_order_causal_reasoning",
            parameters_schema={
                "problem_or_question": "string",
                "domain": "string",
                "constraints": "array",
                "use_cloud_synthesis": "boolean",
            },
        ),
        deep_reason_handler,
        verify_deep_reason,
    )
    registry.register(
        ToolSpec(
            name="causal_do_intervention_and_root_cause",
            description=(
                "Inferencia causal estructural con cirugía do(X), detección de variables confusoras (correlación vs causalidad), "
                "mediadores directos/indirectos, ciclos de retroalimentación y diagnóstico hacia atrás de causas raíz."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="pearl_do_calculus_causal_inference",
            parameters_schema={
                "mode": "string",
                "intervention_node": "string",
                "intervention_delta": "number",
                "target_node": "string",
                "observed_effect": "string",
                "custom_edges": "list",
                "max_depth": "integer",
            },
        ),
        causal_do_handler,
        verify_causal_do,
    )
    registry.register(
        ToolSpec(
            name="interdisciplinary_problem_synthesis",
            description="Cruza hasta 8 disciplinas (ingeniería de sistemas, ciencia causal, economía, psicología, biología, datos, estrategia y gobernanza) detectando puentes e isomorfismos.",
            risk_level=RiskLevel.R0,
            verification_strategy="interdisciplinary_multi_lens_synthesis",
            parameters_schema={"problem": "string", "disciplines": "list"},
        ),
        inter_handler,
        verify_inter,
    )
