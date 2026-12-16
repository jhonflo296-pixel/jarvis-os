"""Metacognition & Critical Thinking engine: contradiction auditing, confidence calibration, bias & staleness checks."""
from __future__ import annotations

import datetime as dt
import math
import re
import statistics
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.tools.registry import InMemoryToolRegistry

_STOPWORDS = {
    "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "al", "en", "con", "por",
    "para", "que", "se", "su", "es", "son", "fue", "fueron", "hay", "como", "más", "mas", "muy",
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "has", "have",
}
_NEGATIONS = ("no", "nunca", "jamás", "jamas", "sin", "ningún", "ninguna", "falso", "imposible", "not", "never")
_BIAS_MARKERS = (
    "garantizado 100%", "100% seguro", "siempre funciona", "nunca falla", "milagroso",
    "infalible", "sin riesgo", "guaranteed", "zero risk", "always works",
)
_SPECULATIVE_MARKERS = ("quizá", "quiza", "tal vez", "probablemente", "posiblemente", "podría", "creo que", "parece", "maybe", "probably", "might")


def _tokenize_content(text: str) -> set[str]:
    tokens = re.findall(r"[0-9a-záéíóúüñ]+", (text or "").lower())
    return {t for t in tokens if len(t) > 2 and t not in _STOPWORDS}


def _extract_numbers(text: str) -> list[str]:
    return re.findall(r"\b\d+(?:[.,]\d+)?%?", text or "")


def _split_sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", (text or "").strip()) if s.strip()]


def _has_negation(text: str) -> bool:
    tokens = set(re.findall(r"[0-9a-záéíóúüñ]+", (text or "").lower()))
    return any(n in tokens for n in _NEGATIONS)


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if x is not None and str(x).strip()]
    return []


class MetacognitiveVerifier:
    """Verifies candidate answers against evidence, tracks calibrated confidence, and detects stale or biased claims."""

    def audit_response(
        self,
        candidate_text: str,
        evidence_texts: list[str] | None = None,
        *,
        known_facts: list[str] | None = None,
        source_timestamps: dict[str, str] | None = None,
        max_age_days: int = 365,
    ) -> dict[str, Any]:
        cand = (candidate_text or "").strip()
        if not cand:
            return {
                "ok": False,
                "error": "Se requiere 'candidate_text' no vacío para auditar la respuesta.",
            }
        ev_list = _as_str_list(evidence_texts)
        fact_list = _as_str_list(known_facts)
        combined_ev = ev_list + fact_list
        safe_max_age = max(0, _safe_int(max_age_days, 365))

        contradictions: list[dict[str, str]] = []
        verified_facts: list[str] = []
        inferences: list[str] = []
        uncertainties: list[str] = []
        limitations: list[str] = []
        stale_sources: list[dict[str, Any]] = []

        if source_timestamps:
            today = dt.date.today()
            for src_name, iso_str in source_timestamps.items():
                try:
                    parsed = dt.date.fromisoformat(str(iso_str).strip()[:10])
                    age_days = (today - parsed).days
                    if age_days > safe_max_age:
                        stale_sources.append({
                            "source": str(src_name),
                            "date": parsed.isoformat(),
                            "age_days": age_days,
                        })
                except Exception:
                    stale_sources.append({
                        "source": str(src_name),
                        "date": str(iso_str),
                        "reason": "invalid_or_unparseable_date",
                    })

        cand_sentences = _split_sentences(cand)
        ev_tokens_all = set()
        ev_nums_all: set[str] = set()
        for ev in combined_ev:
            ev_tokens_all |= _tokenize_content(ev)
            ev_nums_all |= set(_extract_numbers(ev))

        for sent in cand_sentences:
            s_toks = _tokenize_content(sent)
            s_nums = set(_extract_numbers(sent))
            s_neg = _has_negation(sent)
            s_spec = any(m in sent.lower() for m in _SPECULATIVE_MARKERS)

            best_overlap = 0.0
            sent_contradicted = False
            for ev in combined_ev:
                e_toks = _tokenize_content(ev)
                if not s_toks or not e_toks:
                    continue
                overlap = len(s_toks & e_toks) / max(1, len(s_toks | e_toks))
                shared = s_toks & e_toks
                if overlap > best_overlap:
                    best_overlap = overlap
                e_nums = set(_extract_numbers(ev))
                e_neg = _has_negation(ev)
                if len(shared) >= 1 and s_nums and e_nums and not (s_nums & e_nums):
                    contradictions.append({
                        "type": "numeric_conflict",
                        "candidate": sent,
                        "evidence": ev,
                        "detail": f"Cifras incompatibles ({sorted(s_nums)} vs {sorted(e_nums)})",
                    })
                    sent_contradicted = True
                elif len(shared) >= 2 and s_neg != e_neg:
                    contradictions.append({
                        "type": "polarity_conflict",
                        "candidate": sent,
                        "evidence": ev,
                        "detail": "Afirmación y negación opuestas sobre los mismos conceptos.",
                    })
                    sent_contradicted = True

            ungrounded_nums = [n for n in s_nums if combined_ev and n not in ev_nums_all]
            if sent_contradicted:
                uncertainties.append(sent)
            elif s_spec or (combined_ev and best_overlap < 0.12) or ungrounded_nums:
                inferences.append(sent)
                if ungrounded_nums:
                    uncertainties.append(f"Cifra sin respaldo en evidencia: {ungrounded_nums} en '{sent[:120]}'")
            elif combined_ev and best_overlap >= 0.18:
                verified_facts.append(sent)
            else:
                uncertainties.append(sent)

        # Calibrated confidence score (0.0 - 1.0)
        conf = 0.78 if combined_ev else 0.35
        if not combined_ev:
            limitations.append("Sin evidencia ni hechos verificados adjuntos; respuesta tratada como inferencia no verificada.")
        if contradictions:
            conf -= min(0.55, 0.28 * len(contradictions))
            limitations.append(f"Se detectaron {len(contradictions)} contradicción(es) directa(s) con la evidencia.")
        if stale_sources:
            conf -= min(0.20, 0.08 * len(stale_sources))
            limitations.append(f"Hay {len(stale_sources)} fuente(s) potencialmente desactualizada(s) (> {safe_max_age} días).")
        if inferences and not verified_facts and combined_ev:
            conf -= 0.15
        if any(m in cand.lower() for m in _BIAS_MARKERS):
            conf -= 0.15
            limitations.append("Lenguaje absoluto o sesgado detectado sin respaldo absoluto.")
        conf = round(max(0.05, min(0.98, conf)), 3)

        requires_clarification = conf < 0.45 and (not combined_ev or bool(contradictions))
        clarifying_question = None
        if requires_clarification:
            if contradictions:
                clarifying_question = "Hay contradicción entre las cifras/hechos disponibles; ¿qué fuente o fecha debo tomar como prioritaria?"
            else:
                clarifying_question = "Falta contexto o evidencia verificable para confirmar esto con seguridad; ¿puedes compartir la fuente o parámetro exacto?"

        return {
            "ok": True,
            "confidence": conf,
            "confidence_band": "alta" if conf >= 0.75 else ("media" if conf >= 0.45 else "baja"),
            "contradictions": contradictions,
            "contradiction_count": len(contradictions),
            "verified_facts": verified_facts,
            "inferences": inferences,
            "uncertainties": uncertainties,
            "stale_sources": stale_sources,
            "limitations": limitations,
            "requires_clarification": requires_clarification,
            "clarifying_question": clarifying_question,
        }

    def cross_check_sources(
        self,
        sources: list[dict[str, Any]],
        *,
        max_age_days: int = 365,
    ) -> dict[str, Any]:
        raw_sources = sources if isinstance(sources, list) else []
        cleaned = [s for s in raw_sources if isinstance(s, dict) and str(s.get("claim") or "").strip()]
        safe_max_age = max(0, _safe_int(max_age_days, 365))
        if not cleaned:
            return {
                "ok": False,
                "error": "Se requiere al menos una fuente con 'claim' para contrastar.",
            }

        conflicts: list[dict[str, str]] = []
        bias_warnings: list[dict[str, str]] = []
        stale_sources: list[dict[str, Any]] = []
        today = dt.date.today()

        for i, src in enumerate(cleaned):
            name = str(src.get("source") or f"fuente_{i+1}")
            claim = str(src.get("claim") or "").strip()
            lower_claim = claim.lower()
            matched_bias = [m for m in _BIAS_MARKERS if m in lower_claim]
            if matched_bias:
                bias_warnings.append({"source": name, "markers": ", ".join(matched_bias)})

            raw_date = str(src.get("date") or "").strip()
            if raw_date:
                try:
                    parsed = dt.date.fromisoformat(raw_date[:10])
                    age = (today - parsed).days
                    if age > safe_max_age:
                        stale_sources.append({"source": name, "date": parsed.isoformat(), "age_days": age})
                except Exception:
                    stale_sources.append({"source": name, "date": raw_date, "reason": "unparseable_date"})

            toks_i = _tokenize_content(claim)
            nums_i = set(_extract_numbers(claim))
            neg_i = _has_negation(claim)
            for j in range(i + 1, len(cleaned)):
                other = cleaned[j]
                other_name = str(other.get("source") or f"fuente_{j+1}")
                other_claim = str(other.get("claim") or "").strip()
                shared = toks_i & _tokenize_content(other_claim)
                if len(shared) < 2:
                    continue
                nums_j = set(_extract_numbers(other_claim))
                neg_j = _has_negation(other_claim)
                if len(shared) >= 1 and nums_i and nums_j and not (nums_i & nums_j):
                    conflicts.append({
                        "source_a": name,
                        "source_b": other_name,
                        "type": "numeric_disagreement",
                        "detail": f"{sorted(nums_i)} vs {sorted(nums_j)}",
                    })
                elif len(shared) >= 2 and neg_i != neg_j:
                    conflicts.append({
                        "source_a": name,
                        "source_b": other_name,
                        "type": "polarity_disagreement",
                        "detail": "Una fuente afirma y la otra niega términos compartidos.",
                    })

        consensus = 1.0
        if len(cleaned) == 1:
            consensus = 0.45
        else:
            consensus -= min(0.75, 0.30 * len(conflicts))
            consensus -= min(0.20, 0.10 * len(bias_warnings))
            consensus -= min(0.20, 0.08 * len(stale_sources))
        consensus = round(max(0.05, min(1.0, consensus)), 3)

        verdict = (
            "Consenso sólido entre fuentes"
            if (len(cleaned) >= 2 and not conflicts and consensus >= 0.75)
            else ("Fuentes en conflicto o insuficientes; verificar manualmente" if conflicts or len(cleaned) == 1 else "Consenso parcial con advertencias")
        )
        return {
            "ok": True,
            "sources_checked": len(cleaned),
            "consensus_score": consensus,
            "conflicts": conflicts,
            "bias_warnings": bias_warnings,
            "stale_sources": stale_sources,
            "verdict": verdict,
        }


class ReflexiveMetaReasoner:
    """Integrates logical consistency auditing, statistical evidence scoring, and autonomous reasoned judgment."""

    _DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
        "finanzas": ("mercado", "trading", "btc", "eth", "riesgo", "kelly", "cvar", "inversi", "capital", "portafolio"),
        "arquitectura_software": ("async", "asincron", "asyncio", "python", "thread", "concurren", "latencia", "chat", "api", "ui"),
        "ciencia_datos": ("sigma", "estad", "p-valor", "hipótesis", "hipotesis", "experimento", "muestra", "correlaci", "datos"),
        "estrategia": ("decisi", "estrategia", "prioridad", "plan", "elecci", "opci", "alternativa", "criterio"),
    }

    def __init__(self, *, verifier: MetacognitiveVerifier | None = None) -> None:
        self.verifier = verifier or MetacognitiveVerifier()

    def _infer_domain(self, topic: str, requested_domain: str) -> str:
        clean = (requested_domain or "").strip().lower()
        if clean and clean != "general":
            return clean
        low = (topic or "").lower()
        for dom, kws in self._DOMAIN_KEYWORDS.items():
            if any(kw in low for kw in kws):
                return dom
        return "estrategia" if any(k in low for k in ("opina", "decid", "criterio", "mejor", "conviene")) else "general"

    def _extract_options_from_topic(self, topic: str, explicit_options: list[str] | None) -> list[str]:
        cleaned = [str(opt).strip() for opt in (explicit_options or []) if str(opt).strip()]
        if len(cleaned) >= 2:
            return cleaned[:5]
        raw = (topic or "").strip().rstrip("?.!")
        m_between = re.search(r"\bentre\s+(.+?)\s+(?:o|y)\s+(.+)$", raw, flags=re.IGNORECASE)
        if m_between:
            a, b = m_between.group(1).strip(" ,;"), m_between.group(2).strip(" ,;")
            if a and b and a.lower() != b.lower():
                return [a[:90], b[:90]]
        if cleaned:
            return cleaned
        return [
            "Adoptar postura propositiva con ejecución gradual y control de riesgo",
            "Mantener postura prudente validando supuestos críticos antes de escalar",
            "Descartar la alternativa actual por relación costo-beneficio desfavorable",
        ]

    def _evaluate_statistical_findings(
        self,
        statistical_metrics: dict[str, Any] | list[float] | None,
        evidence_items: list[str],
    ) -> dict[str, Any]:
        sigmas: list[float] = []
        numeric_ratios: list[float] = []
        notes: list[str] = []
        risk_penalty = 0.0

        if isinstance(statistical_metrics, list):
            for x in statistical_metrics:
                fx = _safe_finite_float(x)
                if fx is not None:
                    sigmas.append(abs(fx))
        elif isinstance(statistical_metrics, dict):
            raw_sigmas = statistical_metrics.get("sigma_values")
            if isinstance(raw_sigmas, list):
                for x in raw_sigmas:
                    fx = _safe_finite_float(x)
                    if fx is not None:
                        sigmas.append(abs(fx))
            wr_raw = _safe_finite_float(statistical_metrics.get("win_rate"))
            if wr_raw is not None:
                wr = wr_raw / 100.0 if wr_raw > 1.0 else wr_raw
                numeric_ratios.append(max(0.0, min(1.0, wr)))
                notes.append(f"tasa de acierto observada={round(max(0.0, min(1.0, wr)) * 100, 1)}%")
            pv_raw = _safe_finite_float(statistical_metrics.get("p_value"))
            if pv_raw is not None:
                pv = max(0.0, min(1.0, pv_raw))
                numeric_ratios.append(max(0.0, min(1.0, 1.0 - min(pv * 4.0, 0.95))))
                notes.append(f"p-valor={round(pv, 4)}")
            cvar_raw = _safe_finite_float(statistical_metrics.get("cvar_pct", statistical_metrics.get("cvar")))
            if cvar_raw is not None:
                cv = abs(cvar_raw)
                risk_penalty += min(0.35, cv / 100.0 if cv > 1.0 else cv * 0.5)
                notes.append(f"CVaR={round(cv, 3)}")
            conf_raw = _safe_finite_float(statistical_metrics.get("confidence"))
            if conf_raw is not None:
                cf = conf_raw / 100.0 if conf_raw > 1.0 else conf_raw
                numeric_ratios.append(max(0.0, min(1.0, cf)))
            sample_raw = _safe_finite_float(statistical_metrics.get("sample_size"))
            if sample_raw is not None:
                n_val = max(0, int(sample_raw))
                notes.append(f"muestra n={n_val}")
                if 0 < n_val < 15:
                    risk_penalty += 0.12

        extracted_nums = [n for item in evidence_items for n in _extract_numbers(item)]
        has_stats = bool(sigmas or numeric_ratios or extracted_nums)
        avg_sigma = statistics.mean(sigmas) if sigmas else 0.0
        if sigmas:
            notes.append(f"sigma medio={round(avg_sigma, 2)}")
            sigma_score = min(1.0, avg_sigma / 6.0)
            numeric_ratios.append(sigma_score)
        if not numeric_ratios and extracted_nums:
            numeric_ratios.append(0.62)
            notes.append(f"{len(extracted_nums)} dato(s) numérico(s) en evidencia")

        base_support = statistics.mean(numeric_ratios) if numeric_ratios else 0.42
        support_score = round(max(0.10, min(0.98, base_support - risk_penalty * 0.4)), 3)
        risk_index = round(
            max(
                0.08,
                min(
                    0.95,
                    (1.0 / (1.0 + avg_sigma) if avg_sigma > 0 else (1.0 - support_score) * 0.85) + risk_penalty * 0.5,
                ),
            ),
            3,
        )
        return {
            "has_statistical_data": has_stats,
            "statistical_support_score": support_score,
            "risk_index": risk_index,
            "avg_sigma": round(avg_sigma, 3) if sigmas else None,
            "notes": notes or ["Sin métricas estadísticas explícitas; ponderado por consistencia estructural."],
        }

    def _score_option(
        self,
        option: str,
        *,
        index: int,
        topic: str,
        evidence_blob: str,
        risk_tolerance: str,
        stat_score: float,
        logic_score: float,
    ) -> dict[str, Any]:
        opt_low = option.lower()
        opt_toks = _tokenize_content(option)
        ev_toks = _tokenize_content(evidence_blob)
        overlap = len(opt_toks & ev_toks) / max(1, len(opt_toks)) if opt_toks and ev_toks else 0.0

        score = 0.48 + (0.18 * stat_score) + (0.18 * logic_score) + (0.20 * overlap)
        # Penalize passive deferral unless evidence/logic is weak
        if any(w in opt_low for w in ("descartar", "no hacer", "aplazar indefinidamente", "bloquear")):
            score -= 0.16 if (stat_score >= 0.4 and logic_score >= 0.55) else -0.08
        if any(w in opt_low for w in ("asíncron", "asincron", "asyncio", "no bloqueante", "concurrente", "half-kelly", "cvar")):
            score += 0.12
        if any(w in opt_low for w in ("bloqueante", "sincrono", "sin límite", "todo el capital")):
            score -= 0.15
        if risk_tolerance == "conservative" and any(w in opt_low for w in ("prudente", "gradual", "acotado", "validando")):
            score += 0.09
        elif risk_tolerance == "decisive" and any(w in opt_low for w in ("propositiva", "direct", "inmediat", "activo")):
            score += 0.09
        elif index == 0 and "postura propositiva" in opt_low:
            score += 0.06
        if any(tok in topic.lower() for tok in opt_toks if len(tok) > 4):
            score += 0.05

        return {
            "option": option,
            "score": round(max(0.05, min(0.99, score)), 3),
            "evidence_alignment": round(overlap, 3),
        }

    def evaluate_and_decide(
        self,
        topic_or_question: str,
        *,
        context_notes: list[str] | None = None,
        evidence_items: list[str] | None = None,
        statistical_metrics: dict[str, Any] | list[float] | None = None,
        options: list[str] | None = None,
        domain: str = "general",
        risk_tolerance: str = "balanced",
    ) -> dict[str, Any]:
        topic = (topic_or_question or "").strip() or "Decisión operativa general"
        notes_list = [str(n).strip() for n in (context_notes or []) if str(n).strip()]
        ev_list = [str(e).strip() for e in (evidence_items or []) if str(e).strip()]
        combined_evidence = ev_list + notes_list
        resolved_domain = self._infer_domain(topic, domain)

        stats = self._evaluate_statistical_findings(statistical_metrics, combined_evidence)
        audit = self.verifier.audit_response(
            topic,
            combined_evidence if combined_evidence else [topic],
            known_facts=notes_list,
        )
        cross = (
            self.verifier.cross_check_sources(
                [{"source": f"evidencia_{i + 1}", "claim": item} for i, item in enumerate(combined_evidence[:6])]
            )
            if len(combined_evidence) >= 2
            else {"consensus_score": 0.65 if combined_evidence else 0.55, "conflicts": []}
        )

        contradictions = list(audit.get("contradictions") or []) + list(cross.get("conflicts") or [])
        bias_pen = 0.12 if any(m in topic.lower() for m in _BIAS_MARKERS) else 0.0
        logic_score = round(
            max(
                0.15,
                min(
                    0.98,
                    0.82
                    - min(0.50, 0.22 * len(contradictions))
                    - bias_pen
                    + (0.10 if float(cross.get("consensus_score", 0.55)) >= 0.70 else 0.0),
                ),
            ),
            3,
        )

        candidates = self._extract_options_from_topic(topic, options)
        ev_blob = " ".join(combined_evidence)
        tol = (risk_tolerance or "balanced").strip().lower()
        scored_options = [
            self._score_option(
                opt,
                index=idx,
                topic=topic,
                evidence_blob=ev_blob,
                risk_tolerance=tol,
                stat_score=stats["statistical_support_score"],
                logic_score=logic_score,
            )
            for idx, opt in enumerate(candidates)
        ]
        scored_options.sort(key=lambda item: item["score"], reverse=True)
        chosen = scored_options[0]

        quality = round((logic_score * 0.45) + (stats["statistical_support_score"] * 0.35) + (chosen["score"] * 0.20), 3)
        verdict = (
            "DECISIÓN SÓLIDA Y CONSISTENTE"
            if (logic_score >= 0.70 and stats["statistical_support_score"] >= 0.50)
            else ("POSTURA PRAGMÁTICA CON MONITOREO DE RIESGOS" if logic_score >= 0.55 else "DECISIÓN PROVISIONAL CON RESERVA LÓGICA")
        )

        rationale_points = [
            f"Consistencia lógica evaluada en {int(round(logic_score * 100))}% ({len(contradictions)} conflicto(s) detectado(s)).",
            f"Respaldo estadístico/empírico de {int(round(stats['statistical_support_score'] * 100))}% ({'; '.join(stats['notes'][:2])}).",
        ]
        if combined_evidence:
            rationale_points.append(f"Contexto integrado desde {len(combined_evidence)} referencia(s) verificada(s).")

        tradeoffs = [
            f"Índice de riesgo residual estimado en {stats['risk_index']} (tolerancia='{tol}').",
            "Conviene revisar métricas reales tras ejecutar el primer paso antes de escalar.",
        ]
        if contradictions:
            tradeoffs.insert(0, f"Existen {len(contradictions)} discrepancia(s) entre afirmaciones que acotan la certeza.")

        opinion_statement_es = (
            f"En mi criterio ({resolved_domain}), la mejor decisión ante '{topic[:140]}' es: {chosen['option']}. "
            f"Lo sostengo porque la coherencia lógica alcanza {int(round(logic_score * 100))}% y el respaldo cuantitativo "
            f"{int(round(stats['statistical_support_score'] * 100))}% ({'; '.join(stats['notes'][:2])}). "
            f"Como contrapeso real, {tradeoffs[0].lower()}"
        )

        return {
            "ok": True,
            "topic": topic,
            "domain": resolved_domain,
            "autonomous_stance": True,
            "chosen_position": chosen["option"],
            "verdict": verdict,
            "decision_quality_score": quality,
            "confidence_0_1": round(min(0.96, max(0.35, quality)), 3),
            "logical_consistency": {
                "score": logic_score,
                "contradictions": contradictions[:5],
                "consensus_score": cross.get("consensus_score"),
            },
            "statistical_findings": stats,
            "ranked_options": scored_options,
            "rationale_points": rationale_points,
            "tradeoffs": tradeoffs,
            "stance_summary_es": f"{verdict}: {chosen['option']}",
            "opinion_statement_es": opinion_statement_es,
        }


def register_metacognition_tools(
    registry: InMemoryToolRegistry,
    *,
    retriever: Any = None,
    store: Any = None,
) -> MetacognitiveVerifier:
    verifier = MetacognitiveVerifier()

    def audit_tool(args: dict[str, Any]) -> dict[str, Any]:
        cand = str(args.get("candidate_text") or "").strip()
        ev = _as_str_list(args.get("evidence_texts"))
        facts = _as_str_list(args.get("known_facts"))
        ts_map = args.get("source_timestamps") if isinstance(args.get("source_timestamps"), dict) else None
        max_age = _safe_int(args.get("max_age_days"), 365)
        if not ev and not facts and retriever is not None and cand:
            try:
                hits = (retriever.search(cand[:200], top_k=3) or {}).get("hits") or []
                ev.extend(str(h.get("snippet") or "") for h in hits if h.get("snippet"))
            except Exception:
                pass
        if not facts and store is not None and cand:
            try:
                mems = store.query_memory(cand[:120], limit=3) or []
                facts.extend(str(getattr(m, "content", "") or "") for m in mems if getattr(m, "content", ""))
            except Exception:
                pass
        return verifier.audit_response(
            cand,
            ev,
            known_facts=facts,
            source_timestamps=ts_map,
            max_age_days=max_age,
        )

    def verify_audit(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="metacognitive_audit",
            evidence={"confidence": out.get("confidence") if isinstance(out, dict) else 0},
        )

    registry.register(
        ToolSpec(
            name="metacognitive_audit_response",
            description="Audita una respuesta candidata detectando contradicciones, cifras sin respaldo, sesgos, datos obsoletos y calibrando la confianza.",
            risk_level=RiskLevel.R0,
            verification_strategy="metacognitive_audit",
            parameters_schema={
                "candidate_text": "string",
                "evidence_texts": "list",
                "known_facts": "list",
                "source_timestamps": "object",
                "max_age_days": "integer",
            },
        ),
        audit_tool,
        verify_audit,
    )

    def cross_check_tool(args: dict[str, Any]) -> dict[str, Any]:
        raw_src = args.get("sources")
        return verifier.cross_check_sources(
            list(raw_src) if isinstance(raw_src, list) else [],
            max_age_days=_safe_int(args.get("max_age_days"), 365),
        )

    def verify_cross(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="critical_source_cross_check",
            evidence={"consensus_score": out.get("consensus_score") if isinstance(out, dict) else 0},
        )

    registry.register(
        ToolSpec(
            name="critical_cross_check_sources",
            description="Contrasta múltiples fuentes detectando desacuerdos numéricos o de polaridad, sesgos absolutos y caducidad.",
            risk_level=RiskLevel.R0,
            verification_strategy="critical_source_cross_check",
            parameters_schema={"sources": "list", "max_age_days": "integer"},
        ),
        cross_check_tool,
        verify_cross,
    )

    meta_reasoner = ReflexiveMetaReasoner(verifier=verifier)

    def reflective_decision_tool(args: dict[str, Any]) -> dict[str, Any]:
        topic = str(
            args.get("topic_or_question")
            or args.get("topic")
            or args.get("question")
            or args.get("problem")
            or ""
        ).strip()
        notes = _as_str_list(args.get("context_notes"))
        ev = _as_str_list(args.get("evidence_items") or args.get("evidence_texts"))
        if not ev and retriever is not None and topic:
            try:
                hits = (retriever.search(topic[:200], top_k=3) or {}).get("hits") or []
                ev.extend(str(h.get("snippet") or "") for h in hits if h.get("snippet"))
            except Exception:
                pass
        if not notes and store is not None and topic:
            try:
                mems = store.query_memory(topic[:120], limit=3) or []
                notes.extend(str(getattr(m, "content", "") or "") for m in mems if getattr(m, "content", ""))
            except Exception:
                pass
        out = meta_reasoner.evaluate_and_decide(
            topic,
            context_notes=notes,
            evidence_items=ev,
            statistical_metrics=args.get("statistical_metrics"),
            options=args.get("options") if isinstance(args.get("options"), list) else None,
            domain=str(args.get("domain") or "general"),
            risk_tolerance=str(args.get("risk_tolerance") or "balanced"),
        )
        out["evolved_meta_capability_present"] = (
            registry.get_spec("evolved_capacidad_de_meta_evaluacion_y_razon") is not None
        )
        return out

    def verify_reflective(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("chosen_position"))
        return VerificationResult(
            verified=ok,
            strategy="reflective_meta_evaluation",
            evidence={
                "confidence_0_1": out.get("confidence_0_1") if isinstance(out, dict) else 0,
                "verdict": out.get("verdict") if isinstance(out, dict) else "",
            },
        )

    registry.register(
        ToolSpec(
            name="reflective_meta_evaluate_and_decide",
            description=(
                "Motor unificado de meta-evaluación reflexiva y criterio autónomo: integra consistencia lógica, "
                "hallazgos estadísticos, evidencia en memoria y balance de riesgos para emitir opinión y decisión propia."
            ),
            risk_level=RiskLevel.R0,
            verification_strategy="reflective_meta_evaluation",
            parameters_schema={
                "topic_or_question": "string",
                "context_notes": "list",
                "evidence_items": "list",
                "statistical_metrics": "object",
                "options": "list",
                "domain": "string",
                "risk_tolerance": "string",
            },
        ),
        reflective_decision_tool,
        verify_reflective,
    )
    return verifier
