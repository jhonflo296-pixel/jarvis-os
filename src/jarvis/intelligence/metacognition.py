"""Metacognition & Critical Thinking engine: contradiction auditing, confidence calibration, bias & staleness checks."""
from __future__ import annotations

import datetime as dt
import re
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
        ev_list = [str(e).strip() for e in (evidence_texts or []) if str(e).strip()]
        fact_list = [str(f).strip() for f in (known_facts or []) if str(f).strip()]
        combined_ev = ev_list + fact_list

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
                    if age_days > int(max_age_days):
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
            limitations.append(f"Hay {len(stale_sources)} fuente(s) potencialmente desactualizada(s) (> {max_age_days} días).")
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
        cleaned = [s for s in (sources or []) if isinstance(s, dict) and str(s.get("claim") or "").strip()]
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
                    if age > int(max_age_days):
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


def register_metacognition_tools(
    registry: InMemoryToolRegistry,
    *,
    retriever: Any = None,
    store: Any = None,
) -> MetacognitiveVerifier:
    verifier = MetacognitiveVerifier()

    def audit_tool(args: dict[str, Any]) -> dict[str, Any]:
        cand = str(args.get("candidate_text") or "").strip()
        ev = [str(x) for x in (args.get("evidence_texts") or [])]
        facts = [str(x) for x in (args.get("known_facts") or [])]
        ts_map = args.get("source_timestamps") if isinstance(args.get("source_timestamps"), dict) else None
        max_age = int(args.get("max_age_days") or 365)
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
        return verifier.cross_check_sources(
            list(args.get("sources") or []),
            max_age_days=int(args.get("max_age_days") or 365),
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
    return verifier
