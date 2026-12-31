"""Pruebas unitarias para v148: Resiliencia visual semántica."""

from __future__ import annotations

from jarvis.core.visual_resilience import (
    SemanticTargetIntent,
    VisualCandidate,
    VisualResilienceResolver,
)


def test_exact_id_match_has_full_confidence_without_drift() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Enviar", role="button", test_id="btn-send")
    candidates = [
        VisualCandidate(
            candidate_id="c1",
            label="Enviar",
            role="button",
            test_id="btn-send",
            bbox=(100, 200, 180, 240),
        ),
        VisualCandidate(
            candidate_id="c2",
            label="Cancelar",
            role="button",
            test_id="btn-cancel",
            bbox=(200, 200, 280, 240),
        ),
    ]

    result = resolver.resolve(intent, candidates)

    assert result.matched is True
    assert result.candidate is not None
    assert result.candidate.candidate_id == "c1"
    assert result.resolution_strategy == "exact_id"
    assert result.confidence == 1.0
    assert result.drift_recovered is False


def test_renamed_button_resolves_via_synonym_role() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Enviar", role="button", test_id="old-send-btn")

    for new_label in ("Send", "Publicar"):
        candidates = [
            VisualCandidate(
                candidate_id="btn-new",
                label=new_label,
                role="button",
                test_id="redesigned-primary-action",
                bbox=(920, 740, 1020, 780),
            ),
            VisualCandidate(
                candidate_id="btn-other",
                label="Borrador",
                role="button",
                test_id="btn-draft",
                bbox=(800, 740, 900, 780),
            ),
        ]

        result = resolver.resolve(intent, candidates)

        assert result.matched is True
        assert result.candidate is not None
        assert result.candidate.candidate_id == "btn-new"
        assert result.resolution_strategy == "synonym_role"
        assert result.drift_recovered is True


def test_moved_button_resolves_without_coordinate_dependence() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Guardar cambios", role="button")
    candidates = [
        VisualCandidate(
            candidate_id="moved-save",
            label="Guardar cambios",
            role="button",
            bbox=(1680, 32, 1840, 76),
            region="header",
        ),
    ]

    result = resolver.resolve(intent, candidates)

    assert result.matched is True
    assert result.candidate is not None
    assert result.candidate.candidate_id == "moved-save"
    assert result.candidate.bbox == (1680, 32, 1840, 76)
    assert result.resolution_strategy == "semantic_label"


def test_removed_or_changed_test_id_recovers_via_semantic_label() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Buscar", role="button", test_id="legacy-search-id")
    candidates = [
        VisualCandidate(
            candidate_id="dom-42",
            label="Buscar",
            role="button",
            test_id="search-v2-primary",
            bbox=(450, 90, 520, 128),
        ),
    ]

    result = resolver.resolve(intent, candidates)

    assert result.matched is True
    assert result.candidate is not None
    assert result.candidate.candidate_id == "dom-42"
    assert result.resolution_strategy == "semantic_label"
    assert result.drift_recovered is True


def test_hidden_and_disabled_decoys_are_ignored() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Enviar", role="button", test_id="btn-send")
    candidates = [
        VisualCandidate(
            candidate_id="decoy-hidden",
            label="Enviar",
            role="button",
            test_id="btn-send",
            visible=False,
            enabled=True,
        ),
        VisualCandidate(
            candidate_id="decoy-disabled",
            label="Enviar",
            role="button",
            test_id="btn-send",
            visible=True,
            enabled=False,
        ),
        VisualCandidate(
            candidate_id="real-active",
            label="Publicar",
            role="button",
            test_id="btn-publish-live",
            visible=True,
            enabled=True,
        ),
    ]

    result = resolver.resolve(intent, candidates)

    assert result.matched is True
    assert result.candidate is not None
    assert result.candidate.candidate_id == "real-active"
    assert result.resolution_strategy == "synonym_role"
    assert result.drift_recovered is True


def test_context_region_recovers_when_button_text_changes_completely() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(
        label="Confirmar pedido",
        role="button",
        region_hint="checkout-footer",
        context_keywords=("pago", "total"),
    )
    candidates = [
        VisualCandidate(
            candidate_id="btn-top",
            label="Ayuda",
            role="button",
            region="header",
            context_text="soporte cliente",
        ),
        VisualCandidate(
            candidate_id="btn-pay",
            label="→",
            role="button",
            region="checkout-footer",
            context_text="Resumen de pago total USD 49",
        ),
    ]

    result = resolver.resolve(intent, candidates)

    assert result.matched is True
    assert result.candidate is not None
    assert result.candidate.candidate_id == "btn-pay"
    assert result.resolution_strategy == "context_region"
    assert result.drift_recovered is True


def test_icon_only_redesign_invokes_vlm_visual_fallback() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Enviar", role="button", test_id="missing-id")
    icon_btn = VisualCandidate(
        candidate_id="icon-paper-plane",
        label="",
        role="button",
        bbox=(1120, 680, 1160, 720),
    )
    candidates = [
        VisualCandidate(candidate_id="icon-emoji", label="", role="button"),
        icon_btn,
    ]
    called = {"count": 0}

    def fake_vlm(
        received_intent: SemanticTargetIntent,
        active_candidates: list[VisualCandidate] | tuple[VisualCandidate, ...],
    ) -> VisualCandidate | None:
        called["count"] += 1
        assert received_intent == intent
        assert len(active_candidates) == 2
        return icon_btn

    result = resolver.resolve(intent, candidates, vlm_fallback_fn=fake_vlm)

    assert called["count"] == 1
    assert result.matched is True
    assert result.candidate is not None
    assert result.candidate.candidate_id == "icon-paper-plane"
    assert result.resolution_strategy == "vlm_visual_fallback"
    assert result.drift_recovered is True


def test_low_confidence_and_ambiguity_reject_safely() -> None:
    resolver = VisualResilienceResolver()
    intent = SemanticTargetIntent(label="Enviar", role="button")

    # Sin candidatos relacionados
    unrelated = [
        VisualCandidate(candidate_id="u1", label="Configuración", role="button"),
        VisualCandidate(candidate_id="u2", label="Perfil", role="link"),
    ]
    res_unrelated = resolver.resolve(intent, unrelated)
    assert res_unrelated.matched is False
    assert res_unrelated.candidate is None
    assert res_unrelated.resolution_strategy == "none"

    # Empate ambiguo entre dos sinónimos equivalentes
    ambiguous = [
        VisualCandidate(candidate_id="a1", label="Send", role="button"),
        VisualCandidate(candidate_id="a2", label="Submit", role="button"),
    ]
    res_ambiguous = resolver.resolve(intent, ambiguous)
    assert res_ambiguous.matched is False
    assert res_ambiguous.candidate is None
    assert res_ambiguous.resolution_strategy == "none"
    assert "ambiguo" in res_ambiguous.reason_es.lower()
