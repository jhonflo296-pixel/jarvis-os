from __future__ import annotations

import math
import os
import tempfile
from pathlib import Path
from typing import Any

from jarvis.core.contracts import OperatingMode, RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".sys_", suffix=".tmp", dir=str(path.parent))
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


def _build_systems_blueprint(goal: str, constraints: list[str]) -> dict[str, Any]:
    low = goal.lower()
    bottlenecks = [
        "Dependencias secuenciales evitables entre ingesta, cálculo y verificación.",
        "Latencia por llamadas externas repetitivas sin caché ni degradación controlada.",
    ]
    if any(k in low for k in ("datos", "dataset", "etl", "pipeline", "millon")):
        bottlenecks.append("Lectura no vectorizada o copia completa en memoria en archivos grandes.")
    if any(k in low for k in ("trading", "riesgo", "mercado", "portafolio")):
        bottlenecks.append("Riesgo de cola pesada y latencia de cotización en cambios de régimen.")

    options = [
        {
            "name": "Arquitectura Paralela Modular con Verificación por Oleadas",
            "complexity": "Media",
            "reliability_score": 94,
            "latency_score": 92,
            "summary": "Desacopla módulos por contrato, ejecuta pasos independientes en paralelo, aplica políticas R0–R3 y persiste trazabilidad.",
        },
        {
            "name": "Pipeline Monolítico Secuencial",
            "complexity": "Baja",
            "reliability_score": 74,
            "latency_score": 55,
            "summary": "Simple inicialmente, pero acumula latencia lineal y fragilidad ante fallos parciales.",
        },
    ]
    failure_modes = [
        "Fallo parcial de red o API externa -> fallback determinista local + circuit breaker.",
        "Desviación de formato en entrada -> validación temprana con rechazo explícito.",
        "Sobrecarga por concurrencia -> límites acotados y locks por recurso.",
    ]
    return {
        "goal": goal,
        "constraints": constraints,
        "bottlenecks_identified": bottlenecks,
        "architecture_options_scored": options,
        "recommended_architecture": options[0]["name"],
        "failure_modes_and_mitigations": failure_modes,
    }


def register_systems_solver_tool(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    executor: Any = None,
    scheduler: Any = None,
    hermes: Any = None,
) -> None:
    def solve_workflow_handler(args: dict[str, Any]) -> dict[str, Any]:
        goal = redact_secrets(str(args.get("goal") or "").strip())
        if not goal:
            return {"ok": False, "error": "Se requiere 'goal' para resolver y automatizar el flujo."}

        raw_cons = args.get("constraints")
        cons_iter = [raw_cons] if isinstance(raw_cons, str) else (raw_cons if isinstance(raw_cons, (list, tuple)) else [])
        constraints = [redact_secrets(str(c).strip()) for c in cons_iter if c is not None and str(c).strip()]
        raw_steps = args.get("pipeline_steps")
        pipeline_steps = list(raw_steps)[:8] if isinstance(raw_steps, list) else []
        schedule_name = redact_secrets(str(args.get("schedule_name") or "").strip())
        interval_min = args.get("schedule_interval_minutes")
        output_raw = str(args.get("output_report_path") or "").strip()
        crystallize_skill = bool(args.get("crystallize_skill", True))

        safe_out = sandbox.validate(output_raw) if output_raw else None
        blueprint = _build_systems_blueprint(goal, constraints)

        step_outcomes: list[dict[str, Any]] = []
        if pipeline_steps and executor is not None:
            for i, step in enumerate(pipeline_steps, start=1):
                if not isinstance(step, dict):
                    continue
                t_name = str(step.get("tool_name") or "").strip()
                raw_targs = step.get("arguments")
                t_args = dict(raw_targs) if isinstance(raw_targs, dict) else {}
                if not t_name or t_name == "solve_and_automate_complex_workflow":
                    continue
                res, pause_status, _apr = executor.execute_step(
                    task_id=f"workflow_pipe_{i}",
                    step_id=f"w{i}",
                    correlation_id="workflow_solver",
                    tool_name=t_name,
                    arguments=t_args,
                    mode=OperatingMode.OPERATOR,
                )
                step_outcomes.append({
                    "step": i,
                    "tool_name": t_name,
                    "ok": bool(res.ok),
                    "verified": bool(res.verified),
                    "pause_status": pause_status.value if pause_status else None,
                    "error": res.error.message if res.error else "",
                })

        scheduled_job_id = None
        if schedule_name and interval_min is not None and scheduler is not None:
            try:
                if not isinstance(interval_min, bool):
                    raw_mins = float(interval_min)
                    if math.isfinite(raw_mins) and raw_mins > 0.0:
                        mins = max(1.0, raw_mins)
                        scheduled_job_id = str(
                            scheduler.schedule_job(
                                name=schedule_name,
                                kind="workflow_automation",
                                delay_seconds=mins * 60.0,
                                interval_seconds=mins * 60.0,
                                payload={"goal": goal, "steps": len(pipeline_steps)},
                            )
                        )
            except Exception:
                scheduled_job_id = None

        skill_created = False
        if crystallize_skill and hermes is not None:
            try:
                sk = hermes.manage_skill(
                    action="create",
                    name=f"workflow-{goal[:32]}",
                    description=f"Solución automatizada de flujo: {goal[:90]}",
                    instructions=(
                        f"1. Arquitectura recomendada: {blueprint['recommended_architecture']}\n"
                        f"2. Cuellos de botella: {', '.join(blueprint['bottlenecks_identified'][:2])}\n"
                        f"3. Pasos ejecutados: {', '.join(s['tool_name'] for s in step_outcomes) or 'diagnóstico arquitectónico'}"
                    ),
                    category="procedimiento",
                    triggers=["automatiza", "flujo", "workflow"],
                )
                skill_created = bool(sk.get("ok"))
            except Exception:
                skill_created = False

        report_path = ""
        if safe_out is not None:
            lines = [
                f"# Solución de Sistemas y Flujo Complejo: {goal}",
                f"\n## Arquitectura Recomendada\n**{blueprint['recommended_architecture']}**",
                "\n## Cuellos de Botella Detectados",
                *[f"- {b}" for b in blueprint["bottlenecks_identified"]],
                "\n## Mitigación de Modos de Fallo",
                *[f"- {m}" for m in blueprint["failure_modes_and_mitigations"]],
            ]
            if step_outcomes:
                lines.append("\n## Pipeline Ejecutado y Verificado")
                for st in step_outcomes:
                    lines.append(f"- Paso {st['step']} (`{st['tool_name']}`): ok={st['ok']} verified={st['verified']}")
            if scheduled_job_id:
                lines.append(f"\n## Automatización Programada\n- Job ID: `{scheduled_job_id}` cada {interval_min} min.")
            _atomic_write_text(safe_out, "\n".join(lines) + "\n")
            report_path = str(safe_out)

        all_steps_ok = all(s["ok"] for s in step_outcomes) if step_outcomes else True
        return {
            "ok": all_steps_ok,
            "blueprint": blueprint,
            "pipeline_executed_count": len(step_outcomes),
            "pipeline_results": step_outcomes,
            "scheduled_job_id": scheduled_job_id,
            "skill_created": skill_created,
            "report_exported_path": report_path,
        }

    def verify_workflow(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and bool(out.get("ok")) and bool(out.get("blueprint"))
        return VerificationResult(
            verified=ok,
            strategy="workflow_solution_and_pipeline_verified",
            evidence={
                "pipeline_executed_count": (out or {}).get("pipeline_executed_count", 0),
                "scheduled_job_id": (out or {}).get("scheduled_job_id"),
                "skill_created": (out or {}).get("skill_created", False),
            },
        )

    registry.register(
        ToolSpec(
            name="solve_and_automate_complex_workflow",
            description=(
                "Resuelve problemas complejos de ingeniería/operación y automatiza flujos de trabajo multi-etapa: "
                "diagnostica cuellos de botella, evalúa arquitecturas, ejecuta cadenas de herramientas verificadas R0–R3, "
                "programa rutinas recurrentes y cristaliza skills."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["workflow_automation", "files", "scheduler_optional"],
            verification_strategy="workflow_solution_and_pipeline_verified",
            parameters_schema={
                "goal": "string",
                "constraints": "array",
                "pipeline_steps": "array",
                "schedule_name": "string",
                "schedule_interval_minutes": "number",
                "output_report_path": "string",
                "crystallize_skill": "boolean",
            },
        ),
        solve_workflow_handler,
        verify_workflow,
    )
