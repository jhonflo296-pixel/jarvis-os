"""Unit tests for v132 semantic DOM + active session wiring."""

from __future__ import annotations

from jarvis.core.dom_workflow import (
    DomElementRef,
    DomStep,
    DomWorkflowPlan,
    SemanticSelector,
    format_dom_fallback_hint,
)
from jarvis.core.secure_session import SessionRegistry
from jarvis.core.skydive_v132_browser import BrowserWorkflowSession
from jarvis.tools.visual_agent import resolve_dom_and_session_v132


def _sample_elements() -> list[DomElementRef]:
    return [
        DomElementRef(
            element_id="email-hidden",
            role="textbox",
            label="Correo electrónico",
            visible=False,
        ),
        DomElementRef(
            element_id="email-input",
            role="textbox",
            label="Correo electrónico",
            placeholder="tu@empresa.com",
            name="email",
        ),
        DomElementRef(
            element_id="submit-btn",
            role="button",
            text="Guardar cambios",
            test_id="save-settings",
        ),
    ]


def test_protected_workflow_blocks_missing_and_expired_sessions() -> None:
    sessions = SessionRegistry()
    browser = BrowserWorkflowSession(sessions=sessions)
    called = False

    def driver(_step: DomStep, _el: DomElementRef) -> bool:
        nonlocal called
        called = True
        return True

    plan = DomWorkflowPlan(
        "update_email",
        [
            DomStep(
                step_id="click_save",
                action="click",
                selector=SemanticSelector(test_id="save-settings"),
            )
        ],
    )

    missing = browser.execute_workflow(
        "https://app.example.com/settings",
        plan,
        _sample_elements(),
        driver=driver,
        protected=True,
        now=100.0,
    )
    assert missing.ok is False
    assert missing.origin == "https://app.example.com"
    assert missing.authenticated is False
    assert missing.expired is False
    assert missing.blocked_by_auth is True
    assert missing.workflow_result is None
    assert "sesión autenticada" in (missing.error or "")
    assert called is False

    sessions.set_session("https://app.example.com", authenticated=True, ttl_s=60.0, now=100.0)
    expired = browser.execute_workflow(
        "https://app.example.com/settings",
        plan,
        _sample_elements(),
        driver=driver,
        protected=True,
        now=200.0,
    )
    assert expired.ok is False
    assert expired.authenticated is False
    assert expired.expired is True
    assert expired.blocked_by_auth is True
    assert expired.workflow_result is None
    assert "expiró" in (expired.error or "")
    assert called is False


def test_protected_workflow_runs_with_active_authenticated_origin() -> None:
    sessions = SessionRegistry()
    sessions.set_session("https://APP.EXAMPLE.COM/login", authenticated=True, ttl_s=300.0, now=100.0)
    browser = BrowserWorkflowSession(sessions=sessions)
    trace: list[tuple[str, str, str | None]] = []

    def driver(step: DomStep, el: DomElementRef) -> bool:
        trace.append((step.action, el.element_id, step.value))
        return True

    plan = DomWorkflowPlan(
        "update_email",
        [
            DomStep(
                step_id="fill_email",
                action="fill",
                selector=SemanticSelector(label="correo electronico", role="textbox"),
                value="usuario@ejemplo.com",
            ),
            DomStep(
                step_id="click_save",
                action="click",
                selector=SemanticSelector(role="button", text="Guardar cambios"),
            ),
        ],
    )

    outcome = browser.execute_workflow(
        "https://app.example.com/account",
        plan,
        _sample_elements(),
        driver=driver,
        protected=True,
        now=150.0,
    )
    assert outcome.ok is True
    assert outcome.origin == "https://app.example.com"
    assert outcome.authenticated is True
    assert outcome.expired is False
    assert outcome.blocked_by_auth is False
    assert outcome.fallback_hint is None
    assert outcome.workflow_result is not None
    assert outcome.workflow_result.ok is True
    assert trace == [
        ("fill", "email-input", "usuario@ejemplo.com"),
        ("click", "submit-btn", None),
    ]


def test_workflow_missing_selector_returns_spanish_fallback_hint() -> None:
    sessions = SessionRegistry()
    sessions.set_session("https://app.example.com", authenticated=True, now=10.0)
    browser = BrowserWorkflowSession(sessions=sessions)
    missing_selector = SemanticSelector(aria_label="Exportar PDF")
    plan = DomWorkflowPlan(
        "export_report",
        [
            DomStep(
                step_id="click_export",
                action="click",
                selector=missing_selector,
                max_retries=0,
            )
        ],
    )

    outcome = browser.execute_workflow(
        "https://app.example.com/reports",
        plan,
        _sample_elements(),
        driver=lambda _step, _el: True,
        now=15.0,
    )
    assert outcome.ok is False
    assert outcome.blocked_by_auth is False
    assert outcome.fallback_hint == format_dom_fallback_hint(missing_selector)
    assert "No se encontró" in (outcome.fallback_hint or "")
    assert "Exportar PDF" in (outcome.fallback_hint or "")


def test_visual_agent_helper_resolve_dom_and_session_v132() -> None:
    sessions = SessionRegistry()
    sessions.set_session("https://portal.example.org", authenticated=True, ttl_s=120.0, now=50.0)

    found = resolve_dom_and_session_v132(
        "https://portal.example.org/dashboard",
        _sample_elements(),
        SemanticSelector(label="Correo electronico"),
        sessions=sessions,
        now=60.0,
    )
    assert found == {
        "ok": True,
        "origin": "https://portal.example.org",
        "authenticated": True,
        "expired": False,
        "target_element_id": "email-input",
        "fallback_hint": None,
        "error": None,
    }

    missing_selector = SemanticSelector(test_id="missing-btn")
    not_found = resolve_dom_and_session_v132(
        "https://portal.example.org/dashboard",
        _sample_elements(),
        missing_selector,
        sessions=sessions,
        now=60.0,
    )
    assert not_found["ok"] is False
    assert not_found["authenticated"] is True
    assert not_found["target_element_id"] is None
    assert not_found["fallback_hint"] == format_dom_fallback_hint(missing_selector)

    expired = resolve_dom_and_session_v132(
        "https://portal.example.org/dashboard",
        _sample_elements(),
        SemanticSelector(label="Correo electronico"),
        sessions=sessions,
        now=200.0,
    )
    assert expired["ok"] is False
    assert expired["authenticated"] is False
    assert expired["expired"] is True
    assert expired["target_element_id"] is None
    assert "expiró" in (expired["error"] or "")

    unprotected = resolve_dom_and_session_v132(
        "https://public.example.org/docs",
        _sample_elements(),
        SemanticSelector(test_id="save-settings"),
        sessions=sessions,
        require_auth=False,
        now=200.0,
    )
    assert unprotected["ok"] is True
    assert unprotected["authenticated"] is False
    assert unprotected["target_element_id"] == "submit-btn"
