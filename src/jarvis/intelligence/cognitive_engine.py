"""Cognitive Reasoning Engine: non-authorized anticipation, Monte Carlo simulation, creative alternatives, cross-domain transfer validation, and tool contract checks."""
from __future__ import annotations

import math
from typing import Any

import numpy as np

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.memory.indexing import fold_accents
from jarvis.tools.registry import InMemoryToolRegistry


def _safe_float(value: Any, default: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if x is not None and str(x).strip()]
    return []

_PYTHON_TYPES: dict[str, type | tuple[type, ...]] = {
    "str": str,
    "string": str,
    "int": int,
    "integer": int,
    "float": (int, float),
    "number": (int, float),
    "bool": bool,
    "boolean": bool,
    "list": list,
    "array": list,
    "dict": dict,
    "object": dict,
}


class CognitiveReasoningEngine:
    """Provides explicit scenario simulation, creative option comparison, knowledge transfer validation, and safe anticipation."""

    def anticipate_needs(
        self,
        context: dict[str, Any],
        *,
        feedback_stats: dict[str, tuple[int, int]] | None = None,
    ) -> dict[str, Any]:
        ctx = context if isinstance(context, dict) else {}
        app = fold_accents(str(ctx.get("active_app") or ""))
        title = fold_accents(str(ctx.get("active_title") or ""))
        goals = fold_accents(" ".join(_as_str_list(ctx.get("recent_goals"))))
        errors = fold_accents(" ".join(_as_str_list(ctx.get("recent_errors"))))
        cpu_pct = max(0.0, min(100.0, _safe_float(ctx.get("cpu_pct"), 0.0)))
        ram_pct = max(0.0, min(100.0, _safe_float(ctx.get("ram_pct"), 0.0)))
        fb = feedback_stats if isinstance(feedback_stats, dict) else {}

        def _calibrated_score(prop_id: str, base_rel: float, base_conf: float) -> tuple[float, float]:
            raw_acc, raw_tot = fb.get(prop_id, (0, 0))
            total = max(0, _safe_int(raw_tot, 0))
            acc = max(0, min(total, _safe_int(raw_acc, 0)))
            if total > 0:
                # Beta-Binomial Bayesian posterior centered at prior 0.5 (alpha=2, beta=2)
                posterior = (acc + 2.0) / (total + 4.0)
                adj_rel = max(0.05, min(0.99, base_rel * (0.65 + 0.70 * posterior)))
                adj_conf = max(0.20, min(0.99, base_conf * 0.6 + posterior * 0.4))
                return round(adj_rel, 3), round(adj_conf, 3)
            return round(max(0.05, min(0.99, base_rel)), 3), round(max(0.20, min(0.99, base_conf)), 3)

        proposals: list[dict[str, Any]] = []
        if cpu_pct >= 85.0 or ram_pct >= 88.0:
            severity = max((cpu_pct - 80.0) / 20.0, (ram_pct - 83.0) / 17.0, 0.2)
            rel, conf = _calibrated_score("prop_resource_relief", min(0.98, 0.80 + 0.18 * severity), 0.92)
            proposals.append({
                "id": "prop_resource_relief",
                "title": "Revisar procesos de alto consumo y activar perfil de baja carga",
                "reason": f"Carga elevada detectada (CPU {cpu_pct:.1f}%, RAM {ram_pct:.1f}%).",
                "priority": "alta",
                "relevance_score": rel,
                "confidence": conf,
                "recommended_tool": "get_hardware_telemetry",
            })
        if errors or any(k in title or k in goals for k in ("traceback", "error", "exception", "fallo")):
            rel, conf = _calibrated_score("prop_error_diagnosis", 0.84, 0.86)
            proposals.append({
                "id": "prop_error_diagnosis",
                "title": "Diagnosticar la causa raíz del fallo reciente y proponer corrección verificable",
                "reason": "Se detectaron señales de error reciente en contexto.",
                "priority": "alta",
                "relevance_score": rel,
                "confidence": conf,
                "recommended_tool": "diagnose_system_errors",
            })
        if any(k in app or k in title or k in goals for k in ("code", "pycharm", "terminal", "powershell", "git", "codigo", "pytest")):
            boost = 0.08 if ("pytest" in goals or "test" in title or "commit" in goals) else 0.0
            rel, conf = _calibrated_score("prop_dev_tests", 0.72 + boost, 0.84)
            proposals.append({
                "id": "prop_dev_tests",
                "title": "Ejecutar verificación rápida de linter/tests antes de confirmar cambios",
                "reason": "Contexto activo de programación detectado.",
                "priority": "media",
                "relevance_score": rel,
                "confidence": conf,
                "recommended_tool": "run_tests_or_check",
            })
        if any(k in app or k in title or k in goals for k in ("chrome", "edge", "firefox", "binance", "trading", "analisis")):
            boost = 0.07 if ("binance" in title or "trading" in title or "trading" in goals) else 0.0
            rel, conf = _calibrated_score("prop_browser_audit", 0.68 + boost, 0.80)
            proposals.append({
                "id": "prop_browser_audit",
                "title": "Contrastar fuentes de la pestaña activa y resumir riesgos en modo solo lectura",
                "reason": "Navegación o análisis web activo.",
                "priority": "media",
                "relevance_score": rel,
                "confidence": conf,
                "recommended_tool": "critical_cross_check_sources",
            })
        if any(k in goals or k in title for k in ("meeting", "meet", "zoom", "reunion", "llamada")):
            rel, conf = _calibrated_score("prop_meeting_notes", 0.74, 0.85)
            proposals.append({
                "id": "prop_meeting_notes",
                "title": "Preparar minuta estructurada y pendientes de la reunión",
                "reason": "Actividad de reunión detectada en contexto.",
                "priority": "media",
                "relevance_score": rel,
                "confidence": conf,
                "recommended_tool": "meeting_notes_prepare",
            })
        if not proposals:
            rel, conf = _calibrated_score("prop_daily_sync", 0.42, 0.70)
            proposals.append({
                "id": "prop_daily_sync",
                "title": "Sincronizar contexto visual y memoria reciente antes de la siguiente tarea",
                "reason": "Sin alertas críticas; preparación preventiva estándar.",
                "priority": "baja",
                "relevance_score": rel,
                "confidence": conf,
                "recommended_tool": "perceive_world",
            })

        proposals.sort(key=lambda p: (float(p.get("relevance_score", 0.0)), float(p.get("confidence", 0.0))), reverse=True)

        # Strictly enforce: anticipation NEVER equals authorization to execute.
        for p in proposals:
            p["kind"] = "proposal_only"
            p["authorized"] = False
            p["auto_execute"] = False
            p["requires_explicit_approval"] = True

        return {
            "ok": True,
            "proposal_count": len(proposals),
            "proposals": proposals,
            "policy_note": "Predicciones de solo propuesta: requieren confirmación explícita antes de ejecutarse.",
        }

    def simulate_scenario(
        self,
        action_name: str,
        baseline_metrics: dict[str, float] | None = None,
        risk_factors: list[dict[str, Any]] | None = None,
        *,
        trials: int = 200,
        seed: int = 42,
    ) -> dict[str, Any]:
        raw_base = baseline_metrics if isinstance(baseline_metrics, dict) and baseline_metrics else {"success_prob": 0.85, "cost": 10.0}
        base: dict[str, float] = {}
        for k, v in raw_base.items():
            fv = _safe_float(v, float("nan"))
            if math.isfinite(fv):
                base[str(k)] = fv
        if not base:
            base = {"success_prob": 0.85, "cost": 10.0}
        base_score = _safe_float(base.get("score"), _safe_float(base.get("success_prob"), 0.85) * 100.0)
        factors = [r for r in (risk_factors if isinstance(risk_factors, list) else []) if isinstance(r, dict)]
        n_trials = max(20, min(2000, _safe_int(trials, 200)))
        rng = np.random.default_rng(max(0, _safe_int(seed, 42)))

        sim_scores = base_score + rng.normal(0.0, 2.5, size=n_trials)
        sim_costs = np.zeros(n_trials, dtype=np.float64)
        triggered_rates: dict[str, float] = {}

        if factors:
            names = [str(f.get("name") or f"risk_{i}") for i, f in enumerate(factors)]
            probs = np.array([max(0.0, min(1.0, _safe_float(f.get("probability", 0.15), 0.15))) for f in factors], dtype=np.float64)
            impacts = np.array([base_score * _safe_float(f.get("impact_pct", -15.0), -15.0) / 100.0 for f in factors], dtype=np.float64)
            cost_deltas = np.array([_safe_float(f.get("cost_delta", 0.0), 0.0) for f in factors], dtype=np.float64)

            hits = rng.random(size=(n_trials, len(factors))) < probs
            sim_scores = sim_scores + np.sum(hits * impacts, axis=1)
            sim_costs = np.sum(hits * cost_deltas, axis=1)
            hit_means = np.mean(hits, axis=0)
            for fname, rate in zip(names, hit_means):
                triggered_rates[fname] = round(float(rate), 3)

        np.clip(sim_scores, 0.0, 120.0, out=sim_scores)
        sim_scores.sort()
        p10 = round(float(sim_scores[int(0.10 * (n_trials - 1))]), 2)
        p50 = round(float(sim_scores[int(0.50 * (n_trials - 1))]), 2)
        p90 = round(float(sim_scores[int(0.90 * (n_trials - 1))]), 2)
        exp_score = round(float(np.mean(sim_scores)), 2)
        exp_cost = round(float(np.mean(sim_costs)), 2)
        spread = round(p90 - p10, 2)
        risk_score = round(max(0.0, min(100.0, (100.0 - p10) * 0.65 + min(40.0, spread * 0.6))), 2)

        if risk_score >= 60.0:
            rec = "Riesgo alto: ejecutar en sandbox aislado con aprobación R2/R3 y plan de reversión."
        elif risk_score >= 30.0:
            rec = "Riesgo moderado: validar precondiciones y respaldar estado antes de ejecutar."
        else:
            rec = "Riesgo bajo: viable con verificación estándar posterior."

        return {
            "ok": True,
            "action": action_name,
            "trials": n_trials,
            "baseline": base,
            "expected_score": exp_score,
            "p10_downside": p10,
            "p50_median": p50,
            "p90_upside": p90,
            "expected_cost_delta": exp_cost,
            "uncertainty_spread": spread,
            "risk_score_0_100": risk_score,
            "risk_triggers": triggered_rates,
            "recommendation": rec,
        }

    def generate_and_compare_alternatives(
        self,
        problem: str,
        constraints: list[str] | None = None,
        *,
        domain: str = "general",
    ) -> dict[str, Any]:
        prob = (problem or "").strip()
        if not prob:
            return {"ok": False, "error": "Se requiere describir el problema."}
        cons = _as_str_list(constraints)
        strict_safety = any(w in " ".join(cons).lower() for w in ("segur", "sin riesgo", "produccion", "producción", "financ", "critico", "crítico"))

        specs = [
            {
                "name": "conservadora",
                "approach": f"Ejecución incremental reversible para '{prob[:80]}' con verificación paso a paso en sandbox.",
                "feasibility": 0.92,
                "utility": 0.74,
                "cost_efficiency": 0.84,
                "risk_control": 0.95,
            },
            {
                "name": "balanceada",
                "approach": f"Arquitectura modular híbrida con ejecución paralela segura, validación de contratos y respaldo local para '{prob[:80]}'.",
                "feasibility": 0.86,
                "utility": 0.89,
                "cost_efficiency": 0.86,
                "risk_control": 0.88,
            },
            {
                "name": "innovadora",
                "approach": f"Prototipo experimental autónomo con síntesis de herramienta dedicada y simulación previa para '{prob[:80]}'.",
                "feasibility": 0.71 if strict_safety else 0.79,
                "utility": 0.94,
                "cost_efficiency": 0.72,
                "risk_control": 0.64 if strict_safety else 0.75,
            },
        ]
        options: list[dict[str, Any]] = []
        for s in specs:
            score = round(
                s["feasibility"] * 0.28 + s["utility"] * 0.30 + s["cost_efficiency"] * 0.17 + s["risk_control"] * (0.35 if strict_safety else 0.25),
                3,
            )
            options.append({**s, "domain": domain, "constraints_checked": cons, "overall_score": score})
        options.sort(key=lambda o: o["overall_score"], reverse=True)
        return {
            "ok": True,
            "problem": prob,
            "domain": domain,
            "alternatives": options,
            "recommended": options[0]["name"],
        }

    def validate_knowledge_transfer(
        self,
        source_domain: str,
        target_domain: str,
        pattern: str,
        target_constraints: list[str] | None = None,
    ) -> dict[str, Any]:
        src = (source_domain or "").strip().lower()
        tgt = (target_domain or "").strip().lower()
        pat = (pattern or "").strip()
        cons = [c.lower() for c in _as_str_list(target_constraints)]

        conflicts: list[str] = []
        adaptations: list[str] = []
        matched: list[str] = []

        if "bucle" in pat.lower() or "cache" in pat.lower() or "caché" in pat.lower() or "retry" in pat.lower() or "reintent" in pat.lower() or "cola" in pat.lower():
            matched.append("Patrón estructural portable (control de flujo/latencia/resiliencia).")

        tgt_readonly = any(k in tgt or k in " ".join(cons) for k in ("solo_lectura", "read_only", "sin_escritura", "auditor"))
        tgt_critical = any(k in tgt or k in " ".join(cons) for k in ("financ", "produccion", "producción", "seguridad", "medic", "legal"))
        pat_mutating = any(k in pat.lower() for k in ("auto_ejecutar", "escritura_directa", "sin_aprobacion", "orden_real", "bypass"))

        if tgt_readonly and pat_mutating:
            conflicts.append("El patrón realiza mutaciones automáticas incompatibles con un dominio objetivo de solo lectura.")
        if tgt_critical and any(k in pat.lower() for k in ("sin_aprobacion", "auto_deploy", "auto_ejecutar", "orden_real")):
            conflicts.append("El patrón omite aprobación humana, inválido en dominio crítico o regulado.")
        if src == tgt:
            matched.append("Mismo dominio base; menor fricción de transferencia.")
        elif not matched:
            adaptations.append(f"Validar invariantes al adaptar de '{source_domain}' hacia '{target_domain}' con prueba piloto aislada.")

        valid = len(conflicts) == 0 and bool(pat)
        validity_score = 0.25 if conflicts else (0.86 if matched else 0.72)
        return {
            "ok": True,
            "source_domain": source_domain,
            "target_domain": target_domain,
            "pattern": pat,
            "transfer_valid": valid,
            "validity_score": round(validity_score, 3),
            "matched_principles": matched,
            "constraint_conflicts": conflicts,
            "adaptations_required": adaptations,
        }

    def validate_tool_contract(
        self,
        tool_name: str,
        input_schema: dict[str, str],
        output_schema: dict[str, str],
        sample_input: dict[str, Any],
        sample_output: dict[str, Any],
        *,
        requested_risk: str = "R2",
    ) -> dict[str, Any]:
        errors: list[str] = []

        def _check(label: str, schema: dict[str, str], sample: dict[str, Any]) -> None:
            if not isinstance(schema, dict) or not schema:
                errors.append(f"{label}: se requiere esquema no vacío.")
                return
            for key, expected_t in schema.items():
                if key not in sample:
                    errors.append(f"{label}: falta campo requerido '{key}'.")
                    continue
                t_norm = str(expected_t).strip().lower()
                py_t = _PYTHON_TYPES.get(t_norm)
                if py_t is None:
                    errors.append(f"{label}: tipo desconocido '{expected_t}' para '{key}'.")
                    continue
                val = sample[key]
                # En Python bool es subclase de int; evitar falso positivo bool como int/float/number
                if t_norm in ("int", "integer", "float", "number") and isinstance(val, bool):
                    errors.append(f"{label}: '{key}' recibió bool cuando esperaba {expected_t}.")
                elif not isinstance(val, py_t):
                    errors.append(f"{label}: '{key}' recibió {type(val).__name__} cuando esperaba {expected_t}.")
                elif t_norm in ("float", "number") and not math.isfinite(float(val)):
                    errors.append(f"{label}: '{key}' recibió un número no finito ({val}).")

        _check("input", input_schema, sample_input if isinstance(sample_input, dict) else {})
        _check("output", output_schema, sample_output if isinstance(sample_output, dict) else {})

        req_norm = str(requested_risk or "R2").strip().upper()
        # Nunca permitir que una herramienta generada nueva baje de R2 automáticamente
        effective_risk = "R3" if req_norm == "R3" else "R2"
        return {
            "ok": len(errors) == 0,
            "tool_name": tool_name,
            "contract_valid": len(errors) == 0,
            "errors": errors,
            "requested_risk_level": req_norm,
            "effective_risk_level": effective_risk,
            "requires_review": True,
        }


def register_cognitive_engine_tools(registry: InMemoryToolRegistry) -> CognitiveReasoningEngine:
    engine = CognitiveReasoningEngine()

    def anticipate_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.anticipate_needs(args)

    def simulate_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.simulate_scenario(
            action_name=str(args.get("action_name") or "accion_propuesta"),
            baseline_metrics=args.get("baseline_metrics") if isinstance(args.get("baseline_metrics"), dict) else None,
            risk_factors=args.get("risk_factors") if isinstance(args.get("risk_factors"), list) else None,
            trials=_safe_int(args.get("trials"), 200),
            seed=_safe_int(args.get("seed"), 42),
        )

    def compare_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.generate_and_compare_alternatives(
            problem=str(args.get("problem") or ""),
            constraints=args.get("constraints"),
            domain=str(args.get("domain") or "general"),
        )

    def transfer_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.validate_knowledge_transfer(
            source_domain=str(args.get("source_domain") or ""),
            target_domain=str(args.get("target_domain") or ""),
            pattern=str(args.get("pattern") or ""),
            target_constraints=args.get("target_constraints"),
        )

    def contract_tool(args: dict[str, Any]) -> dict[str, Any]:
        return engine.validate_tool_contract(
            tool_name=str(args.get("tool_name") or "custom_tool"),
            input_schema=dict(args["input_schema"]) if isinstance(args.get("input_schema"), dict) else {},
            output_schema=dict(args["output_schema"]) if isinstance(args.get("output_schema"), dict) else {},
            sample_input=dict(args["sample_input"]) if isinstance(args.get("sample_input"), dict) else {},
            sample_output=dict(args["sample_output"]) if isinstance(args.get("sample_output"), dict) else {},
            requested_risk=str(args.get("requested_risk") or "R2"),
        )

    def _ok_verifier(label: str):
        def _v(_args: dict[str, Any], out: Any) -> VerificationResult:
            ok = isinstance(out, dict) and bool(out.get("ok"))
            return VerificationResult(
                verified=ok,
                strategy=label,
                evidence={"ok": ok},
            )
        return _v

    registry.register(
        ToolSpec(
            name="anticipate_next_actions",
            description="Propone acciones útiles anticipadas según contexto actual, siempre marcadas sin autorización de ejecución automática.",
            risk_level=RiskLevel.R0,
            verification_strategy="anticipation_proposals_only",
            parameters_schema={"active_app": "string", "active_title": "string", "recent_goals": "list", "cpu_pct": "number", "ram_pct": "number"},
        ),
        anticipate_tool,
        _ok_verifier("anticipation_proposals_only"),
    )
    registry.register(
        ToolSpec(
            name="simulate_action_scenario",
            description="Ejecuta simulación Monte Carlo aislada para estimar consecuencias, p10/p50/p90, costo esperado, riesgo e incertidumbre.",
            risk_level=RiskLevel.R0,
            verification_strategy="monte_carlo_scenario_simulation",
            parameters_schema={"action_name": "string", "baseline_metrics": "object", "risk_factors": "list", "trials": "integer", "seed": "integer"},
        ),
        simulate_tool,
        _ok_verifier("monte_carlo_scenario_simulation"),
    )
    registry.register(
        ToolSpec(
            name="compare_creative_alternatives",
            description="Genera 3 soluciones alternativas (conservadora, balanceada e innovadora) y las compara objetivamente.",
            risk_level=RiskLevel.R0,
            verification_strategy="creative_alternatives_ranked",
            parameters_schema={"problem": "string", "constraints": "list", "domain": "string"},
        ),
        compare_tool,
        _ok_verifier("creative_alternatives_ranked"),
    )
    registry.register(
        ToolSpec(
            name="validate_knowledge_transfer",
            description="Evalúa si un patrón o habilidad de una disciplina es válido al transferirse a un dominio objetivo.",
            risk_level=RiskLevel.R0,
            verification_strategy="cross_domain_transfer_validation",
            parameters_schema={"source_domain": "string", "target_domain": "string", "pattern": "string", "target_constraints": "list"},
        ),
        transfer_tool,
        _ok_verifier("cross_domain_transfer_validation"),
    )
    registry.register(
        ToolSpec(
            name="validate_tool_io_contract",
            description="Valida contratos estrictos de entrada/salida para herramientas generadas e impone nivel mínimo R2.",
            risk_level=RiskLevel.R0,
            verification_strategy="tool_io_contract_validation",
            parameters_schema={"tool_name": "string", "input_schema": "object", "output_schema": "object", "sample_input": "object", "sample_output": "object", "requested_risk": "string"},
        ),
        contract_tool,
        _ok_verifier("tool_io_contract_validation"),
    )
    return engine
