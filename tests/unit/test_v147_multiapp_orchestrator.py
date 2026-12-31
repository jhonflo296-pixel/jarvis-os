"""Unit tests for v147 MultiAppOrchestrator and MissionOrchestrator integration."""

from __future__ import annotations

import threading

import pytest

from jarvis.core.multiapp_orchestrator import (
    AppStepSpec,
    MultiAppOrchestrator,
    resolve_multiapp_order,
)
from jarvis.core.orchestrator import MissionOrchestrator


def test_chained_multiapp_workflow_shares_context_and_skips_redundant_focus() -> None:
    switches: list[str] = []

    def _focus(app: str) -> dict[str, object]:
        switches.append(app)
        return {"ok": True}

    steps = [
        AppStepSpec(
            step_id="report",
            app_name="Word",
            action_goal="Escribir resumen final",
            depends_on=("format",),
            output_key="doc_text",
            fn=lambda ctx: f"Informe: {ctx['clean_total']}",
        ),
        AppStepSpec(
            step_id="scrape",
            app_name="Chrome",
            action_goal="Leer cifra de ventas",
            output_key="raw_total",
            fn=lambda _ctx: 1200,
        ),
        AppStepSpec(
            step_id="calc",
            app_name="Excel",
            action_goal="Sumar impuestos",
            depends_on=("scrape",),
            output_key="taxed_total",
            fn=lambda ctx: ctx["raw_total"] * 1.18,
        ),
        AppStepSpec(
            step_id="format",
            app_name="Excel",
            action_goal="Dar formato monetario",
            depends_on=("calc",),
            output_key="clean_total",
            fn=lambda ctx: f"${ctx['taxed_total']:.2f}",
        ),
    ]

    orch = MultiAppOrchestrator(focus_app_fn=_focus)
    res = orch.run(steps)
    assert res.ok is True
    assert res.paused_at_step is None
    assert res.context_snapshot["doc_text"] == "Informe: $1416.00"
    # Consecutive steps inside Excel must NOT trigger a redundant focus switch.
    assert switches == ["Chrome", "Excel", "Word"]
    assert [s["to_app"] for s in res.app_switches] == ["Chrome", "Excel", "Word"]


def test_resolve_multiapp_order_rejects_cycles_duplicates_and_missing_deps() -> None:
    a = AppStepSpec("a", "Chrome", "A", lambda _c: 1, depends_on=("b",))
    b = AppStepSpec("b", "Excel", "B", lambda _c: 2, depends_on=("a",))
    with pytest.raises(ValueError, match="Cycle"):
        resolve_multiapp_order([a, b])

    dup1 = AppStepSpec("x", "Chrome", "X1", lambda _c: 1)
    dup2 = AppStepSpec("x", "Word", "X2", lambda _c: 2)
    with pytest.raises(ValueError, match="Duplicate"):
        resolve_multiapp_order([dup1, dup2])

    miss = AppStepSpec("m", "Word", "M", lambda _c: 1, depends_on=("nope",))
    with pytest.raises(ValueError, match="missing"):
        resolve_multiapp_order([miss])


def test_focus_failure_skips_downstream_dependents() -> None:
    def _focus(app: str) -> dict[str, object]:
        return {"ok": app != "Excel"}

    steps = [
        AppStepSpec("s1", "Chrome", "Leer", lambda _c: "ok"),
        AppStepSpec("s2", "Excel", "Abrir hoja", lambda _c: "fail", depends_on=("s1",)),
        AppStepSpec("s3", "Word", "Redactar", lambda _c: "skip", depends_on=("s2",)),
    ]
    res = MultiAppOrchestrator(focus_app_fn=_focus).run(steps)
    assert res.ok is False
    assert res.steps["s1"].ok is True
    assert res.steps["s2"].ok is False and res.steps["s2"].error == "focus_failed:Excel"
    assert res.steps["s3"].skipped is True and res.steps["s3"].error == "dependency_failed:s2"


def test_irreversible_step_pauses_and_resumes_without_rerunning_prior_steps() -> None:
    ran: list[str] = []
    steps = [
        AppStepSpec("s1", "Chrome", "Copiar datos", lambda _c: ran.append("s1") or "datos-123", output_key="payload"),
        AppStepSpec("s2", "Excel", "Preparar tabla", lambda ctx: ran.append("s2") or f"tabla:{ctx['payload']}", depends_on=("s1",), output_key="table"),
        AppStepSpec("s3", "Gmail", "enviar correo al cliente", lambda ctx: ran.append("s3") or f"enviado:{ctx['table']}", depends_on=("s2",), output_key="sent"),
    ]
    orch = MultiAppOrchestrator(enforce_confirmation_gate=True)

    first = orch.run(steps)
    assert first.ok is True
    assert first.paused_at_step == "s3"
    assert first.confirmation_prompt_es
    assert ran == ["s1", "s2"]

    second = orch.resume(steps, first, approve_paused_step=True)
    assert second.ok is True
    assert second.paused_at_step is None
    assert second.context_snapshot["sent"] == "enviado:tabla:datos-123"
    assert ran == ["s1", "s2", "s3"]


def test_cooperative_cancel_stops_workflow() -> None:
    ev = threading.Event()
    ev.set()
    steps = [AppStepSpec("s1", "Notepad", "Escribir nota", lambda _c: "hola")]
    res = MultiAppOrchestrator().run(steps, cancel_event=ev)
    assert res.cancelled is True
    assert res.ok is False
    assert res.steps == {}


def test_mission_orchestrator_run_multiapp_workflow() -> None:
    orch = object.__new__(MissionOrchestrator)
    steps = [
        AppStepSpec("a", "Browser", "Buscar precio", lambda _c: 50, output_key="price"),
        AppStepSpec("b", "Notepad", "Anotar precio", lambda ctx: f"Precio={ctx['price']}", depends_on=("a",), output_key="note"),
    ]
    res = orch.run_multiapp_workflow(steps, focus_app_fn=lambda _a: {"ok": True})
    assert res.ok is True
    assert res.context_snapshot["note"] == "Precio=50"
