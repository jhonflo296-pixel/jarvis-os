"""Skydive v132 bridge: origin-scoped session gating for semantic DOM workflows.

Combines ``SessionRegistry`` (``secure_session.py``) with coordinate-free
``resolve_dom_target`` and ``DomWorkflowPlan`` (``dom_workflow.py``), blocking
protected flows when the origin session is missing or expired and surfacing
Spanish fallback hints when a selector does not match.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from jarvis.core.dom_workflow import (
    DomDriverCallback,
    DomElementRef,
    DomSnapshotProvider,
    DomWorkflowPlan,
    DomWorkflowResult,
    SemanticSelector,
    format_dom_fallback_hint,
    resolve_dom_target,
)
from jarvis.core.secure_session import SessionRegistry, normalize_origin

__all__ = [
    "BrowserTargetResolution",
    "BrowserWorkflowOutcome",
    "BrowserWorkflowSession",
]


def _auth_error_es(origin: str, *, expired: bool) -> str:
    if expired:
        return (
            f"La sesión activa para {origin} expiró. "
            "Vuelve a iniciar sesión antes de ejecutar este flujo protegido."
        )
    return (
        f"Se requiere una sesión autenticada activa para {origin} "
        "antes de ejecutar este flujo protegido."
    )


@dataclass(frozen=True)
class BrowserTargetResolution:
    """Result of resolving a semantic DOM selector against an origin session."""

    ok: bool
    origin: str
    authenticated: bool
    target: DomElementRef | None = None
    fallback_hint: str | None = None
    error: str | None = None
    expired: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "origin": self.origin,
            "authenticated": self.authenticated,
            "expired": self.expired,
            "target_element_id": self.target.element_id if self.target is not None else None,
            "fallback_hint": self.fallback_hint,
            "error": self.error,
        }


@dataclass(frozen=True)
class BrowserWorkflowOutcome:
    """Result of running a ``DomWorkflowPlan`` gated by origin session state."""

    ok: bool
    origin: str
    workflow_name: str
    authenticated: bool
    expired: bool = False
    blocked_by_auth: bool = False
    workflow_result: DomWorkflowResult | None = None
    fallback_hint: str | None = None
    error: str | None = None


class BrowserWorkflowSession:
    """Executes coordinate-free DOM lookups/workflows gated by ``SessionRegistry``."""

    def __init__(self, sessions: SessionRegistry | None = None) -> None:
        self.sessions = sessions if sessions is not None else SessionRegistry()

    def _session_status(self, url_or_origin: str, *, now: float | None = None) -> tuple[str, bool, bool]:
        origin = normalize_origin(url_or_origin)
        authenticated = self.sessions.is_authenticated(origin, now=now)
        expired = origin in self.sessions.expired_origins(now=now)
        return origin, authenticated, expired

    def resolve_target(
        self,
        url_or_origin: str,
        elements: Sequence[DomElementRef],
        selector: SemanticSelector,
        *,
        require_auth: bool = True,
        now: float | None = None,
    ) -> BrowserTargetResolution:
        """Resolve *selector* without coordinates after verifying origin auth."""
        origin, authenticated, expired = self._session_status(url_or_origin, now=now)
        if require_auth and not authenticated:
            return BrowserTargetResolution(
                ok=False,
                origin=origin,
                authenticated=False,
                expired=expired,
                error=_auth_error_es(origin, expired=expired),
            )

        target = resolve_dom_target(elements, selector)
        if target is None:
            return BrowserTargetResolution(
                ok=False,
                origin=origin,
                authenticated=authenticated,
                expired=expired,
                fallback_hint=format_dom_fallback_hint(selector),
                error="Target element not found",
            )

        return BrowserTargetResolution(
            ok=True,
            origin=origin,
            authenticated=authenticated,
            expired=expired,
            target=target,
        )

    def execute_workflow(
        self,
        url_or_origin: str,
        plan: DomWorkflowPlan,
        elements: Sequence[DomElementRef] | DomSnapshotProvider,
        driver: DomDriverCallback | None = None,
        *,
        protected: bool = True,
        stop_on_failure: bool = True,
        now: float | None = None,
    ) -> BrowserWorkflowOutcome:
        """Run *plan* on *origin*, blocking protected flows without active auth."""
        origin, authenticated, expired = self._session_status(url_or_origin, now=now)
        if protected and not authenticated:
            return BrowserWorkflowOutcome(
                ok=False,
                origin=origin,
                workflow_name=plan.name,
                authenticated=False,
                expired=expired,
                blocked_by_auth=True,
                error=_auth_error_es(origin, expired=expired),
            )

        wf_result = plan.execute(
            elements,
            driver=driver,
            stop_on_failure=stop_on_failure,
        )
        fallback_hint: str | None = None
        error: str | None = None
        if not wf_result.ok:
            for step_result in wf_result.steps:
                if not step_result.ok:
                    error = step_result.error
                    fallback_hint = step_result.fallback_hint
                    if fallback_hint:
                        break

        return BrowserWorkflowOutcome(
            ok=wf_result.ok,
            origin=origin,
            workflow_name=plan.name,
            authenticated=authenticated,
            expired=expired,
            blocked_by_auth=False,
            workflow_result=wf_result,
            fallback_hint=fallback_hint,
            error=error,
        )
