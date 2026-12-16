from __future__ import annotations

import hashlib
import math
import os
import tempfile
from pathlib import Path
from typing import Any

from jarvis.core.contracts import RiskLevel, ToolSpec, VerificationResult
from jarvis.observability.logging import redact_secrets
from jarvis.security.sandbox import PathSandbox
from jarvis.tools.registry import InMemoryToolRegistry


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".exp_", suffix=".tmp", dir=str(path.parent))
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


def _clean_finite_series(values: Any) -> list[float] | None:
    if not isinstance(values, (list, tuple)):
        return None
    out: list[float] = []
    for v in values:
        if isinstance(v, bool) or v is None:
            return None
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fv):
            return None
        out.append(fv)
    return out


def execute_10_step_scientific_cycle(
    *,
    problem: str,
    null_hypothesis: str = "",
    alt_hypothesis: str = "",
    control_values: list[float] | None = None,
    treatment_values: list[float] | None = None,
    n_samples: int = 80,
    effect_size_sim: float = 0.6,
    seed: int = 42,
    alpha: float = 0.05,
    prior_literature: list[str] | None = None,
) -> dict[str, Any]:
    """
    Reproducible 10-step scientific methodology engine using vectorized NumPy:
    1) Problem  2) Prior Knowledge  3) Hypotheses (H0/H1)  4) Experimental Design
    5) Authorized Simulation / Observation  6) Data Summary  7) Welch t + Permutation p + Cohen's d + Bootstrap 95% CI
    8) Bias & Error Identification  9) Decision & Reformulation  10) Reproducible Documented Output
    """
    import numpy as np

    prob_clean = redact_secrets((problem or "").strip())
    if not prob_clean:
        return {"ok": False, "error": "Se requiere 'problem' para iniciar el método científico."}

    try:
        alpha_f = float(alpha)
        eff_f = float(effect_size_sim)
        seed_i = int(seed)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Parámetros numéricos inválidos (`alpha`, `effect_size_sim` o `seed`)."}
    if not math.isfinite(alpha_f) or alpha_f <= 0.0 or alpha_f >= 1.0:
        return {"ok": False, "error": "El nivel de significancia `alpha` debe ser finito y estar entre 0 y 1."}
    if not math.isfinite(eff_f):
        return {"ok": False, "error": "El parámetro `effect_size_sim` debe ser un número finito."}

    h0 = redact_secrets(null_hypothesis.strip()) or f"H0: No existe diferencia significativa respecto a '{prob_clean[:80]}'."
    h1 = redact_secrets(alt_hypothesis.strip()) or f"H1: El tratamiento/hipótesis alternativa produce un cambio medible en '{prob_clean[:80]}'."
    rng = np.random.default_rng(max(0, seed_i))

    if control_values is not None or treatment_values is not None:
        clean_ctrl = _clean_finite_series(control_values)
        clean_trt = _clean_finite_series(treatment_values)
        if clean_ctrl is None or clean_trt is None or len(clean_ctrl) < 4 or len(clean_trt) < 4:
            return {
                "ok": False,
                "error": "Los grupos empíricos `control_values` y `treatment_values` deben incluir al menos 4 valores numéricos finitos cada uno.",
            }
        ctrl = np.asarray(clean_ctrl, dtype=np.float64)
        trt = np.asarray(clean_trt, dtype=np.float64)
        exp_mode = "observed_empirical_data"
    else:
        try:
            n_s = max(12, min(5000, int(n_samples)))
        except (TypeError, ValueError):
            n_s = 80
        ctrl = rng.normal(loc=0.0, scale=1.0, size=n_s)
        trt = rng.normal(loc=eff_f, scale=1.0, size=n_s)
        exp_mode = "monte_carlo_controlled_simulation"

    m_c, s_c = float(np.mean(ctrl)), float(np.std(ctrl, ddof=1))
    m_t, s_t = float(np.mean(trt)), float(np.std(trt, ddof=1))
    n_c, n_t = int(ctrl.size), int(trt.size)
    diff_mean = m_t - m_c

    # Welch t-statistic + pooled SD Cohen's d (guard zero-variance degenerate groups)
    zero_var = s_c <= 1e-12 and s_t <= 1e-12
    if zero_var:
        welch_t = 0.0 if abs(diff_mean) <= 1e-12 else (999.0 if diff_mean > 0 else -999.0)
        cohens_d = 0.0 if abs(diff_mean) <= 1e-12 else (99.0 if diff_mean > 0 else -99.0)
    else:
        se_diff = max(1e-9, math.sqrt((s_c * s_c) / n_c + (s_t * s_t) / n_t))
        welch_t = diff_mean / se_diff
        pooled_sd = max(1e-9, math.sqrt(((n_c - 1) * (s_c**2) + (n_t - 1) * (s_t**2)) / max(1, n_c + n_t - 2)))
        cohens_d = diff_mean / pooled_sd

    # Exact Monte Carlo permutation test (1,000 shuffles -> assumption-free two-sided p-value)
    combined = np.concatenate([ctrl, trt])
    n_perm = 1000
    perm_diffs = np.empty(n_perm, dtype=np.float64)
    for i in range(n_perm):
        shuf = rng.permutation(combined)
        perm_diffs[i] = float(np.mean(shuf[n_c:]) - np.mean(shuf[:n_c]))
    p_value = float((np.sum(np.abs(perm_diffs) >= abs(diff_mean)) + 1.0) / (n_perm + 1.0))

    # 95% Bootstrap Confidence Interval of mean difference
    boot_diffs = np.empty(800, dtype=np.float64)
    for i in range(800):
        bc = rng.choice(ctrl, size=n_c, replace=True)
        bt = rng.choice(trt, size=n_t, replace=True)
        boot_diffs[i] = float(np.mean(bt) - np.mean(bc))
    ci_lo, ci_hi = [float(x) for x in np.percentile(boot_diffs, [2.5, 97.5])]

    biases_and_caveats: list[str] = []
    if zero_var:
        biases_and_caveats.append("Varianza cero en ambos grupos: estadísticos paramétricos acotados; interpretar principalmente el p-valor por permutación.")
    if n_c < 30 or n_t < 30:
        biases_and_caveats.append("Tamaño muestral moderado/bajo (<30 por grupo): potencia estadística limitada.")
    if exp_mode == "monte_carlo_controlled_simulation":
        biases_and_caveats.append("Datos generados mediante simulación controlada paramétrica; validar con mediciones empíricas.")
    if not biases_and_caveats:
        biases_and_caveats.append("Sin déficit muestral severo; controlar posibles variables confusoras externas.")

    reject_h0 = p_value < alpha_f
    decision = (
        f"RECHAZAR H0 (p={round(p_value, 4)} < {alpha_f}, Cohen d={round(cohens_d, 3)}): evidencia a favor de H1."
        if reject_h0
        else f"NO RECHAZAR H0 (p={round(p_value, 4)} >= {alpha_f}): evidencia insuficiente para afirmar efecto."
    )
    reformulation = (
        "Siguiente paso: replicar fuera de muestra y evaluar análisis de sensibilidad por subgrupos."
        if reject_h0
        else "Reformulación: incrementar tamaño muestral o revisar variables de control / dosis del efecto."
    )

    payload = {
        "ok": True,
        "steps_1_to_4_protocol": {
            "1_problem": prob_clean,
            "2_prior_knowledge": list(prior_literature or [])[:5],
            "3_hypotheses": {"H0": h0, "H1": h1},
            "4_design": {"mode": exp_mode, "n_control": n_c, "n_treatment": n_t, "alpha": alpha_f, "seed": seed_i},
        },
        "steps_5_to_7_analysis": {
            "control": {"n": n_c, "mean": round(m_c, 4), "std": round(s_c, 4), "median": round(float(np.median(ctrl)), 4)},
            "treatment": {"n": n_t, "mean": round(m_t, 4), "std": round(s_t, 4), "median": round(float(np.median(trt)), 4)},
            "mean_difference": round(diff_mean, 4),
            "welch_t": round(welch_t, 4),
            "permutation_p_value": round(p_value, 5),
            "cohens_d": round(cohens_d, 4),
            "bootstrap_ci_95": [round(ci_lo, 4), round(ci_hi, 4)],
            "reject_h0": reject_h0,
        },
        "steps_8_to_10_conclusions": {
            "8_biases_and_errors": biases_and_caveats,
            "9_decision": decision,
            "9_reformulation": reformulation,
            "10_reproducibility_hash": "",
        },
    }
    digest = hashlib.sha256(str(payload).encode("utf-8")).hexdigest()[:16]
    payload["steps_8_to_10_conclusions"]["10_reproducibility_hash"] = digest
    return payload


def register_scientific_method_tool(
    registry: InMemoryToolRegistry,
    *,
    sandbox: PathSandbox,
    learning: Any = None,
    retriever: Any = None,
) -> None:
    def sci_method_handler(args: dict[str, Any]) -> dict[str, Any]:
        problem = str(args.get("problem") or "").strip()
        prior: list[str] = []
        if retriever is not None and problem:
            try:
                prior = [f"[{h.source_path}] {h.snippet[:120]}" for h in retriever.search(problem, top_k=3)]
            except Exception:
                pass
        export_raw = str(args.get("export_report_path") or "").strip()
        safe_export = sandbox.validate(export_raw) if export_raw else None

        try:
            n_samples_v = int(args.get("n_samples") if args.get("n_samples") is not None else 80)
            eff_v = float(args.get("effect_size_sim", 0.6))
            seed_v = int(args.get("seed") if args.get("seed") is not None else 42)
            alpha_v = float(args.get("alpha") if args.get("alpha") is not None else 0.05)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Parámetros numéricos inválidos para el experimento científico."}

        res = execute_10_step_scientific_cycle(
            problem=problem,
            null_hypothesis=str(args.get("null_hypothesis") or ""),
            alt_hypothesis=str(args.get("alt_hypothesis") or ""),
            control_values=args.get("control_values"),
            treatment_values=args.get("treatment_values"),
            n_samples=n_samples_v,
            effect_size_sim=eff_v,
            seed=seed_v,
            alpha=alpha_v,
            prior_literature=prior,
        )
        if res.get("ok") and learning is not None:
            an = res["steps_5_to_7_analysis"]
            concl = res["steps_8_to_10_conclusions"]
            learning.learn(
                f"Experimento: {problem[:45]}",
                f"{concl['9_decision']} | p={an['permutation_p_value']} | d={an['cohens_d']} | hash={concl['10_reproducibility_hash']}",
                category="investigacion_cientifica",
                source="scientific_method_10_step",
            )
        if res.get("ok") and safe_export is not None:
            an = res["steps_5_to_7_analysis"]
            c = res["steps_8_to_10_conclusions"]
            md = (
                f"# Protocolo Experimental Reproducible: {problem}\n"
                f"- Modo: `{res['steps_1_to_4_protocol']['4_design']['mode']}` (seed={res['steps_1_to_4_protocol']['4_design']['seed']})\n"
                f"- Welch t: **{an['welch_t']}** | p-valor permutación: **{an['permutation_p_value']}** | Cohen d: **{an['cohens_d']}** | IC 95%: `{an['bootstrap_ci_95']}`\n"
                f"- Conclusión: {c['9_decision']}\n"
                f"- Hash reproducibilidad: `{c['10_reproducibility_hash']}`\n"
            )
            _atomic_write_text(safe_export, md)
            res["report_exported_path"] = str(safe_export)
        return res

    def verify_sci(_args: dict[str, Any], out: Any) -> VerificationResult:
        ok = (
            isinstance(out, dict)
            and bool(out.get("ok"))
            and bool((out.get("steps_8_to_10_conclusions") or {}).get("10_reproducibility_hash"))
        )
        return VerificationResult(
            verified=ok,
            strategy="reproducible_scientific_experiment",
            evidence={
                "p_value": ((out or {}).get("steps_5_to_7_analysis") or {}).get("permutation_p_value"),
                "reject_h0": ((out or {}).get("steps_5_to_7_analysis") or {}).get("reject_h0"),
            },
        )

    registry.register(
        ToolSpec(
            name="run_scientific_experiment_cycle",
            description=(
                "Ciclo completo de inteligencia científica en 10 pasos: hipótesis H0/H1, diseño experimental, "
                "simulación o datos reales, t de Welch, p-valor por permutación, Cohen d, IC 95% bootstrap, "
                "detección de sesgos y reporte reproducible."
            ),
            risk_level=RiskLevel.R1,
            side_effects=["scientific_simulation", "memory_write"],
            verification_strategy="reproducible_scientific_experiment",
            parameters_schema={
                "problem": "string",
                "null_hypothesis": "string",
                "alt_hypothesis": "string",
                "control_values": "array",
                "treatment_values": "array",
                "n_samples": "integer",
                "effect_size_sim": "number",
                "seed": "integer",
                "export_report_path": "string",
            },
        ),
        sci_method_handler,
        verify_sci,
    )
