"""Resiliencia visual (v148): resolución semántica multi-estrategia con tolerancia a cambios de diseño.

Permite que los flujos continúen aunque cambien el texto visible de un botón,
sus coordenadas en pantalla, su ``test_id`` o la estructura del DOM, manteniendo
rechazo seguro ante ambigüedad o baja confianza.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

__all__ = [
    "UI_ACTION_SYNONYM_GROUPS",
    "SemanticTargetIntent",
    "VisualCandidate",
    "ResilientMatchResult",
    "VisualResilienceResolver",
]

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

UI_ACTION_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"enviar", "mandar", "send", "submit", "publicar", "post"}),
    frozenset({"guardar", "save", "aplicar", "apply"}),
    frozenset({"aceptar", "ok", "confirmar", "continuar", "confirm", "continue", "accept"}),
    frozenset({"cerrar", "close", "salir", "cancelar", "cancel", "exit"}),
    frozenset({"buscar", "search", "filtrar", "filter", "find"}),
    frozenset({"eliminar", "delete", "borrar", "remove", "quitar"}),
    frozenset({"editar", "edit", "modificar", "modify", "renombrar", "rename"}),
    frozenset({"siguiente", "next", "avanzar", "forward"}),
    frozenset({"atras", "volver", "back", "regresar", "anterior", "previous"}),
    frozenset({"iniciar sesion", "login", "entrar", "sign in", "signin", "acceder"}),
)

_ROLE_ALIASES: dict[str, frozenset[str]] = {
    "button": frozenset({"button", "btn", "boton", "submit"}),
    "link": frozenset({"link", "enlace", "a", "anchor"}),
    "textbox": frozenset({"textbox", "input", "field", "campo", "textarea", "searchbox"}),
    "checkbox": frozenset({"checkbox", "check", "toggle", "switch"}),
    "menuitem": frozenset({"menuitem", "menu", "option", "opcion", "tab"}),
}


def _norm(text: str) -> str:
    """Normaliza texto: minúsculas, sin acentos y espacios colapsados."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = _NON_ALNUM_RE.sub(" ", stripped.lower()).strip()
    return cleaned


def _canonical_role(role: str) -> str:
    norm_r = _norm(role)
    if not norm_r:
        return ""
    for canon, aliases in _ROLE_ALIASES.items():
        if norm_r in aliases:
            return canon
    return norm_r


def _roles_compatible(wanted_role: str, candidate_role: str) -> bool:
    want = _canonical_role(wanted_role)
    have = _canonical_role(candidate_role)
    if not want or not have:
        return True
    return want == have


def _expand_synonyms(label: str, extra_synonyms: Sequence[str]) -> set[str]:
    norm_label = _norm(label)
    expanded: set[str] = set()
    for syn in extra_synonyms:
        n_syn = _norm(syn)
        if n_syn:
            expanded.add(n_syn)

    seeds = {norm_label, *expanded}
    seeds.discard("")
    for group in UI_ACTION_SYNONYM_GROUPS:
        if seeds & group:
            expanded.update(group)

    expanded.discard(norm_label)
    return expanded


def _region_matches(region_hint: str, candidate_region: str) -> bool:
    want = _norm(region_hint)
    have = _norm(candidate_region)
    if not want or not have:
        return False
    return want == have or want in have or have in want


def _keyword_hit_ratio(keywords: Sequence[str], haystack: str) -> float:
    norm_keywords = [_norm(k) for k in keywords if _norm(k)]
    if not norm_keywords:
        return 0.0
    norm_hay = _norm(haystack)
    if not norm_hay:
        return 0.0
    hits = sum(1 for kw in norm_keywords if kw in norm_hay)
    return hits / len(norm_keywords)


def _token_match(term: str, text: str) -> bool:
    if not term or not text:
        return False
    if " " in term:
        return f" {term} " in f" {text} "
    return term in text.split()


@dataclass(frozen=True)
class SemanticTargetIntent:
    """Intención semántica del elemento objetivo, independiente de coordenadas."""

    label: str
    role: str = ""
    test_id: str = ""
    synonyms: tuple[str, ...] = ()
    region_hint: str = ""
    context_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class VisualCandidate:
    """Candidato visual o del árbol DOM/UIA detectado en la pantalla actual."""

    candidate_id: str
    label: str = ""
    role: str = ""
    test_id: str = ""
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)
    region: str = ""
    enabled: bool = True
    visible: bool = True
    context_text: str = ""


@dataclass(frozen=True)
class ResilientMatchResult:
    """Resultado estructurado de la resolución visual resiliente."""

    matched: bool
    candidate: Optional[VisualCandidate]
    resolution_strategy: str
    confidence: float
    drift_recovered: bool
    reason_es: str


VlmFallbackFn = Callable[
    [SemanticTargetIntent, Sequence[VisualCandidate]],
    Optional[VisualCandidate],
]


class VisualResilienceResolver:
    """Resuelve objetivos UI mediante cascada semántica resiliente ante cambios visuales."""

    def __init__(
        self,
        *,
        min_confidence: float = 0.55,
        ambiguity_margin: float = 0.08,
    ) -> None:
        self.min_confidence = float(min_confidence)
        self.ambiguity_margin = float(ambiguity_margin)

    def resolve(
        self,
        intent: SemanticTargetIntent,
        candidates: Sequence[VisualCandidate],
        *,
        vlm_fallback_fn: Optional[VlmFallbackFn] = None,
    ) -> ResilientMatchResult:
        """Resuelve ``intent`` sobre ``candidates`` aplicando cascada de fallback."""
        active = [c for c in candidates if c.visible and c.enabled]
        if not active:
            return ResilientMatchResult(
                matched=False,
                candidate=None,
                resolution_strategy="none",
                confidence=0.0,
                drift_recovered=False,
                reason_es="No hay candidatos visibles y habilitados en pantalla.",
            )

        # Nivel 1: coincidencia exacta por test_id o candidate_id
        id_result = self._try_exact_id(intent, active)
        if id_result is not None:
            return id_result

        # Nivel 2: etiqueta semántica normalizada con compatibilidad de rol
        label_result = self._try_semantic_label(intent, active)
        if label_result is not None:
            return label_result

        # Nivel 3: grupo de sinónimos ES/EN + compatibilidad de rol
        synonym_result = self._try_synonym_role(intent, active)
        if synonym_result is not None:
            return synonym_result

        # Nivel 4: rol + palabras clave de contexto / región
        context_result = self._try_context_region(intent, active)
        if context_result is not None:
            return context_result

        # Nivel 5: fallback visual multimodal inyectable (p. ej. rediseño solo-ícono)
        if vlm_fallback_fn is not None:
            picked = vlm_fallback_fn(intent, active)
            if picked is not None and picked.visible and picked.enabled:
                return ResilientMatchResult(
                    matched=True,
                    candidate=picked,
                    resolution_strategy="vlm_visual_fallback",
                    confidence=0.72,
                    drift_recovered=True,
                    reason_es=(
                        f"Resuelto mediante fallback visual VLM tras cambios de diseño "
                        f"({picked.candidate_id})."
                    ),
                )

        return ResilientMatchResult(
            matched=False,
            candidate=None,
            resolution_strategy="none",
            confidence=0.0,
            drift_recovered=False,
            reason_es=(
                f"No se encontró un candidato suficientemente confiable para '{intent.label}'."
            ),
        )

    def _select_winner(
        self,
        scored: list[tuple[float, VisualCandidate, bool]],
        *,
        strategy: str,
        success_reason_fn: Callable[[VisualCandidate, bool], str],
    ) -> Optional[ResilientMatchResult]:
        viable = [item for item in scored if item[0] >= self.min_confidence]
        if not viable:
            return None

        viable.sort(key=lambda item: item[0], reverse=True)
        top_score, top_cand, top_drift = viable[0]

        if len(viable) >= 2:
            second_score = viable[1][0]
            if (top_score - second_score) < self.ambiguity_margin:
                return ResilientMatchResult(
                    matched=False,
                    candidate=None,
                    resolution_strategy="none",
                    confidence=round(top_score, 3),
                    drift_recovered=False,
                    reason_es=(
                        f"Empate ambiguo en '{strategy}' entre "
                        f"'{top_cand.candidate_id}' y '{viable[1][1].candidate_id}'."
                    ),
                )

        return ResilientMatchResult(
            matched=True,
            candidate=top_cand,
            resolution_strategy=strategy,
            confidence=round(min(top_score, 1.0), 3),
            drift_recovered=top_drift,
            reason_es=success_reason_fn(top_cand, top_drift),
        )

    def _try_exact_id(
        self,
        intent: SemanticTargetIntent,
        active: Sequence[VisualCandidate],
    ) -> Optional[ResilientMatchResult]:
        target_id = intent.test_id.strip()
        if not target_id:
            return None

        matches = [
            c for c in active if c.test_id.strip() == target_id or c.candidate_id.strip() == target_id
        ]
        if len(matches) == 1:
            cand = matches[0]
            return ResilientMatchResult(
                matched=True,
                candidate=cand,
                resolution_strategy="exact_id",
                confidence=1.0,
                drift_recovered=False,
                reason_es=f"Coincidencia exacta por identificador '{target_id}'.",
            )
        if len(matches) > 1:
            return ResilientMatchResult(
                matched=False,
                candidate=None,
                resolution_strategy="none",
                confidence=0.5,
                drift_recovered=False,
                reason_es=f"Múltiples candidatos activos comparten el identificador '{target_id}'.",
            )
        return None

    def _try_semantic_label(
        self,
        intent: SemanticTargetIntent,
        active: Sequence[VisualCandidate],
    ) -> Optional[ResilientMatchResult]:
        norm_target = _norm(intent.label)
        if not norm_target:
            return None

        id_missing = bool(intent.test_id.strip())
        scored: list[tuple[float, VisualCandidate, bool]] = []

        for cand in active:
            norm_cand = _norm(cand.label)
            if not norm_cand:
                continue

            role_ok = _roles_compatible(intent.role, cand.role)
            if not role_ok:
                continue

            is_exact = norm_cand == norm_target
            is_sub = False
            if is_exact:
                score = 0.94
            else:
                shorter = min(len(norm_target), len(norm_cand))
                longer = max(len(norm_target), len(norm_cand))
                if (
                    shorter >= 3
                    and (norm_target in norm_cand or norm_cand in norm_target)
                    and (shorter / longer) >= 0.45
                ):
                    is_sub = True
                    score = 0.78 + 0.10 * (shorter / longer)
                else:
                    continue

            if intent.role and _canonical_role(intent.role) == _canonical_role(cand.role):
                score += 0.04
            if _region_matches(intent.region_hint, cand.region):
                score += 0.03
            if intent.context_keywords:
                kw_ratio = _keyword_hit_ratio(
                    intent.context_keywords,
                    f"{cand.context_text} {cand.label} {cand.region}",
                )
                score += 0.04 * kw_ratio

            drift = id_missing or is_sub
            scored.append((min(score, 0.99), cand, drift))

        return self._select_winner(
            scored,
            strategy="semantic_label",
            success_reason_fn=lambda cand, drift: (
                f"Coincidencia semántica con '{cand.label}'"
                + (" (recuperado tras cambio de ID o texto)." if drift else ".")
            ),
        )

    def _try_synonym_role(
        self,
        intent: SemanticTargetIntent,
        active: Sequence[VisualCandidate],
    ) -> Optional[ResilientMatchResult]:
        synonyms = _expand_synonyms(intent.label, intent.synonyms)
        if not synonyms:
            return None

        scored: list[tuple[float, VisualCandidate, bool]] = []
        for cand in active:
            norm_cand = _norm(cand.label)
            if not norm_cand:
                continue
            if not _roles_compatible(intent.role, cand.role):
                continue

            if norm_cand in synonyms:
                score = 0.84
            elif any(_token_match(syn, norm_cand) for syn in synonyms):
                score = 0.74
            else:
                continue

            if intent.role and _canonical_role(intent.role) == _canonical_role(cand.role):
                score += 0.06
            if _region_matches(intent.region_hint, cand.region):
                score += 0.04
            if intent.context_keywords:
                kw_ratio = _keyword_hit_ratio(
                    intent.context_keywords,
                    f"{cand.context_text} {cand.label} {cand.region}",
                )
                score += 0.04 * kw_ratio

            scored.append((min(score, 0.95), cand, True))

        return self._select_winner(
            scored,
            strategy="synonym_role",
            success_reason_fn=lambda cand, _drift: (
                f"Recuperado por sinónimo semántico '{cand.label}' para '{intent.label}'."
            ),
        )

    def _try_context_region(
        self,
        intent: SemanticTargetIntent,
        active: Sequence[VisualCandidate],
    ) -> Optional[ResilientMatchResult]:
        if not intent.region_hint and not intent.context_keywords:
            return None

        scored: list[tuple[float, VisualCandidate, bool]] = []
        for cand in active:
            if not _roles_compatible(intent.role, cand.role):
                continue

            region_hit = _region_matches(intent.region_hint, cand.region)
            kw_ratio = _keyword_hit_ratio(
                intent.context_keywords,
                f"{cand.context_text} {cand.label} {cand.region}",
            )
            if not region_hit and kw_ratio <= 0.0:
                continue

            score = 0.0
            if region_hit:
                score += 0.35
            if kw_ratio > 0.0:
                score += 0.45 * kw_ratio
            if intent.role and _canonical_role(intent.role) == _canonical_role(cand.role):
                score += 0.20

            scored.append((min(score, 0.90), cand, True))

        return self._select_winner(
            scored,
            strategy="context_region",
            success_reason_fn=lambda cand, _drift: (
                f"Recuperado por rol y contexto/región en '{cand.candidate_id}'."
            ),
        )
