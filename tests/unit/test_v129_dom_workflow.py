from __future__ import annotations

import pytest

from jarvis.core.dom_workflow import (
    DomElementRef,
    DomStep,
    DomWorkflowPlan,
    SemanticSelector,
    format_dom_fallback_hint,
    resolve_dom_target,
)


def _sample_login_dom() -> list[DomElementRef]:
    return [
        DomElementRef(
            element_id="email-input",
            role="textbox",
            name="email",
            label="Correo electrónico",
            placeholder="tu@correo.com",
            tag="input",
            test_id="login-email",
        ),
        DomElementRef(
            element_id="password-input",
            role="textbox",
            name="password",
            label="Contraseña",
            placeholder="Ingresa tu contraseña",
            tag="input",
        ),
        DomElementRef(
            element_id="submit-btn",
            role="button",
            name="Iniciar sesión",
            text="Iniciar sesión",
            aria_label="Iniciar sesión en tu cuenta",
            tag="button",
            test_id="login-submit",
        ),
        DomElementRef(
            element_id="cancel-btn",
            role="button",
            name="Cancelar",
            text="Cancelar",
            tag="button",
        ),
        DomElementRef(
            element_id="hidden-submit",
            role="button",
            name="Iniciar sesión",
            text="Iniciar sesión",
            tag="button",
            test_id="login-submit",
            visible=False,
        ),
        DomElementRef(
            element_id="disabled-submit",
            role="button",
            name="Iniciar sesión",
            text="Iniciar sesión",
            tag="button",
            test_id="login-submit",
            enabled=False,
        ),
    ]


class TestResolveDomTarget:
    def test_exact_match_beats_normalized_and_substring(self) -> None:
        elements = [
            DomElementRef(element_id="sub", role="button", text="Enviar formulario ahora"),
            DomElementRef(element_id="norm", role="button", text="enviar  formulario"),
            DomElementRef(element_id="exact", role="button", text="Enviar formulario"),
        ]
        target = resolve_dom_target(elements, SemanticSelector(text="Enviar formulario"))
        assert target is not None
        assert target.element_id == "exact"

    def test_normalized_accent_and_case_insensitive_match(self) -> None:
        target = resolve_dom_target(
            _sample_login_dom(),
            SemanticSelector(label="correo electronico"),
        )
        assert target is not None
        assert target.element_id == "email-input"

    def test_substring_fallback_when_exact_and_normalized_absent(self) -> None:
        target = resolve_dom_target(
            _sample_login_dom(),
            SemanticSelector(aria_label="en tu cuenta"),
        )
        assert target is not None
        assert target.element_id == "submit-btn"

    def test_ignores_hidden_and_disabled_elements(self) -> None:
        elements = [
            DomElementRef(element_id="hidden", role="button", text="Guardar", visible=False),
            DomElementRef(element_id="disabled", role="button", text="Guardar", enabled=False),
        ]
        assert resolve_dom_target(elements, SemanticSelector(role="button", text="Guardar")) is None

        elements.append(DomElementRef(element_id="active", role="button", text="Guardar"))
        target = resolve_dom_target(elements, SemanticSelector(role="button", text="Guardar"))
        assert target is not None
        assert target.element_id == "active"

    def test_returns_none_for_empty_selector(self) -> None:
        assert resolve_dom_target(_sample_login_dom(), SemanticSelector()) is None

    def test_returns_none_when_only_role_matches_but_identity_fails(self) -> None:
        target = resolve_dom_target(
            _sample_login_dom(),
            SemanticSelector(role="button", name="Eliminar cuenta"),
        )
        assert target is None

    def test_deterministic_tie_break_by_element_id(self) -> None:
        elements = [
            DomElementRef(element_id="btn-b", role="button", text="Continuar"),
            DomElementRef(element_id="btn-a", role="button", text="Continuar"),
        ]
        target = resolve_dom_target(elements, SemanticSelector(role="button", text="Continuar"))
        assert target is not None
        assert target.element_id == "btn-a"

    def test_test_id_priority_over_weaker_text_match(self) -> None:
        elements = [
            DomElementRef(element_id="by-text", role="button", text="Confirmar", test_id="other"),
            DomElementRef(element_id="by-testid", role="button", text="OK", test_id="confirm-action"),
        ]
        target = resolve_dom_target(
            elements,
            SemanticSelector(test_id="confirm-action", text="Confirmar"),
        )
        assert target is not None
        assert target.element_id == "by-testid"

    def test_tighter_substring_match_wins_tie(self) -> None:
        elements = [
            DomElementRef(element_id="container", role="region", text="Panel de configuracion avanzada"),
            DomElementRef(element_id="link", role="region", text="Configuración"),
        ]
        target = resolve_dom_target(elements, SemanticSelector(role="region", text="configuracion"))
        assert target is not None
        assert target.element_id == "link"


class TestFallbackHint:
    def test_format_dom_fallback_hint_lists_criteria_in_spanish(self) -> None:
        hint = format_dom_fallback_hint(SemanticSelector(role="button", name="Enviar"))
        assert "No se encontró" in hint
        assert "role='button'" in hint
        assert "name='Enviar'" in hint

    def test_format_dom_fallback_hint_for_empty_selector(self) -> None:
        hint = format_dom_fallback_hint(SemanticSelector())
        assert "vacío" in hint


class TestDomWorkflowPlan:
    def test_multi_step_workflow_succeeds(self) -> None:
        events: list[tuple[str, str, str | None]] = []

        def driver(step: DomStep, target: DomElementRef) -> bool:
            events.append((step.action, target.element_id, step.value))
            return True

        plan = DomWorkflowPlan(
            name="login_flow",
            steps=[
                DomStep(
                    step_id="wait-email",
                    action="wait_for",
                    selector=SemanticSelector(label="Correo electrónico"),
                ),
                DomStep(
                    step_id="fill-email",
                    action="fill",
                    selector=SemanticSelector(placeholder="tu@correo.com"),
                    value="usuario@ejemplo.com",
                ),
                DomStep(
                    step_id="fill-pass",
                    action="fill",
                    selector=SemanticSelector(label="Contraseña"),
                    value="secreto",
                ),
                DomStep(
                    step_id="press-enter",
                    action="press",
                    selector=SemanticSelector(name="password"),
                    value="Enter",
                ),
                DomStep(
                    step_id="select-lang",
                    action="select",
                    selector=SemanticSelector(test_id="lang-select"),
                    value="es",
                ),
                DomStep(
                    step_id="click-submit",
                    action="click",
                    selector=SemanticSelector(role="button", name="Iniciar sesión"),
                ),
                DomStep(
                    step_id="assert-welcome",
                    action="assert_text",
                    selector=SemanticSelector(test_id="welcome-banner"),
                    value="Bienvenido",
                ),
            ],
        )

        dom = _sample_login_dom() + [
            DomElementRef(element_id="lang-select", role="combobox", test_id="lang-select", tag="select"),
            DomElementRef(
                element_id="welcome-banner",
                role="status",
                test_id="welcome-banner",
                text="Bienvenido de nuevo, usuario",
            ),
        ]

        result = plan.execute(dom, driver=driver)
        assert result.ok is True
        assert result.workflow_name == "login_flow"
        assert result.failed_step_id is None
        assert len(result.steps) == 7
        assert result.total_attempts == 7
        assert all(step.ok for step in result.steps)
        assert events[1] == ("fill", "email-input", "usuario@ejemplo.com")
        assert events[5] == ("click", "submit-btn", None)

    def test_retries_until_element_appears_and_driver_succeeds(self) -> None:
        snapshots = [
            [],
            [DomElementRef(element_id="pay-btn", role="button", text="Pagar")],
            [DomElementRef(element_id="pay-btn", role="button", text="Pagar")],
        ]
        snap_idx = 0
        driver_calls = 0

        def next_snapshot() -> list[DomElementRef]:
            nonlocal snap_idx
            current = snapshots[min(snap_idx, len(snapshots) - 1)]
            snap_idx += 1
            return current

        def flaky_driver(step: DomStep, target: DomElementRef) -> bool:
            nonlocal driver_calls
            driver_calls += 1
            if driver_calls == 1:
                raise RuntimeError("stale element reference")
            return True

        plan = DomWorkflowPlan(
            name="retry_flow",
            default_max_retries=2,
            steps=[
                DomStep(
                    step_id="click-pay",
                    action="click",
                    selector=SemanticSelector(role="button", text="Pagar"),
                )
            ],
        )

        result = plan.execute(next_snapshot, driver=flaky_driver)
        assert result.ok is True
        assert result.steps[0].attempts == 3
        assert result.steps[0].target_element_id == "pay-btn"
        assert result.total_attempts == 3

    def test_stops_on_failure_with_fallback_hint(self) -> None:
        plan = DomWorkflowPlan(
            name="missing_target_flow",
            default_max_retries=1,
            steps=[
                DomStep(
                    step_id="missing-step",
                    action="click",
                    selector=SemanticSelector(role="button", text="Inexistente"),
                ),
                DomStep(
                    step_id="never-runs",
                    action="wait_for",
                    selector=SemanticSelector(label="Correo electrónico"),
                ),
            ],
        )

        result = plan.execute(_sample_login_dom(), driver=lambda _s, _t: True)
        assert result.ok is False
        assert result.failed_step_id == "missing-step"
        assert len(result.steps) == 1
        failed = result.steps[0]
        assert failed.ok is False
        assert failed.attempts == 2
        assert failed.target_element_id is None
        assert failed.error == "Target element not found"
        assert failed.fallback_hint is not None
        assert "Inexistente" in failed.fallback_hint

    def test_driver_returning_false_exhausts_retries(self) -> None:
        plan = DomWorkflowPlan(
            name="driver_false_flow",
            steps=[
                DomStep(
                    step_id="click-cancel",
                    action="click",
                    selector=SemanticSelector(text="Cancelar"),
                    max_retries=2,
                )
            ],
        )

        result = plan.execute(_sample_login_dom(), driver=lambda _s, _t: False)
        assert result.ok is False
        assert result.failed_step_id == "click-cancel"
        assert result.steps[0].attempts == 3
        assert result.steps[0].error == "Driver reported failure for action 'click'"

    def test_assert_text_fails_without_driver_when_text_missing(self) -> None:
        plan = DomWorkflowPlan(
            name="assert_flow",
            default_max_retries=0,
            steps=[
                DomStep(
                    step_id="check-banner",
                    action="assert_text",
                    selector=SemanticSelector(role="button", text="Cancelar"),
                    value="Aceptar",
                )
            ],
        )

        result = plan.execute(_sample_login_dom())
        assert result.ok is False
        assert result.steps[0].attempts == 1
        assert "Aceptar" in (result.steps[0].error or "")

    def test_missing_driver_for_mutating_action_fails_cleanly(self) -> None:
        plan = DomWorkflowPlan(
            name="no_driver_flow",
            default_max_retries=0,
            steps=[
                DomStep(
                    step_id="click-submit",
                    action="click",
                    selector=SemanticSelector(test_id="login-submit"),
                )
            ],
        )

        result = plan.execute(_sample_login_dom())
        assert result.ok is False
        assert "No driver callback" in (result.steps[0].error or "")

    def test_step_validation_rejects_invalid_values(self) -> None:
        with pytest.raises(ValueError, match="step_id"):
            DomStep(step_id="  ", action="click", selector=SemanticSelector(text="ok"))
        with pytest.raises(ValueError, match="Unsupported DomAction"):
            DomStep(
                step_id="bad",
                action="hover",  # type: ignore[arg-type]
                selector=SemanticSelector(text="ok"),
            )
        with pytest.raises(ValueError, match="max_retries"):
            DomStep(
                step_id="bad-retry",
                action="click",
                selector=SemanticSelector(text="ok"),
                max_retries=-1,
            )
