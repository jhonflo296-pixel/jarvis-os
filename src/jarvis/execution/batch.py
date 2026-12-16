from __future__ import annotations

import concurrent.futures
import time
from typing import Any

from jarvis.core.contracts import OperatingMode, RiskLevel, ToolSpec, VerificationResult
from jarvis.execution.executor import SafeToolExecutor
from jarvis.tools.registry import InMemoryToolRegistry


def register_batch_tools(
    registry: InMemoryToolRegistry,
    *,
    executor: SafeToolExecutor,
) -> None:
    """Registers `execute_parallel_batch` so complex multi-action commands run concurrently under R0-R3."""

    def execute_parallel_batch(args: dict[str, Any]) -> dict[str, Any]:
        raw_steps = list(args.get("steps") or [])
        if not raw_steps:
            return {"ok": False, "error": "Se requiere al menos 1 paso en 'steps'."}
        if len(raw_steps) > 8:
            raw_steps = raw_steps[:8]

        def _run_one(idx: int, item: Any) -> dict[str, Any]:
            if not isinstance(item, dict):
                return {
                    "index": idx,
                    "label": f"paso_{idx}",
                    "tool_name": "",
                    "ok": False,
                    "verified": False,
                    "elapsed_ms": 0.0,
                    "error": "Especificación de paso inválida (se esperaba un objeto JSON).",
                }
            tname = str(item.get("tool_name") or "").strip()
            raw_args = item.get("arguments")
            targs = dict(raw_args) if isinstance(raw_args, dict) else {}
            label = str(item.get("label") or tname or f"paso_{idx}")
            if not tname or tname == "execute_parallel_batch":
                return {
                    "index": idx,
                    "label": label,
                    "tool_name": tname,
                    "ok": False,
                    "verified": False,
                    "elapsed_ms": 0.0,
                    "error": "Herramienta inválida o recursión bloqueada.",
                }
            t0 = time.perf_counter()
            try:
                res, pause_status, apr = executor.execute_step(
                    task_id="batch_exec",
                    step_id=f"b{idx}",
                    correlation_id="batch",
                    tool_name=tname,
                    arguments=targs,
                    mode=OperatingMode.OPERATOR,
                )
            except Exception as exc:
                dur = round((time.perf_counter() - t0) * 1000.0, 2)
                return {
                    "index": idx,
                    "label": label,
                    "tool_name": tname,
                    "ok": False,
                    "verified": False,
                    "elapsed_ms": dur,
                    "pause_status": None,
                    "approval_id": None,
                    "output": None,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            dur = round((time.perf_counter() - t0) * 1000.0, 2)
            return {
                "index": idx,
                "label": label,
                "tool_name": tname,
                "ok": bool(res.ok),
                "verified": bool(res.verified),
                "elapsed_ms": dur,
                "pause_status": pause_status.value if pause_status else None,
                "approval_id": apr.approval_id if apr else None,
                "output": res.output,
                "error": res.error.message if res.error else "",
            }

        t_wall0 = time.perf_counter()
        results: list[dict[str, Any]] = []
        if len(raw_steps) == 1:
            results.append(_run_one(1, raw_steps[0]))
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(raw_steps))) as pool:
                futs = [pool.submit(_run_one, idx, item) for idx, item in enumerate(raw_steps, start=1)]
                for f in futs:
                    results.append(f.result())

        wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 2)
        sum_ms = round(sum(float(r.get("elapsed_ms") or 0.0) for r in results), 2)
        ok_count = sum(1 for r in results if r.get("ok"))
        return {
            "ok": ok_count == len(results),
            "total_steps": len(results),
            "succeeded": ok_count,
            "elapsed_ms": wall_ms,
            "sum_step_ms": sum_ms,
            "speedup_factor": round(sum_ms / max(wall_ms, 0.1), 2),
            "results": results,
        }

    def verify_batch(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = isinstance(out, dict) and int(out.get("total_steps", 0)) > 0 and bool(out.get("ok"))
        return VerificationResult(
            verified=ok,
            strategy="parallel_batch_verified",
            evidence={
                "total_steps": (out or {}).get("total_steps"),
                "succeeded": (out or {}).get("succeeded"),
                "speedup_factor": (out or {}).get("speedup_factor"),
            },
        )

    registry.register(
        ToolSpec(
            name="execute_parallel_batch",
            description="Ejecuta en paralelo de 1 a 8 acciones/consultas independientes en un solo turno bajo políticas R0-R3.",
            risk_level=RiskLevel.R1,
            verification_strategy="parallel_batch_verified",
            parameters_schema={"steps": "list"},
        ),
        execute_parallel_batch,
        verify_batch,
    )
